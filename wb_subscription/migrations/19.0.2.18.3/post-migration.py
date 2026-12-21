"""19.0.2.18.3: Prüf-Token für QR-Code und /license/verify (Audit 12/2026).

Jede Lizenz ohne ``verify_token`` bekommt ein zufälliges Token (siehe
``wb.license.key._generate_verify_token``). Neue Lizenzen erhalten es beim
Anlegen. Geloggt wird nur die Anzahl, nie ein Token oder Schlüssel.

Idempotent: berücksichtigt nur Lizenzen ohne Token. Rückweg: Tokens können
stehen bleiben; ein Downgrade ignoriert die Spalte.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    licenses = env['wb.license.key'].with_context(active_test=False).search(
        [('verify_token', '=', False)])
    licenses._ensure_verify_token()
    _logger.info(
        "[wb_subscription] Migration 19.0.2.18.3: Prüf-Token für %s Lizenz(en) vergeben.",
        len(licenses))
