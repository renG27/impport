{
    'name': 'Simple Stock Importer',
    'version': '1.0',
    'category': 'Inventory',
    'summary': 'Import Tool Bersih tanpa Cache Lama',
    'author': 'DPS-2025',
    'depends': ['stock', 'purchase', 'stock_move_backdating'],
    'data': [
        'security/ir.model.access.csv',
        'views/import_view.xml',#  <-- SAYA KUNCI DULU BIAR INSTALL SUKSES
    ],
    'installable': True,
    'application': True,
}