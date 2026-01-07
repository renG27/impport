from odoo import models, fields, api, _
from odoo.exceptions import UserError
import logging

_logger = logging.getLogger(__name__)

class SimpleStockImport(models.Model):
    _name = 'simple.stock.import'
    _description = 'Simple Stock Import Staging'
    _order = 'id desc'

    # --- INPUT FIELDS ---
    ref_name = fields.Char(string='Reference (WH/IN/...)', required=True)
    po_source = fields.Char(string='PO Number') 
    partner_id = fields.Many2one('res.partner', string='Vendor', readonly=True)
    djbc_no = fields.Char(string='DJBC Number')
    
    scheduled_date = fields.Datetime(string='Scheduled Date (Plan)')
    target_actual_date = fields.Datetime(string='Target Actual Date')

    # --- LINE DETAILS ---
    product_id = fields.Many2one('product.product', string='Product', required=True)
    done_qty = fields.Float(string='Done Qty')
    
    state = fields.Selection([
        ('draft', 'Pending'),
        ('done', 'Success'),
        ('error', 'Error')
    ], default='draft')
    
    log_info = fields.Text(string='Log Result')
    picking_id = fields.Many2one('stock.picking', string='Result Picking', readonly=True)

    # --- AUTO FILL ---
    @api.onchange('po_source')
    def _onchange_po_source(self):
        if self.po_source:
            po = self.env['purchase.order'].search([('name', '=', self.po_source.strip())], limit=1)
            if po:
                self.partner_id = po.partner_id.id
                self.scheduled_date = po.date_planned or po.date_order
            else:
                self.partner_id = False

    @api.onchange('product_id', 'po_source')
    def _onchange_product_suggest_qty(self):
        if self.po_source and self.product_id:
            po = self.env['purchase.order'].search([('name', '=', self.po_source.strip())], limit=1)
            if po:
                line = po.order_line.filtered(lambda l: l.product_id.id == self.product_id.id)
                if line:
                    remaining = sum(line.mapped('product_qty')) - sum(line.mapped('qty_received'))
                    self.done_qty = remaining if remaining > 0 else 0

    def _scan_value(self, lines, field_name):
        values = set()
        for l in lines:
            val = getattr(l, field_name)
            if val:
                if isinstance(val, str):
                    if val.strip(): values.add(val.strip())
                else:
                    values.add(val)
        
        if not values: return False
        if len(values) > 1:
            raise UserError(f"Data tidak konsisten! Reference '{lines[0].ref_name}' punya multiple {field_name}: {values}")
        return list(values)[0]

    # --- EKSEKUSI ---
    def action_execute(self):
        _logger.info("=== START SMART IMPORT (WITH AUTO APPROVAL) ===")
        
        records_to_process = self.filtered(lambda x: x.state == 'draft')
        if not records_to_process:
            raise UserError("Tidak ada data Pending yang dipilih.")

        # Grouping
        grouped = {}
        for r in records_to_process:
            key = r.ref_name.strip()
            if key not in grouped: grouped[key] = []
            grouped[key].append(r)

        for ref, lines in grouped.items():
            msgs = []
            try:
                with self.env.cr.savepoint():
                    _logger.info(f"Processing Group Ref: {ref}")
                    
                    po_txt = self._scan_value(lines, 'po_source')
                    if not po_txt: raise UserError(f"Nomor PO Kosong di Ref {ref}")
                    
                    plan_date = self._scan_value(lines, 'scheduled_date')
                    act_date = self._scan_value(lines, 'target_actual_date')
                    bc_txt = self._scan_value(lines, 'djbc_no')

                    # 1. Cari PO
                    po = self.env['purchase.order'].search([('name', '=', po_txt)], limit=1)
                    if not po: raise UserError(f"PO '{po_txt}' Tidak Ditemukan.")
                    
                    # =========================================================
                    # 2. LOGIC CONFIRM & BYPASS APPROVAL
                    # =========================================================
                    if po.state in ['draft', 'sent', 'to approve']:
                        
                        # A. Cek apakah Custom Module Approval terinstall?
                        if hasattr(po, 'action_request_approval'):
                            _logger.info("-> Custom Approval Module Detected")
                            
                            # Jalankan Request (Membuat Approval Lines)
                            po.action_request_approval()
                            
                            # B. FORCE APPROVE (Bypass user permission)
                            # Kita tulis langsung ke database agar status 'pending' -> 'approved'
                            # Tanpa peduli siapa user yang login sekarang
                            if hasattr(po, 'approval_line_ids') and po.approval_line_ids:
                                pending_lines = po.approval_line_ids.filtered(lambda l: l.status == 'pending')
                                if pending_lines:
                                    pending_lines.write({
                                        'status': 'approved',
                                        'approver_user_id': self.env.user.id, # Pake user yg lagi import
                                        'approval_date': fields.Datetime.now()
                                    })
                                    _logger.info("-> Auto-Approve: Approval Rules Bypassed")

                        # C. Klik Tombol Confirm / Approve Final
                        if po.state == 'to approve':
                            po.button_approve()
                        else:
                            po.button_confirm()
                            
                        msgs.append("PO Confirmed (Auto-Approved)")
                    # =========================================================

                    # 3. Cari Picking (Receipt)
                    pick = po.picking_ids.filtered(lambda p: p.state not in ('done','cancel') and p.picking_type_code == 'incoming')
                    if not pick: raise UserError(f"PO {po.name} Confirmed, tapi tidak ada Receipt (WH/IN) aktif.")
                    target_pick = pick[0]

                    # 4. Safety Cleanup (Hapus Ref Duplikat)
                    collision = self.env['stock.picking'].search([('name', '=', ref), ('id', '!=', target_pick.id)])
                    if collision:
                        for c in collision:
                            if c.state == 'done':
                                raise UserError(f"Ref '{ref}' tabrakan dengan ID: {c.id} (DONE).")
                            else:
                                c.action_cancel()
                                c.unlink()
                                msgs.append("Cleaned Duplicate")

                    # 5. Update Header Picking
                    vals = {
                        'name': ref,
                        'scheduled_date': plan_date or fields.Datetime.now(),
                        'partner_id': po.partner_id.id
                    }
                    if act_date:
                        vals['date_backdating'] = act_date
                        msgs.append(f"Backdate: {act_date}")
                    if bc_txt:
                        bc = self.env['djbc.docs'].search(['|',('no_dok','=',bc_txt),('no_aju','=',bc_txt)], limit=1)
                        if bc:
                            vals['djbc_docs_id'] = bc.id
                            vals['djbc_state'] = 'djbc_draft'
                    
                    target_pick.write(vals)

                    # 6. Update Moves (Lines)
                    moves = target_pick.move_ids_without_package
                    moves.write({'quantity_done': 0}) 
                    
                    for l in lines:
                        m = moves.filtered(lambda x: x.product_id.id == l.product_id.id)
                        if m:
                            if m[0].state == 'draft': m[0]._action_confirm()
                            m[0].quantity_done += l.done_qty 
                        else:
                            self.env['stock.move'].create({
                                'name': l.product_id.name,
                                'picking_id': target_pick.id,
                                'product_id': l.product_id.id,
                                'product_uom': l.product_id.uom_id.id,
                                'location_id': target_pick.location_id.id,
                                'location_dest_id': target_pick.location_dest_id.id,
                                'quantity_done': l.done_qty
                            })._action_confirm()

                    # 7. Auto Validate
                    if act_date:
                        res = target_pick.button_validate()
                        if isinstance(res, dict) and res.get('res_model'):
                            self.env[res['res_model']].browse(res['res_id']).process()
                        msgs.append("Validated")
                    else:
                        msgs.append("Ready")
                    
                    full_log = " | ".join(msgs)
                    for l in lines:
                        l.write({'state': 'done', 'picking_id': target_pick.id, 'log_info': full_log})

            except Exception as e:
                _logger.error(f"ERROR Ref {ref}: {str(e)}")
                err = str(e)
                for l in lines: l.write({'state': 'error', 'log_info': err})