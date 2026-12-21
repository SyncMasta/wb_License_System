# -*- coding: utf-8 -*-
"""Tests fuer Test-DB-Eval, DEV-Lizenz und fremde Instanzen (DECISIONS.md #80-82).

Seit Audit 12/2026 aendert /check nur mit gueltiger HMAC-Signatur Zustand;
unsignierte Checks sind rein lesend (``readonly``).
"""

import json
import os
import time
import uuid
from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from odoo import fields
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.wb_subscription.controllers.api_signature import ENFORCEMENT_PARAM
from odoo.addons.wb_subscription.models.wb_license_instance import (
    EVAL_DAYS, MAX_PARALLEL_EVALS, MISMATCH_GRACE_DAYS,
)

PROD_DOMAIN = 'https://kunde.example.com'
PROD_UUID = 'db-prod-uuid'


class _InstanceSetup:

    @classmethod
    def _setup_license(cls):
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = Fernet.generate_key().decode('utf-8')
        gen = cls.env['wb.key.generator']
        tmpl = cls.env['product.template'].create({
            'name': 'INST Lizenz-Produkt',
            'wb_is_license_product': True,
            'wb_technical_code': 'INST',
            'wb_instance_limit': 1,
            'wb_activation_grace_days': 90,
        })
        partner = cls.env['res.partner'].create({'name': 'Instanz-Kunde GmbH'})
        code = gen.generate_activation_code()
        cls.license = cls.env['wb.license.key'].create({
            'product_id': tmpl.product_variant_id.id,
            'partner_id': partner.id,
            'state': 'issued',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
            'activation_hash': gen.hash_activation_code(code),
            'activation_expires_at': fields.Datetime.now() + timedelta(days=90),
        })
        cls.license.activate_with_code(code, PROD_DOMAIN, PROD_UUID)

    @classmethod
    def _restore_env(cls):
        if cls._fernet_env_backup is None:
            os.environ.pop('WB_SUBSCRIPTION_FERNET_KEY', None)
        else:
            os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = cls._fernet_env_backup


