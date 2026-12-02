# -*- coding: utf-8 -*-
"""Tests für Activate-Consents (EULA, AGB, DSGVO, Refund-Waiver, Newsletter).

Deckt:
* activate_with_code persistiert alle vier Consent-Timestamps
* activate_with_code loggt einen Audit-Event je Consent
* refund_waiver_confirmed_at wird gesetzt + Event 'refund_waiver_confirmed'
* Newsletter-Opt-In ohne mass_mailing → Event 'newsletter_optin_failed'
* Newsletter-Opt-In mit mass_mailing → Contact kommt in die Newsletter-Liste
  des Produkts (wb_newsletter_list_id), nie in Service- oder Prefix-Listen;
  Ablauf/Widerruf melden dort nicht ab
* Newsletter-Opt-In ohne Newsletter-Liste → niemand eingetragen (Log info)
"""
import os
from datetime import timedelta

from unittest.mock import patch

from cryptography.fernet import Fernet
from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('wb_subscription', 'wb_activate_consents')
class TestActivationConsents(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = (
            Fernet.generate_key().decode('utf-8'))
        cls.gen = cls.env['wb.key.generator']

        cls.product_template = cls.env['product.template'].create({
            'name': 'TEST Lizenz-Produkt',
            'wb_is_license_product': True,
            'wb_technical_code': 'TEST',
            'wb_instance_limit': 1,
            'wb_activation_grace_days': 90,
        })
        cls.product = cls.product_template.product_variant_id

        cls.partner = cls.env['res.partner'].create({
            'name': 'Test-Kunde GmbH',
            'email': 'admin@kunde.example.com',
        })

    @classmethod
    def tearDownClass(cls):
        if cls._fernet_env_backup is None:
            os.environ.pop('WB_SUBSCRIPTION_FERNET_KEY', None)
        else:
            os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = cls._fernet_env_backup
        super().tearDownClass()

    def _make_issued_license(self):
        code = self.gen.generate_activation_code()
        license = self.env['wb.license.key'].create({
            'product_id': self.product.id,
            'partner_id': self.partner.id,
            'state': 'issued',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
            'activation_hash': self.gen.hash_activation_code(code),
            'activation_expires_at': fields.Datetime.now() + timedelta(days=90),
        })
        return license, code

    def _consents(self, **overrides):
        base = {
            'eula': True,
            'terms': True,
            'privacy': True,
            'refund_waiver': True,
            'newsletter': False,
            'email': 'admin@kunde.example.com',
        }
        base.update(overrides)
        return base

    def test_activate_persists_all_consent_timestamps(self):
        license, code = self._make_issued_license()
        result = license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-1',
            ip='1.2.3.4', user_agent='test-ua',
            consents=self._consents(),
        )
        self.assertEqual(result['status'], 'ok')
        license.invalidate_recordset()
        self.assertTrue(license.eula_accepted_at)
        self.assertTrue(license.terms_accepted_at)
        self.assertTrue(license.privacy_accepted_at)
        self.assertTrue(license.refund_waiver_confirmed_at)
        self.assertEqual(license.activation_consent_email, 'admin@kunde.example.com')
        self.assertEqual(license.activation_consent_ip, '1.2.3.4')

    def test_activate_logs_one_event_per_consent(self):
        license, code = self._make_issued_license()
        license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-2',
            consents=self._consents(),
        )
        events = self.env['wb.license.event'].search([
            ('license_id', '=', license.id),
        ])
        types = events.mapped('event_type')
        self.assertIn('eula_accepted', types)
        self.assertIn('terms_accepted', types)
        self.assertIn('privacy_accepted', types)
        self.assertIn('refund_waiver_confirmed', types)
        self.assertIn('activation', types)

    def test_activate_without_consents_skips_persistence(self):
        # Backwards-Compat: alter Pfad ohne consents=...
        license, code = self._make_issued_license()
        result = license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-3',
        )
        self.assertEqual(result['status'], 'ok')
        license.invalidate_recordset()
        self.assertFalse(license.eula_accepted_at)
        self.assertFalse(license.refund_waiver_confirmed_at)

    def test_newsletter_optin_without_mailing_module_logs_failure(self):
        if 'mailing.list' in self.env:
            self.skipTest("mass_mailing installiert — Soft-Dep-Pfad nicht prüfbar")
        license, code = self._make_issued_license()
        license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-4',
            consents=self._consents(newsletter=True),
        )
        events = self.env['wb.license.event'].search([
            ('license_id', '=', license.id),
            ('event_type', '=', 'newsletter_optin_failed'),
        ])
        self.assertTrue(events)

    def _newsletter_contact(self, email):
        return self.env['mailing.contact'].search(
            [('email_normalized', '=', email)], limit=1)

    def test_newsletter_optin_adds_contact_to_newsletter_list(self):
        if 'mailing.list' not in self.env:
            self.skipTest("mass_mailing nicht installiert")
        MailingList = self.env['mailing.list']
        newsletter = MailingList.create({'name': 'Newsletter Test', 'is_public': False})
        # Zweite Liste mit Produkt-Prefix: darf keine Rolle spielen (kein
        # Prefix-Rueckfall), Reihenfolge der Listen ist dafuer egal.
        prefix_list = MailingList.create({'name': '[TEST] Allgemeine Updates',
                                          'is_public': False})
        service = self.product_template.wb_mailing_list_id
        self.product_template.wb_newsletter_list_id = newsletter
        license, code = self._make_issued_license()
        license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-5',
            consents=self._consents(newsletter=True, email='news@kunde.de'),
        )
        contact = self._newsletter_contact('news@kunde.de')
        self.assertTrue(contact)
        self.assertEqual(contact.list_ids, newsletter,
                         "Nur die Newsletter-Liste, weder Service- noch Prefix-Liste.")
        self.assertNotIn(service.id, contact.list_ids.ids)
        self.assertNotIn(prefix_list.id, contact.list_ids.ids)
        license.invalidate_recordset()
        self.assertTrue(license.newsletter_optin_at)
        self.assertEqual(license.newsletter_optin_email, 'news@kunde.de')

        # Ablauf und Widerruf melden vom Newsletter nicht ab.
        license.write({'state': 'expired'})
        license.write({'state': 'revoked'})
        sub = self.env['mailing.subscription'].search([
            ('contact_id', '=', contact.id), ('list_id', '=', newsletter.id)])
        self.assertTrue(sub)
        self.assertFalse(sub.opt_out)

    def test_newsletter_optin_resubscribes_after_opt_out(self):
        if 'mailing.list' not in self.env:
            self.skipTest("mass_mailing nicht installiert")
        newsletter = self.env['mailing.list'].create({'name': 'Newsletter Test 2'})
        self.product_template.wb_newsletter_list_id = newsletter
        contact = self.env['mailing.contact'].create({
            'name': 'news3', 'email': 'news3@kunde.de', 'list_ids': [(6, 0, newsletter.ids)]})
        sub = self.env['mailing.subscription'].search([
            ('contact_id', '=', contact.id), ('list_id', '=', newsletter.id)])
        sub.opt_out = True
        license, code = self._make_issued_license()
        license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-7',
            consents=self._consents(newsletter=True, email='News3@Kunde.de'),
        )
        self.assertFalse(sub.opt_out)
        self.assertEqual(self.env['mailing.contact'].search_count(
            [('email_normalized', '=', 'news3@kunde.de')]), 1)

    def test_newsletter_optin_without_newsletter_list_adds_nobody(self):
        if 'mailing.list' not in self.env:
            self.skipTest("mass_mailing nicht installiert")
        self.product_template.wb_newsletter_list_id = False
        # Eine Prefix-Liste und die Service-Liste existieren: kein Rueckfall.
        self.env['mailing.list'].create({'name': '[TEST] Allgemeine Updates'})
        license, code = self._make_issued_license()
        result = license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-6',
            consents=self._consents(newsletter=True, email='news2@kunde.de'),
        )
        self.assertEqual(result['status'], 'ok', result)
        self.assertFalse(self._newsletter_contact('news2@kunde.de'))
        license.invalidate_recordset()
        # Einwilligung trotzdem dokumentiert
        self.assertTrue(license.newsletter_optin_at)
        # Hinweis im Log (info), ohne die Adresse
        from odoo.addons.wb_subscription.models import wb_license_key as modul
        with patch.object(modul._logger, 'info') as info:
            self.assertFalse(license._add_to_product_newsletter('news2@kunde.de'))
        meldungen = [c.args[0] % c.args[1:] for c in info.call_args_list]
        self.assertTrue(any('keine Newsletter-Liste' in m for m in meldungen), meldungen)
        self.assertFalse(any('news2@kunde.de' in m for m in meldungen))
