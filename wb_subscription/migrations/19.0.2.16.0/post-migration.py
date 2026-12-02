"""19.0.2.16.0: Dezember-Renewal-Cron entfernen (#102).

Lizenzaufträge sind Odoo-Abos, Odoo rechnet je Plan selbst ab; jede bezahlte
Abo-Rechnung verlängert die Schlüssel bis zum Ende ihrer Periode. Der Cron
legte zusätzlich eine Jahresrechnung an (doppelte Abrechnung) und ist
entfallen. Der Datensatz steht in einer noupdate-Datei, Odoo entfernt ihn
deshalb nicht selbst. Idempotent: fehlt er schon, passiert nichts.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    cron = env.ref('wb_subscription.ir_cron_december_renewal', raise_if_not_found=False)
    if cron:
        cron.unlink()
        _logger.info("[wb_subscription] Migration 19.0.2.16.0: Dezember-Renewal-Cron entfernt.")
    else:
        _logger.info("[wb_subscription] Migration 19.0.2.16.0: Dezember-Renewal-Cron nicht vorhanden.")
