"""19.0.2.15.0: Lizenzprodukte nach Bestellung abrechnen.

Auf s02 legt die Datenbank fuer neue Produkte ``invoice_policy='delivery'``
fest. Lizenzprodukte werden aber vorab abgerechnet: Mit 'delivery' laesst
Odoo die Zeilen aus Upsells weg (DEV -> Produktiv nicht moeglich) und
fakturiert Dienstleistungen erst nach gelieferter Menge.

* alle Lizenzprodukte (``wb_is_license_product``, auch DEV-Produkte und
  archivierte) auf ``invoice_policy='order'``
* UMAN zusaetzlich ``recurring_invoice=True`` (Abo mit Plan verlangt in
  Odoo 19 ein wiederkehrendes Produkt)

Idempotent: geschrieben wird nur, was noch abweicht. Rueckweg: die
betroffenen Produkte stehen mit ID im Log.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    Template = env['product.template'].with_context(active_test=False)

    falsch = Template.search([
        ('wb_is_license_product', '=', True),
        ('invoice_policy', '!=', 'order'),
    ])
    if falsch:
        falsch.write({'invoice_policy': 'order'})
    _logger.info(
        "[wb_subscription] Migration 19.0.2.15.0: %d Lizenzprodukt(e) auf "
        "invoice_policy='order' gestellt: %s", len(falsch), falsch.ids)

    uman = Template.search([
        ('wb_technical_code', '=', 'UMAN'),
        ('recurring_invoice', '=', False),
    ])
    if uman:
        uman.write({'recurring_invoice': True})
    _logger.info(
        "[wb_subscription] Migration 19.0.2.15.0: %d Produkt(e) UMAN auf "
        "recurring_invoice=True gestellt: %s", len(uman), uman.ids)
