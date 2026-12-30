"""19.0.2.19.2: E-Mail-Adresse aus Events ``newsletter_optin_failed`` entfernen.

Bis 19.0.2.19.1 schrieb das Event die Adresse in ``details``. Keine
Loeschfrist erfasst diesen Event-Typ, die Adresse bliebe also unbegrenzt
liegen. Das Event selbst bleibt, nur der Schluessel ``email`` faellt weg.
Geloggt wird nur die Anzahl.

Idempotent. Rueckweg: keiner noetig, ein Downgrade liest ``details`` nicht.
"""

import json
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    events = env['wb.license.event'].search([
        ('event_type', '=', 'newsletter_optin_failed'),
        ('details', '!=', False),
    ])
    bereinigt = 0
    for event in events:
        try:
            details = json.loads(event.details)
        except ValueError:
            continue
        if isinstance(details, dict) and 'email' in details:
            details.pop('email')
            event.write({'details': json.dumps(details, ensure_ascii=False)})
            bereinigt += 1
    _logger.info(
        "[wb_subscription] Migration 19.0.2.19.2: E-Mail-Adresse aus %s "
        "Event(s) newsletter_optin_failed entfernt.", bereinigt)
