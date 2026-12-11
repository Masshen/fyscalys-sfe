{
    "name": "Fyscalys SFE – Facture normalisée DGI (RDC)",
    "version": "18.0.1.32.0",
    "summary": "Factures, avoirs et acomptes normalisés DGI (RDC, e-MCF) : code DEF/DGI et QR sur vos factures Odoo",
    "description": """
Fyscalys SFE pour Odoo
======================
À la validation d'une facture client ou d'un avoir, la facture est normalisée
auprès de la DGI (e-MCF) via l'API Fyscalys. Le code DEF/DGI, les compteurs,
le NIM et le QR code sont enregistrés sur la facture et imprimés.

Nécessite un abonnement Fyscalys SFE et une clé partenaire délivrée par Fyscalys.
""",
    "category": "Accounting/Localizations/EDI",
    "author": "Fyscalys",
    "website": "https://github.com/Masshen/fyscalys-sfe/blob/18.0/docs/README.md",
    "license": "OPL-1",
    "development_status": "Production/Stable",
    "depends": ["account"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/fyscalys_groups.xml",
        "security/fyscalys_security.xml",
        "security/ir.model.access.csv",
        "data/fyscalys_tax_group_data.xml",
        "data/fyscalys_data.xml",
        "views/fyscalys_tax_group_views.xml",
        "views/fyscalys_outlet_views.xml",
        "wizard/fyscalys_company_wizard_views.xml",
        "wizard/fyscalys_template_wizard_views.xml",
        "wizard/fyscalys_instant_warning_wizard_views.xml",
        "wizard/fyscalys_unblock_warning_wizard_views.xml",
        "views/res_config_settings_views.xml",
        "views/account_tax_views.xml",
        "views/account_journal_views.xml",
        "views/product_template_views.xml",
        "views/res_partner_views.xml",
        "views/account_move_views.xml",
        "views/report_invoice.xml",
        "data/ir_cron.xml",
    ],
    "post_init_hook": "post_init_hook",
    "images": ["static/description/icon.png"],
    "installable": True,
    "application": False,
}
