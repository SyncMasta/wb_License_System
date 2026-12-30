# -*- coding: utf-8 -*-
"""Regressionstests Security-Audit 12/2026 (RPC-Exposition und Leaks).

Hintergrund: /web/dataset/call_kw ist in Odoo 19 fuer jeden Login (auch
Portal) offen und prueft vor dem Methodenaufruf keine ACL. Gesperrt sind nur
Methoden mit ``_``-Praefix oder ``@api.private``
(odoo/service/model.py, get_public_method).

Deckt:
* create_with_file per RPC → AccessError, kein Release, kein Anhang
  (Lieferketten-Luecke); serverseitig funktioniert der Helfer weiter
* weitere interne Helfer (Key-Generator, Event-Log, Replay-Store, Install,
  Telegram, Download-Zaehler) sind per RPC gesperrt
* ALREADY_ACTIVATED verraet die gebundene Domain nicht mehr
* Replay-Cache ist an den Key gebunden
* Telegram: Bot-Token landet nicht im Log, Werte werden HTML-escaped
"""
import base64
import os
from datetime import timedelta
from unittest.mock import patch

import requests
from cryptography.fernet import Fernet

from odoo import fields
from odoo.exceptions import AccessError
from odoo.service.model import call_kw, get_public_method
from odoo.tests import TransactionCase, new_test_user, tagged

from ..models import wb_telegram_notifier

PRIVATE_METHODS = {
    'wb.product.release': ('create_with_file', 'increment_download_count'),
    'wb.telegram.notifier': ('send_message', 'is_configured'),
    'wb.key.generator': (
        'compute_checksum', 'generate_public_key', 'generate_activation_code',
        'validate_key_format', 'validate_activation_code_format',
        'hash_activation_code', 'verify_activation_code', 'encrypt_code',
        'decrypt_code', 'generate_api_secret', 'validate_api_secret_format',
        'build_signature_base', 'compute_request_signature',
        'verify_request_signature', 'generate_ticket_token',
        'generate_email_otp', 'hash_otp', 'verify_otp', 'compute_fingerprint',
    ),
    'wb.license.event': ('log_event',),
    'wb.license.activation_request': ('find_replay', 'record_result'),
    'wb.license.install': ('announce', 'submit_lead', 'mark_converted'),
    'wb.license.key': ('resolve_instance',),
}


