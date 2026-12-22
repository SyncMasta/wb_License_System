"""Zertifikat und öffentliche Verifikation ohne Lizenzschlüssel (Audit 12/2026).

Zertifikate werden weitergegeben. Der Lizenzschlüssel identifiziert die
Lizenz bei /api/license/check und gehört deshalb weder auf das PDF noch in
den QR-Code noch in die Antwort der Verifikationsseite.

Seit 19.0.2.18.3 tragen QR-Code und Verify-URL ein zufälliges Prüf-Token
(Entscheidung 21.12.2026). Die fortlaufende Zertifikat-Nr. bleibt lesbare
Referenz, ist aber kein Suchschlüssel mehr, weil sie sich durchzählen ließe.
"""

import importlib.util
from datetime import timedelta
from pathlib import Path

import psycopg2

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, new_test_user, tagged
from odoo.tools import mute_logger

from ..models.wb_license_key import (
    VERIFY_TOKEN_ALPHABET,
    VERIFY_TOKEN_LENGTH,
    format_verify_token,
    normalize_verify_token,
)

MIGRATION = (Path(__file__).resolve().parent.parent
             / 'migrations' / '19.0.2.18.3' / 'post-migration.py')


def _migration():
    spec = importlib.util.spec_from_file_location('wb_sub_mig_19_0_2_18_3', MIGRATION)
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul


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
        cls.product = tmpl.product_variant_id
        cls.partner = cls.env['res.partner'].create({'name': 'Zertifikat GmbH'})
        cls.license = cls._create_license()
        cls.license._ensure_certificate_number()
        cls.manager = new_test_user(
            cls.env, login='wb_cert_manager',
            groups='base.group_user,wb_subscription.group_wb_subscription_manager')

    @classmethod
    def _create_license(cls, env=None):
        env = env or cls.env
        return env['wb.license.key'].create({
            'product_id': cls.product.id,
            'partner_id': cls.partner.id,
            'state': 'active',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
            'activated_at': fields.Datetime.now(),
        })

    def setUp(self):
        super().setUp()
        # Ohne reCAPTCHA-Keys rendert die Route das Ergebnis direkt.
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('wb_subscription.recaptcha_site_key', False)
        icp.set_param('wb_subscription.recaptcha_secret_key', False)

    # ------------------------------------------------ Token-Format

    def test_token_format(self):
        token = self.license.verify_token
        self.assertEqual(len(token), VERIFY_TOKEN_LENGTH)
        self.assertTrue(set(token) <= set(VERIFY_TOKEN_ALPHABET), token)
        self.assertFalse(set(token) & set('01OIL'))
        self.assertEqual(len(VERIFY_TOKEN_ALPHABET), 31)
        self.assertEqual(len(set(VERIFY_TOKEN_ALPHABET)), 31)

    def test_token_display_and_normalize(self):
        token = self.license.verify_token
        shown = self.license._get_verify_token_display()
        self.assertRegex(shown, r'^(\w{4}-){4}\w{4}$')
        self.assertEqual(shown, format_verify_token(token))
        self.assertEqual(normalize_verify_token(shown), token)
        self.assertEqual(normalize_verify_token(' ' + shown.lower().replace('-', ' - ') + ' '), token)
        self.assertEqual(normalize_verify_token(token[:-1]), '')
        self.assertEqual(normalize_verify_token(token[:-1] + 'O'), '')
        self.assertEqual(normalize_verify_token(self.license.certificate_number), '')

    def test_tokens_unique(self):
        others = self.env['wb.license.key']
        for _i in range(20):
            others |= self._create_license()
        tokens = (others | self.license).mapped('verify_token')
        self.assertTrue(all(tokens))
        self.assertEqual(len(set(tokens)), len(tokens))

    def test_copy_gets_new_token(self):
        dup = self.license.copy()
        self.assertTrue(dup.verify_token)
        self.assertNotEqual(dup.verify_token, self.license.verify_token)

    def test_unique_index_rejects_duplicate(self):
        other = self._create_license()
        with mute_logger('odoo.sql_db'), self.assertRaises(psycopg2.IntegrityError), \
                self.env.cr.savepoint():
            other.verify_token = self.license.verify_token  # Superuser
            other.flush_recordset(['verify_token'])

    # ------------------------------------------------ Migration / lazy

    def test_migration_fills_missing_tokens(self):
        legacy = self._create_license()
        legacy.verify_token = False  # Altbestand simulieren (Superuser)
        keep = self.license.verify_token
        _migration().migrate(self.env.cr, '19.0.2.18.2')
        self.env.invalidate_all()
        self.assertRegex(legacy.verify_token, r'^[%s]{20}$' % VERIFY_TOKEN_ALPHABET)
        self.assertEqual(self.license.verify_token, keep)

    def test_certificate_pdf_assigns_missing_token(self):
        legacy = self._create_license()
        legacy.verify_token = False  # Superuser
        # Im Testmodus rendert _render_qweb_pdf HTML, wkhtmltopdf ist nicht nötig.
        legacy.with_user(self.manager).action_generate_certificate_pdf()
        self.assertRegex(legacy.verify_token, r'^[%s]{20}$' % VERIFY_TOKEN_ALPHABET)

    # ------------------------------------------------ Schreibschutz

    def test_manager_cannot_write_token(self):
        as_manager = self.license.with_user(self.manager)
        self.assertTrue(as_manager.verify_token)  # Lesen erlaubt
        with self.assertRaises(AccessError):
            as_manager.write({'verify_token': 'A' * VERIFY_TOKEN_LENGTH})
        with self.assertRaises(AccessError):
            as_manager.write({'verify_token': False})
        # Kontrolle: andere Felder bleiben für Verwalter schreibbar.
        as_manager.write({'internal_note': 'Prüfung'})
        self.assertEqual(self.license.internal_note, 'Prüfung')

    def test_manager_cannot_create_with_token(self):
        with self.assertRaises(AccessError):
            self.env['wb.license.key'].with_user(self.manager).create({
                'product_id': self.product.id,
                'partner_id': self.partner.id,
                'verify_token': 'B' * VERIFY_TOKEN_LENGTH,
            })

    def test_manager_create_generates_token(self):
        rec = self.env['wb.license.key'].with_user(self.manager).create({
            'product_id': self.product.id,
            'partner_id': self.partner.id,
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
        })
        self.assertTrue(rec.verify_token)

    # ------------------------------------------------ Zertifikat

    def test_verify_url_uses_token(self):
        url = self.license._get_verify_url()
        self.assertTrue(url.endswith('/license/verify/' + self.license.verify_token))
        self.assertNotIn(self.license.name, url)
        self.assertNotIn(self.license.certificate_number, url)

    def test_certificate_shows_token_not_key(self):
        html, _fmt = self.env['ir.actions.report']._render_qweb_html(
            'wb_subscription.action_report_license_certificate', self.license.ids)
        html = html.decode() if isinstance(html, bytes) else html
        self.assertIn(self.license.certificate_number, html)
        self.assertIn('/license/verify/' + self.license.verify_token, html)
        self.assertIn(self.license._get_verify_token_display(), html)
        self.assertNotIn(self.license.name, html)

    # ------------------------------------------------ /license/verify

    def _assert_found(self, path):
        resp = self.url_open('/license/verify/' + path)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Gültig', resp.text)
        self.assertNotIn('nicht bekannt', resp.text)
        self.assertNotIn(self.license.name, resp.text)

    def test_verify_by_token(self):
        self._assert_found(self.license.verify_token)

    def test_verify_by_token_tolerant_input(self):
        shown = self.license._get_verify_token_display()
        self._assert_found(shown)
        self._assert_found(shown.lower())
        self._assert_found(self.license.verify_token.lower())

    def test_verify_by_key_still_works_for_old_certificates(self):
        resp = self.url_open('/license/verify/' + self.license.name)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Gültig', resp.text)
        self.assertNotIn('nicht bekannt', resp.text)

    def test_verify_by_certificate_number_rejected_like_unknown(self):
        number = self.license.certificate_number
        by_number = self.url_open('/license/verify/' + number)
        unknown = self.url_open('/license/verify/LIZ-1999-99999')
        self.assertEqual(by_number.status_code, unknown.status_code)
        self.assertIn('nicht bekannt', by_number.text)
        self.assertNotIn('Gültig', by_number.text)
        self.assertEqual(
            by_number.text.replace(number, 'X'), unknown.text.replace('LIZ-1999-99999', 'X'))

    def test_verify_check_json_rejects_certificate_number(self):
        resp = self.make_jsonrpc_request(
            '/license/verify/%s/check' % self.license.certificate_number, {})
        self.assertEqual(resp, {'error': 'KEY_NOT_FOUND'})
        resp = self.make_jsonrpc_request(
            '/license/verify/%s/check' % self.license.verify_token, {})
        self.assertEqual(resp.get('status'), 'ok')
        self.assertNotIn(self.license.name, str(resp))

    def test_verify_unknown_token(self):
        resp = self.url_open('/license/verify/LIZ-1999-99999')
        self.assertIn('nicht bekannt', resp.text)
