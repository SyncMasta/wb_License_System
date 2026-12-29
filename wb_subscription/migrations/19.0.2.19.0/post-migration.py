"""19.0.2.19.0: Releases je Odoo-Serie (DECISIONS.md #109).

Füllt ``wb.product.release.odoo_series`` für vorhandene Releases. Odoo
berechnet neue gespeicherte Felder beim Update in der Regel selbst; das hier
stellt es sicher, damit keine 19er-Release ohne Serie bleibt (sie ginge sonst
an keinen 19er-Kunden). Geloggt wird nur die Anzahl.

Idempotent. Rückweg: die Spalte kann stehen bleiben; ein Downgrade ignoriert
sie, dann gilt wieder „eine aktuelle Release je Produkt“.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    releases = env['wb.product.release'].search([])
    releases._compute_odoo_series()
    releases.flush_recordset(['odoo_series'])
    _logger.info(
        "[wb_subscription] Migration 19.0.2.19.0: Odoo-Serie für %s Release(s) gesetzt.",
        len(releases))