@tagged('wb_subscription', 'wb_instance')
class TestInstanceResolution(_InstanceSetup, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_license()

    @classmethod
    def tearDownClass(cls):
        cls._restore_env()
        super().tearDownClass()

    def _resolve(self, domain, db_uuid, neutralized, license=None):
        return (license or self.license).resolve_instance(domain, db_uuid, neutralized)

    def _instance(self, db_uuid):
        return self.env['wb.license.instance'].search([
            ('license_id', '=', self.license.id), ('db_uuid', '=', db_uuid)])

    def test_bound_instance_is_unchanged(self):
        self.assertIsNone(self._resolve(PROD_DOMAIN, PROD_UUID, False))
        # Schema und Slash zaehlen nicht als andere Domain.
        self.assertIsNone(self._resolve('kunde.example.com/', PROD_UUID, False))
        self.assertFalse(self.license.instance_ids)

    def test_neutralized_copy_gets_eval_once(self):
        today = fields.Date.today()
        res = self._resolve('https://test.kunde.example.com', 'db-copy-1', True)
        self.assertEqual(res['status'], 'eval')
        self.assertEqual(res['until'], today + timedelta(days=EVAL_DAYS))
        # Zweiter Ping verlaengert nichts.
        res = self._resolve('https://test.kunde.example.com', 'db-copy-1', True)
        self.assertEqual(res['until'], today + timedelta(days=EVAL_DAYS))
        self.assertEqual(len(self.license.instance_ids), 1)
        self.assertTrue(self.license.event_ids.filtered(
            lambda e: e.event_type == 'instance_eval_started'))

    def test_eval_expires(self):
        self._resolve('https://test.kunde.example.com', 'db-copy-1', True)
        self._instance('db-copy-1').eval_until = fields.Date.today() - timedelta(days=1)
        res = self._resolve('https://test.kunde.example.com', 'db-copy-1', True)
        self.assertEqual(res['status'], 'eval_expired')

    def test_parallel_eval_limit(self):
        for i in range(MAX_PARALLEL_EVALS):
            res = self._resolve(f'https://t{i}.example.com', f'db-copy-{i}', True)
            self.assertEqual(res['status'], 'eval')
        res = self._resolve('https://tx.example.com', 'db-copy-x', True)
        self.assertEqual(res['status'], 'eval_limit')
        self.assertFalse(self._instance('db-copy-x').eval_until)

    def test_not_neutralized_copy_gets_grace_then_blocked(self):
        today = fields.Date.today()
        res = self._resolve('https://kopie.example.com', 'db-copy-2', False)
        self.assertEqual(res['status'], 'mismatch_grace')
        self.assertEqual(res['until'], today + timedelta(days=MISMATCH_GRACE_DAYS))
        self._instance('db-copy-2').mismatch_until = today - timedelta(days=1)
        res = self._resolve('https://kopie.example.com', 'db-copy-2', False)
        self.assertEqual(res['status'], 'mismatch')

    def test_un_neutralized_eval_falls_to_mismatch(self):
        self._resolve('https://test.example.com', 'db-copy-3', True)
        res = self._resolve('https://test.example.com', 'db-copy-3', False)
        self.assertEqual(res['status'], 'mismatch_grace')

    def test_same_db_new_domain_is_mismatch_even_if_neutralized(self):
        res = self._resolve('https://neu.example.com', PROD_UUID, True)
        self.assertEqual(res['status'], 'mismatch_grace')

    def test_inactive_license_is_not_resolved(self):
        self.license.state = 'revoked'
        self.assertIsNone(self._resolve('https://kopie.example.com', 'db-copy-4', True))

    def _free_dev_license(self):
        """Freie DEV-Lizenz (nach Umzug, ohne Bindung) zur Produktivlizenz."""
        return self.env['wb.license.key'].create({
            'product_id': self.license.product_id.id,
            'partner_id': self.license.partner_id.id,
            'parent_license_id': self.license.id,
            'state': 'active',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=30),
            'activated_at': fields.Datetime.now(),
            'activation_hash_method': 'dev',
        })

    def test_readonly_unknown_instance_changes_nothing(self):
        """Unsignierter Check: keine Instanz, keine Eval, keine Kulanz, keine
        freie DEV-Lizenz, kein Telegram (Audit 12/2026)."""
        dev = self._free_dev_license()
        with patch.object(type(self.license), '_send_telegram') as telegram:
            for neutralized in (True, False):
                res = self.license.resolve_instance(
                    'https://fremd.example.com', 'db-ro-1', neutralized, readonly=True)
                self.assertEqual(res, {'status': 'mismatch', 'until': None})
        telegram.assert_not_called()
        self.assertFalse(self._instance('db-ro-1'))
        self.assertFalse(dev.bound_db_uuid)

    def test_readonly_existing_instance_keeps_stored_state(self):
        """Eine schon vergebene Eval gilt auch unsigniert, ohne Schreiben."""
        res = self._resolve('https://test.kunde.example.com', 'db-ro-2', True)
        self.assertEqual(res['status'], 'eval')
        inst = self._instance('db-ro-2')
        inst.last_seen_at = fields.Datetime.now() - timedelta(days=3)
        seen_before = inst.last_seen_at
        res_ro = self.license.resolve_instance(
            'https://test.kunde.example.com', 'db-ro-2', True, readonly=True)
        self.assertEqual(res_ro, res)
        self.assertEqual(inst.last_seen_at, seen_before)

    def test_readonly_does_not_start_grace_for_known_instance(self):
        """Bekannte Instanz ohne Kulanz bekommt unsigniert keine neue."""
        self._resolve('https://test.example.com', 'db-ro-3', True)
        res = self.license.resolve_instance(
            'https://test.example.com', 'db-ro-3', False, readonly=True)
        self.assertEqual(res['status'], 'mismatch')
        self.assertFalse(self._instance('db-ro-3').mismatch_until)

    def test_unbound_dev_license_is_not_valid(self):
        dev = self.env['wb.license.key'].create({
            'product_id': self.license.product_id.id,
            'partner_id': self.license.partner_id.id,
            'parent_license_id': self.license.id,
            'state': 'active',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=30),
            'activated_at': fields.Datetime.now(),
            'activation_hash_method': 'dev',
        })
        res = self._resolve('https://irgendwo.example.com', 'db-any', True, dev)
        self.assertEqual(res['status'], 'mismatch')


