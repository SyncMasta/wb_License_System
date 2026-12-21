"""Zertifikat und öffentliche Verifikation ohne Lizenzschlüssel (Audit 12/2026).

Zertifikate werden weitergegeben. Der Lizenzschlüssel identifiziert die
Lizenz bei /api/license/check und gehört deshalb weder auf das PDF noch in
den QR-Code noch in die Antwort der Verifikationsseite.
"""

from datetime import timedelta

from odoo import fields
from odoo.tests import HttpCase, tagged


@tagged('wb_subscription', 'security_regression', 'post_install', '-at_install')
class TestCertificateNoKey(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tmpl = cls.env['product.template'].create({
            'name': 'CERT Lizenz-Produkt',
            'wb_is_license_product': True,
            'wb_technical_code': 'CERT',
        })
        cls.license = cls.env['wb.license.key'].create({
            'product_id': tmpl.product_variant_id.id,
            'partner_id': cls.env['res.partner'].create({'name': 'Zertifikat GmbH'}).id,
            'state': 'active',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
            'activated_at': fields.Datetime.now(),
        })
        cls.license._ensure_certificate_number()

    def setUp(self):
        super().setUp()
        # Ohne reCAPTCHA-Keys rendert die Route das Ergebnis direkt.
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('wb_subscription.recaptcha_site_key', False)
        icp.set_param('wb_subscription.recaptcha_secret_key', False)

    def test_verify_url_uses_certificate_number(self):
        url = self.license._get_verify_url()
        self.assertTrue(url.endswith('/license/verify/' + self.license.certificate_number))
        self.assertNotIn(self.license.name, url)

    def test_certificate_does_not_show_key(self):
        html, _fmt = self.env['ir.actions.report']._render_qweb_html(
            'wb_subscription.action_report_license_certificate', self.license.ids)
        html = html.decode() if isinstance(html, bytes) else html
        self.assertIn(self.license.certificate_number, html)
        self.assertNotIn(self.license.name, html)

    def test_verify_by_certificate_number_hides_key(self):
        resp = self.url_open('/license/verify/' + self.license.certificate_number)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Gültig', resp.text)
        self.assertNotIn(self.license.name, resp.text)

    def test_verify_by_key_still_works_for_old_certificates(self):
        resp = self.url_open('/license/verify/' + self.license.name)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Gültig', resp.text)
        self.assertNotIn('nicht bekannt', resp.text)

    def test_verify_unknown_token(self):
        resp = self.url_open('/license/verify/LIZ-1999-99999')
        self.assertIn('nicht bekannt', resp.text)
