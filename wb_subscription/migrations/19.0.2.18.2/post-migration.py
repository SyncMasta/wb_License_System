"""19.0.2.18.2: HMAC-Signatur auf /api/license/check wird Pflicht (Audit 12/2026).

1. ``wb_subscription.hmac_enforcement`` auf ``required`` setzen. Der Code-
   Default ist ebenfalls ``required``; ein frueher gesetzter Wert (``off``,
   ``optional``) wuerde ihn sonst ueberstimmen. Gesetzt wird ueber das ORM,
   nicht per SQL, damit der Parameter-Cache der Worker mit invalidiert wird.
2. Zaehlen, wie viele nutzbare Lizenzen (active/grace/trial) kein API-Secret
   haben (``api_secret_hint`` leer, entspricht ``has_api_secret = False``),
   davon an eine Instanz gebunden. Diese Keys duerfen weiter unsigniert
   pruefen, /check ist fuer sie aber rein lesend. Geloggt wird nur die
   Anzahl: keine Keys, Domains oder Namen.

Idempotent. Rueckweg: in der Odoo-Shell
``env['ir.config_parameter'].sudo().set_param('wb_subscription.hmac_enforcement', 'optional')``.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

ENFORCEMENT_PARAM = 'wb_subscription.hmac_enforcement'
USABLE_STATES = ('active', 'grace', 'trial')


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    icp = env['ir.config_parameter']
    previous = (icp.get_param(ENFORCEMENT_PARAM) or '').strip().lower() or '(nicht gesetzt)'
    icp.set_param(ENFORCEMENT_PARAM, 'required')
    _logger.info(
        "[wb_subscription] Migration 19.0.2.18.2: %s von %s auf required gesetzt.",
        ENFORCEMENT_PARAM, previous)

    keys = env['wb.license.key'].with_context(active_test=False)
    without_secret = [('state', 'in', USABLE_STATES), ('api_secret_hint', '=', False)]
    total = keys.search_count(without_secret)
    bound = keys.search_count(without_secret + [('bound_db_uuid', '!=', False)])
    log = _logger.warning if total else _logger.info
    log("[wb_subscription] Migration 19.0.2.18.2: %s nutzbare Lizenz(en) ohne API-Secret, "
        "davon %s an eine Instanz gebunden. Deren /check bleibt rein lesend.",
        total, bound)