@tagged('wb_subscription', 'wb_instance', 'post_install', '-at_install')
class TestCheckEndpointInstance(_InstanceSetup, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_license()

    @classmethod
    def tearDownClass(cls):
        cls._restore_env()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        # Wie ein ausgelieferter Client: Key mit Secret, Enforcement auf dem
        # Default (Parameter nicht gesetzt = 'required').
        gen = self.env['wb.key.generator']
        self.secret = gen.generate_api_secret()
        self.license.write({
            'api_secret_enc': gen.encrypt_code(self.secret),
            'api_secret_hint': self.secret[-4:],
        })
        self.env['ir.config_parameter'].sudo().set_param(ENFORCEMENT_PARAM, False)

    def _check(self, domain, db_uuid, signed=True, **extra):
        params = dict(key=self.license.name, domain=domain, db_uuid=db_uuid, **extra)
        body = json.dumps({'jsonrpc': '2.0', 'method': 'call', 'params': params})
        headers = {'Content-Type': 'application/json'}
        if signed:
            timestamp = str(int(time.time()))
            nonce = uuid.uuid4().hex
            signature = self.env['wb.key.generator'].compute_request_signature(
                self.secret, self.license.name, timestamp, nonce, body)
            headers.update({
                'X-WB-Key': self.license.name,
                'X-WB-Timestamp': timestamp,
                'X-WB-Nonce': nonce,
                'X-WB-Signature': 'v1=' + signature,
            })
        resp = self.url_open('/api/license/check', data=body, headers=headers)
        return resp.json()['result']

    def _ping_events(self):
        return self.env['wb.license.event'].search_count([
            ('license_id', '=', self.license.id), ('event_type', '=', 'ping')])

    def test_signed_check_records_ping(self):
        pings, events = self.license.ping_count_total, self._ping_events()
        res = self._check(PROD_DOMAIN, PROD_UUID)
        self.assertEqual(res['state'], 'active')
        self.assertEqual(self.license.ping_count_total, pings + 1)
        self.assertEqual(self._ping_events(), events + 1)

    def test_required_by_default_rejects_unsigned(self):
        """Default 'required': Key mit Secret muss signieren."""
        pings = self.license.ping_count_total
        res = self._check('https://test.example.com', 'db-http-req', signed=False,
                          is_neutralized=True)
        self.assertEqual(res, {'error': 'SIGNATURE_REQUIRED'})
        self.assertEqual(self.license.ping_count_total, pings)
        self.assertFalse(self.env['wb.license.instance'].search(
            [('db_uuid', '=', 'db-http-req')]))

    def test_unknown_enforcement_value_falls_back_to_required(self):
        self.env['ir.config_parameter'].sudo().set_param(ENFORCEMENT_PARAM, 'bogus')
        res = self._check(PROD_DOMAIN, PROD_UUID, signed=False)
        self.assertEqual(res, {'error': 'SIGNATURE_REQUIRED'})

    def _assert_unsigned_is_readonly(self):
        pings, events = self.license.ping_count_total, self._ping_events()
        with patch.object(type(self.license), '_send_telegram') as telegram:
            for uuid_, neutralized in (('db-http-ro-1', True), ('db-http-ro-2', False)):
                res = self._check(f'https://{uuid_}.example.com', uuid_, signed=False,
                                  is_neutralized=neutralized)
                self.assertEqual(res['state'], 'expired')
                self.assertEqual(res['instance']['status'], 'mismatch')
            res = self._check(PROD_DOMAIN, PROD_UUID, signed=False)
            self.assertEqual(res['state'], 'active')
        telegram.assert_not_called()
        self.assertEqual(self.license.ping_count_total, pings)
        self.assertEqual(self._ping_events(), events)
        self.assertFalse(self.env['wb.license.instance'].search(
            [('db_uuid', 'in', ('db-http-ro-1', 'db-http-ro-2'))]))

    def test_unsigned_check_is_readonly_in_optional_mode(self):
        self.env['ir.config_parameter'].sudo().set_param(ENFORCEMENT_PARAM, 'optional')
        self._assert_unsigned_is_readonly()

    def test_unsigned_check_without_secret_is_readonly_in_required_mode(self):
        """Key ohne Secret darf in 'required' unsigniert pruefen, aendert aber nichts."""
        self.license.write({'api_secret_enc': False, 'api_secret_hint': False})
        self._assert_unsigned_is_readonly()

    def test_invalid_signature_is_rejected(self):
        self.secret = 'WBS-' + 'x' * 43
        res = self._check('https://test.example.com', 'db-http-bad', is_neutralized=True)
        self.assertEqual(res, {'error': 'SIGNATURE_INVALID'})

    def test_bound_instance_has_no_instance_block(self):
        res = self._check(PROD_DOMAIN, PROD_UUID)
        self.assertEqual(res['state'], 'active')
        self.assertNotIn('instance', res)

    def test_eval_maps_to_active(self):
        res = self._check('https://test.example.com', 'db-http-1', is_neutralized=True)
        self.assertEqual(res['state'], 'active')
        self.assertEqual(res['instance']['status'], 'eval')
        self.assertEqual(res['valid_to'], res['instance']['until'])

    def test_missing_flag_counts_as_not_neutralized(self):
        res = self._check('https://kopie.example.com', 'db-http-2')
        self.assertEqual(res['state'], 'grace')
        self.assertEqual(res['instance']['status'], 'mismatch_grace')
        self.assertEqual(res['grace_until'], res['instance']['until'])

    def test_string_flag_is_not_trusted(self):
        res = self._check('https://kopie.example.com', 'db-http-3', is_neutralized='true')
        self.assertEqual(res['instance']['status'], 'mismatch_grace')

    def test_blocked_maps_to_expired(self):
        self._check('https://kopie.example.com', 'db-http-4')
        self.env['wb.license.instance'].search([('db_uuid', '=', 'db-http-4')]).mismatch_until = (
            fields.Date.today() - timedelta(days=1))
        res = self._check('https://kopie.example.com', 'db-http-4')
        self.assertEqual(res['state'], 'expired')
        self.assertEqual(res['instance']['status'], 'mismatch')
