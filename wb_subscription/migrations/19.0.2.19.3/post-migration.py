"""19.0.2.19.3: Einwilligungs-Events speichern nur noch den Hash der Adresse.

Betrifft ``eula_accepted``, ``terms_accepted``, ``privacy_accepted``,
``refund_waiver_confirmed`` und ``newsletter_optin_requested``. Bis
19.0.2.19.2 stand die E-Mail-Adresse im Klartext in ``details``, ohne
Loeschfrist. Die Migration ersetzt ``email`` durch ``email_sha256`` (gleiche
Berechnung wie bei neuen Events, ``wb.license.key._wb_email_proof``). Ein
leerer Wert faellt ersatzlos weg. Geloggt wird nur die Anzahl.

Idempotent. Rueckweg: keiner noetig, kein Code liest die Adresse aus
``details``.
"""

import json
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

EVENT_TYPES = (
    'eula_accepted',
    'terms_accepted',
    'privacy_accepted',
    'refund_waiver_confirmed',
    'newsletter_optin_requested',
)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    key_model = env['wb.license.key']
    events = env['wb.license.event'].search([
        ('event_type', 'in', EVENT_TYPES),
        ('details', '!=', False),
    ])
    umgestellt = 0
    for event in events:
        try:
            details = json.loads(event.details)
        except ValueError:
            continue
        if not isinstance(details, dict) or 'email' not in details:
            continue
        email = details.pop('email')
        # Der Writer schrieb immer Text; alles andere ergibt keinen Nachweis.
        if isinstance(email, str):
            details.update(key_model._wb_email_proof(email))
        event.write({
            'details': json.dumps(details, ensure_ascii=False) if details else False,
        })
        umgestellt += 1
    _logger.info(
        "[wb_subscription] Migration 19.0.2.19.3: %s Einwilligungs-Event(s) "
        "auf Hash der E-Mail-Adresse umgestellt.", umgestellt)
