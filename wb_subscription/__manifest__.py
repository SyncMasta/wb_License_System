{
    'name': 'WB Subscription & License Platform',
    'version': '20.0.2.18.5',
    'category': 'Sales/Subscriptions',
    'summary': 'Vertriebs-Backend für WISSEN BERATUNG Produkt-Module',
    'description': """
WB Subscription & License Platform
==================================

Produkt-agnostisches Vertriebs-Backend für WISSEN BERATUNG Odoo-Module.

Funktionen:
- Lizenzschlüssel-Verwaltung (Public Key + bcrypt-gehashter Activation-Code)
- Odoo-Instanz-Bindung (Domain + DB-UUID)
- Portal-Ticket-Flow mit Email-OTP für Code-Auslieferung
- Trial-System (7 Tage per Klick, Lead-Capture, Benutzergrenze je Paket)
- Migration-Workflow (Domain-Umzug mit Approval)
- Integration mit sale.order (Subscriptions in Odoo 19), product.product, account_followup
- Audit-Log aller License-Events
- Admin-Dashboard mit MRR/ARR

Siehe ARCHITECTURE.md v1.5 für Details.
    """,
    'author': 'WISSEN BERATUNG (Tobias Wissen)',
    'website': 'https://www.wissen-beratung.de',
    'license': 'OPL-1',
    'depends': [
        'base',
        'mail',
        'product',
        'sale_management',
        'sale_subscription',
        'account',
        'account_followup',
        'portal',
        'crm',
        'mass_mailing',
        'wb_partner_company',
    ],
    'external_dependencies': {
        'python': ['bcrypt', 'cryptography'],
    },
    'data': [
        'security/wb_subscription_security.xml',
        'data/ir_sequence_data.xml',
        'data/wb_license_tag_data.xml',
        'data/mail_template_data.xml',
        'data/mail_template_newsletter.xml',
        'data/eula_templates.xml',
        'data/ir_cron_data.xml',
        'reports/license_certificate_report.xml',
        'reports/license_certificate_template.xml',
        'reports/license_eula_report.xml',
        'reports/license_eula_template.xml',
        'reports/account_move_template_ext.xml',
        'reports/saleorder_proforma_ext.xml',
        'views/wb_license_key_views.xml',
        'wizards/wb_license_create_wizard_views.xml',
        'views/wb_license_event_views.xml',
        'views/wb_license_tag_views.xml',
        'views/wb_activation_ticket_views.xml',
        'views/wb_license_migration_views.xml',
        'views/wb_license_trial_views.xml',
        'views/wb_license_install_views.xml',
        'views/wb_product_release_views.xml',
        'views/wb_notification_log_views.xml',
        'views/wb_rate_limit_entry_views.xml',
        'views/product_template_views.xml',
        'views/sale_order_views.xml',
        'views/res_partner_views.xml',
        'views/portal_templates.xml',
        'views/portal_downloads_templates.xml',
        'views/public_verify_templates.xml',
        'views/newsletter_optin_templates.xml',
        'views/wb_dashboard_views.xml',
        'views/menu.xml',
        'security/ir.access.csv',
    ],
    'assets': {
        'web.report_assets_common': [
            'wb_subscription/static/src/scss/certificate.scss',
        ],
    },
    'installable': True,
    'application': True,
    'auto_install': False,
    'post_init_hook': '_wb_subscription_post_init',
}