@tagged('wb_subscription', 'security_regression')
class TestRpcExposure(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = Fernet.generate_key().decode('utf-8')
        cls.portal_user = new_test_user(
            cls.env, login='wb_audit_portal', groups='base.group_portal')
        cls.internal_user = new_test_user(
            cls.env, login='wb_audit_intern', groups='base.group_user')
        cls.product_template = cls.env['product.template'].create({
            'name': 'AUDIT Lizenz-Produkt',
            'wb_is_license_product': True,
            'wb_technical_code': 'AUDIT',
            'wb_module_technical_name': 'wb_audit_module',
            'wb_instance_limit': 1,
            'wb_activation_grace_days': 90,
        })
        cls.partner = cls.env['res.partner'].create({
            'name': 'Audit-Kunde GmbH', 'email': 'audit@example.com',
        })

    @classmethod
    def tearDownClass(cls):
        if cls._fernet_env_backup is None:
            os.environ.pop('WB_SUBSCRIPTION_FERNET_KEY', None)
        else:
            os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = cls._fernet_env_backup
        super().tearDownClass()

    # ------------------------------------------------ RPC-Sperre

    def test_internal_helpers_not_public(self):
        for user in (self.portal_user, self.internal_user):
            for model_name, methods in PRIVATE_METHODS.items():
                model = self.env[model_name].with_user(user)
                for method in methods:
                    with self.subTest(user=user.login, model=model_name, method=method):
                        with self.assertRaises(AccessError):
                            get_public_method(model, method)

    def test_portal_create_with_file_via_rpc_blocked(self):
        Release = self.env['wb.product.release']
        Attachment = self.env['ir.attachment']
        releases_before = Release.search_count([])
        attachments_before = Attachment.search_count(
            [('res_model', '=', 'wb.product.release')])
        payload = base64.b64encode(b'boeser-tarball').decode()
        with self.assertRaises(AccessError):
            call_kw(
                Release.with_user(self.portal_user), 'create_with_file',
                [self.product_template.id, '19.0.9.9.9', payload,
                 'wb_audit_module-19.0.9.9.9.tar.gz'],
                {'set_current': True},
            )
        self.assertEqual(Release.search_count([]), releases_before)
        self.assertEqual(
            Attachment.search_count([('res_model', '=', 'wb.product.release')]),
            attachments_before)

    def test_create_with_file_server_side_still_works(self):
        payload = base64.b64encode(b'echter-tarball').decode()
        release = self.env['wb.product.release'].create_with_file(
            self.product_template.id, '19.0.1.0.0', payload,
            'wb_audit_module-19.0.1.0.0.tar.gz', set_current=True)
        self.assertTrue(release.is_current)
        self.assertEqual(release.state, 'published')
        self.assertTrue(release.attachment_id)

    # ------------------------------------------------ Aktivierung

    def test_already_activated_does_not_leak_bound_domain(self):
        gen = self.env['wb.key.generator']
        code = gen.generate_activation_code()
        license = self.env['wb.license.key'].create({
            'product_id': self.product_template.product_variant_id.id,
            'partner_id': self.partner.id,
            'state': 'issued',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
            'activation_hash': gen.hash_activation_code(code),
            'activation_expires_at': fields.Datetime.now() + timedelta(days=90),
        })
        first = license.activate_with_code(code, 'geheim.example.com', 'db-uuid-1')
        self.assertEqual(first['status'], 'ok')
        result = license.activate_with_code(
            'AAAAA-BBBBB-CCCCC-DDDDD-EEEEE', 'angreifer.example', 'db-uuid-2')
        self.assertEqual(result['error'], 'ALREADY_ACTIVATED')
        self.assertNotIn('bound_to', result)
        self.assertNotIn('geheim.example.com', str(result))

    def test_replay_cache_bound_to_key(self):
        ActReq = self.env['wb.license.activation_request']
        rid = '22222222-2222-2222-2222-222222222222'
        ActReq.record_result(
            request_id=rid, key='AAAAA-AAAAA-AAAAA-AAAAA-AAAAA',
            domain='kunde.example.com', db_uuid='uuid-1',
            payload={'status': 'ok', 'bound_domain': 'kunde.example.com'},
        )
        self.assertIsNone(ActReq.find_replay(
            request_id=rid, key='ZZZZZ-ZZZZZ-ZZZZZ-ZZZZZ-ZZZZZ',
            domain='kunde.example.com', db_uuid='uuid-1'))
        self.assertEqual(
            ActReq.find_replay(
                request_id=rid, key='AAAAA-AAAAA-AAAAA-AAAAA-AAAAA',
                domain='kunde.example.com', db_uuid='uuid-1'),
            {'status': 'ok', 'bound_domain': 'kunde.example.com'})

    # ------------------------------------------------ API-Secret

    def _license(self):
        return self.env['wb.license.key'].create({
            'product_id': self.product_template.product_variant_id.id,
            'partner_id': self.partner.id,
            'state': 'active',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
            'activated_at': fields.Datetime.now(),
        })

    def test_api_secret_buttons_need_manager(self):
        license = self._license()
        license.action_generate_api_secret()
        hint = license.api_secret_hint
        self.assertTrue(hint)
        user = new_test_user(
            self.env, login='wb_audit_lizenz_user',
            groups='base.group_user,wb_subscription.group_wb_subscription_user')
        as_user = license.with_user(user)
        with self.assertRaises(AccessError):
            as_user.action_generate_api_secret()
        with self.assertRaises(AccessError):
            as_user.action_revoke_api_secret()
        self.assertEqual(license.api_secret_hint, hint)

    def test_api_secret_buttons_work_for_manager(self):
        license = self._license()
        manager = new_test_user(
            self.env, login='wb_audit_lizenz_manager',
            groups='base.group_user,wb_subscription.group_wb_subscription_manager')
        as_manager = license.with_user(manager)
        action = as_manager.action_generate_api_secret()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertTrue(license.api_secret_hint)
        self.assertTrue(as_manager.action_revoke_api_secret())
        self.assertFalse(license.api_secret_hint)

    # ------------------------------------------------ Telegram

    def _own_notifier(self):
        notifier = self.env['wb.telegram.notifier']
        # wb_odoo_automations definiert denselben _name; ist es zuletzt
        # geladen, ersetzt es diese Klasse komplett.
        if type(notifier).send_message.__module__ != wb_telegram_notifier.__name__:
            self.skipTest('wb.telegram.notifier stammt aus einem anderen Modul')
        return notifier

    def test_telegram_error_log_without_token(self):
        notifier = self._own_notifier()
        token = '123456:GEHEIMER-TEST-TOKEN'
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param(wb_telegram_notifier.TELEGRAM_TOKEN_PARAM, token)
        icp.set_param(wb_telegram_notifier.TELEGRAM_CHAT_ID_PARAM, '42')
        error = requests.ConnectionError(
            f"Max retries exceeded with url: /bot{token}/sendMessage")
        with patch.object(wb_telegram_notifier.requests, 'post', side_effect=error), \
                self.assertLogs(wb_telegram_notifier.__name__, level='WARNING') as logs:
            self.assertFalse(notifier.send_message('Test'))
        output = '\n'.join(logs.output)
        self.assertNotIn(token, output)
        self.assertIn('***', output)
        # kein Traceback: dessen letzte Zeile enthielte den Rohtext
        self.assertTrue(all(r.exc_info is None for r in logs.records))

    def test_telegram_values_html_escaped(self):
        license = self.env['wb.license.key'].create({
            'product_id': self.product_template.product_variant_id.id,
            'partner_id': self.partner.id,
            'state': 'issued',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
        })
        Notifier = type(self.env['wb.telegram.notifier'])
        with patch.object(Notifier, 'send_message', return_value=True) as send:
            license._send_telegram(
                "<b>Trial:</b> {company}", company='<a href="x">Böse</a> & Co')
        send.assert_called_once()
        message = send.call_args.args[-1]
        self.assertEqual(
            message, '<b>Trial:</b> &lt;a href="x"&gt;Böse&lt;/a&gt; &amp; Co'
            + license._wb_telegram_reference())

    def test_telegram_footer_without_base_url_has_no_relative_link(self):
        self.env['ir.config_parameter'].sudo().set_param('web.base.url', '')
        license = self._license()
        self.assertEqual(license._wb_telegram_reference(), '\n%s · Lizenz-ID %s' % (
            self.product_template.wb_technical_code, license.id))

    def test_telegram_templates_use_no_personal_placeholders(self):
        """Wache fuer alle Aufrufer: Vorlagen von _send_telegram duerfen nur
        Lizenz-IDs und Daten einsetzen. Neue Platzhalter wie {partner} oder
        {key} muessen hier bewusst freigegeben werden."""
        import pathlib
        import re
        root = pathlib.Path(__file__).resolve().parent.parent
        erlaubt = {'dev', 'until'}
        aufrufe = 0
        for path in list(root.glob('models/*.py')) + list(root.glob('wizards/*.py')):
            quelle = path.read_text(encoding='utf-8')
            for match in re.finditer(r'_send_telegram\(\s*((?:"[^"]*"\s*)+)', quelle):
                aufrufe += 1
                platzhalter = set(re.findall(r'\{(\w+)\}', match.group(1)))
                self.assertLessEqual(platzhalter, erlaubt, '%s: %s' % (path.name, platzhalter))
        self.assertGreaterEqual(aufrufe, 12, "Aufrufer nicht gefunden, Regex pruefen.")

    def test_telegram_footer_id_and_link_without_key_or_name(self):
        """Telegram liegt ausserhalb der EU: nur Ereignis, Produktcode,
        Lizenz-ID und Link, kein Schluessel, kein Name, keine E-Mail."""
        self.env['ir.config_parameter'].sudo().set_param(
            'web.base.url', 'https://odoo.example.com/')
        license = self._license()
        Notifier = type(self.env['wb.telegram.notifier'])
        Key = type(license)
        with patch.object(Notifier, 'send_message', return_value=True) as send, \
                patch.object(Key, '_send_template'):
            license._on_state_grace()
            license._on_state_expired()
            license.action_revoke(reason='Zahlung von Audit-Kunde GmbH offen')
        self.assertEqual(send.call_count, 3)
        for call in send.call_args_list:
            message = call.args[-1]
            self.assertIn('%s · Lizenz-ID %s' % (
                self.product_template.wb_technical_code, license.id), message)
            self.assertIn(
                'https://odoo.example.com/odoo/wb.license.key/%s' % license.id, message)
            for verboten in (license.name, 'Audit-Kunde', 'audit@example.com'):
                self.assertNotIn(verboten, message)
        previews = self.env['wb.notification.log'].search([
            ('license_id', '=', license.id), ('channel', '=', 'telegram')]).mapped('body_preview')
        self.assertEqual(len(previews), 3)
        for preview in previews:
            self.assertNotIn(license.name, preview)
            self.assertNotIn('Audit-Kunde', preview)
