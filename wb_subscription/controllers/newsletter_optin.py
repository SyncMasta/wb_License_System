"""Newsletter Double-Opt-In (#100): Bestätigungslink aus der Mail.

GET zeigt nur eine Seite mit Knopf (Mail-Scanner rufen Links vorab auf und
dürfen nichts bestätigen), POST mit CSRF-Token bestätigt. Beide prüfen den
signierten, zeitlich begrenzten Token und das Rate-Limit je IP. Keine
E-Mail-Adresse im Log.
"""

import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)

RATE_LIMIT_COUNT = 20
RATE_LIMIT_WINDOW = 3600


def _client_ip():
    return request.httprequest.remote_addr or '0.0.0.0'


def _rate_limit_ok():
    # sudo: Rate-Limit-Tabelle ist nicht fuer oeffentliche Benutzer
    return request.env['wb.rate.limit.entry'].sudo()._check_and_increment(
        f"newsletter_optin:{_client_ip()}", 'newsletter_optin',
        RATE_LIMIT_COUNT, RATE_LIMIT_WINDOW,
    )


def _license_for(license_id, expires, token):
    """Lizenz nur bei gueltigem Token, sonst leeres Recordset."""
    # sudo: oeffentliche Route; Zugriff erst nach Pruefung des HMAC-Tokens
    license = request.env['wb.license.key'].sudo().browse(license_id).exists()
    if license and license._wb_newsletter_check_token(expires, token):
        return license
    return request.env['wb.license.key']


class NewsletterOptinController(http.Controller):

    @http.route('/wb/newsletter/bestaetigen/<int:license_id>/<int:expires>/<string:token>',
                type='http', auth='public', methods=['GET'])
    def newsletter_confirm_page(self, license_id, expires, token, **kw):
        if not _rate_limit_ok():
            return request.render('wb_subscription.newsletter_optin_result',
                                  {'status': 'rate_limited'})
        license = _license_for(license_id, expires, token)
        if not license:
            return request.render('wb_subscription.newsletter_optin_result',
                                  {'status': 'invalid'})
        if license.newsletter_optin_at:
            return request.render('wb_subscription.newsletter_optin_result',
                                  {'status': 'done', 'product': license.product_id.name})
        return request.render('wb_subscription.newsletter_optin_confirm', {
            'action': request.httprequest.path,
            'product': license.product_id.name,
        })

    @http.route('/wb/newsletter/bestaetigen/<int:license_id>/<int:expires>/<string:token>',
                type='http', auth='public', methods=['POST'])
    def newsletter_confirm(self, license_id, expires, token, **kw):
        # CSRF prueft Odoo (csrf=True ist Standard bei type='http')
        if not _rate_limit_ok():
            return request.render('wb_subscription.newsletter_optin_result',
                                  {'status': 'rate_limited'})
        license = _license_for(license_id, expires, token)
        if not license:
            _logger.info("[wb_subscription] Newsletter-Bestätigung mit ungültigem "
                         "oder abgelaufenem Token (Lizenz-ID %s).", license_id)
            return request.render('wb_subscription.newsletter_optin_result',
                                  {'status': 'invalid'})
        ok = license._wb_newsletter_confirm(
            ip=_client_ip(), user_agent=request.httprequest.user_agent.string)
        return request.render('wb_subscription.newsletter_optin_result', {
            'status': 'done' if ok else 'failed',
            'product': license.product_id.name,
        })
