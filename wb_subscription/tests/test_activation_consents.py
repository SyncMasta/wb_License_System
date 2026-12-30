# -*- coding: utf-8 -*-
"""Tests für Activate-Consents (EULA, AGB, DSGVO, Refund-Waiver, Newsletter).

Deckt:
* activate_with_code persistiert alle vier Consent-Timestamps
* activate_with_code loggt einen Audit-Event je Consent
* refund_waiver_confirmed_at wird gesetzt + Event 'refund_waiver_confirmed'
* Newsletter Double-Opt-In (#100): Haken → nur Anfrage + Bestaetigungsmail;
  erst die Bestaetigung traegt in wb_newsletter_list_id ein (nie Service- oder
  Prefix-Liste) und setzt newsletter_optin_at; Ablauf/Widerruf melden dort
  nicht ab; Token signiert, befristet, je Lizenz
* ohne Newsletter-Liste → keine Mail, niemand eingetragen (Log info)
* Route: GET bestaetigt nicht, POST nur mit CSRF, gefaelschter/abgelaufener
  Token abgelehnt
"""
import hashlib
import importlib.util
import json
import os
import re
from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from odoo import fields
from odoo.api import Environment
from odoo.tests import HttpCase, TransactionCase, tagged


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

    def test_consent_events_store_hash_not_address(self):
        """Audit-Events haben keine Loeschfrist: sie halten nur den Hash der
        normalisierten Adresse, nie die Adresse selbst."""
        license, code = self._make_issued_license()
        license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-hash',
            consents=self._consents(newsletter=True, email='Admin@Kunde.Example.com'),
        )
        expected = {'email_sha256': hashlib.sha256(b'admin@kunde.example.com').hexdigest()}
        for event_type in ('eula_accepted', 'terms_accepted', 'privacy_accepted',
                           'refund_waiver_confirmed', 'newsletter_optin_requested'):
            event = self.env['wb.license.event'].search([
                ('license_id', '=', license.id), ('event_type', '=', event_type)])
            self.assertEqual(len(event), 1, event_type)
            self.assertEqual(json.loads(event.details), expected, event_type)
            self.assertNotIn('admin@', event.details.lower(), event_type)
            self.assertNotIn('kunde.example.com', event.details.lower(), event_type)

    def test_confirmation_hash_matches_request_hash(self):
        """Anfrage und Bestaetigung belegen dieselbe Adresse."""
        self._newsletter_setup()
        license = self._request_newsletter('Gleich@Kunde.de', 'db-uuid-gleich')
        self.assertTrue(license._wb_newsletter_confirm())
        Event = self.env['wb.license.event']
        angefragt = Event.search([('license_id', '=', license.id),
                                  ('event_type', '=', 'newsletter_optin_requested')])
        bestaetigt = Event.search([('license_id', '=', license.id),
                                   ('event_type', '=', 'newsletter_optin')])
        self.assertEqual(json.loads(angefragt.details), json.loads(bestaetigt.details))
        self.assertEqual(json.loads(bestaetigt.details), {
            'email_sha256': hashlib.sha256(b'gleich@kunde.de').hexdigest()})

    def test_consent_events_without_address_have_no_details(self):
        license, code = self._make_issued_license()
        license.activate_with_code(
            code, 'kunde.example.com', 'db-uuid-leer', consents=self._consents(email=''))
        event = self.env['wb.license.event'].search([
            ('license_id', '=', license.id), ('event_type', '=', 'privacy_accepted')])
        self.assertEqual(len(event), 1)
        self.assertFalse(event.details)

    def test_migration_hashes_address_in_old_consent_events(self):
        license, _code = self._make_issued_license()
        Event = self.env['wb.license.event']
        alt = {
            event_type: Event.log_event(license, event_type, details={
                'email': 'Alt@Kunde.de'})
            for event_type in ('eula_accepted', 'terms_accepted', 'privacy_accepted',
                               'refund_waiver_confirmed', 'newsletter_optin_requested')
        }
        leer = Event.log_event(license, 'terms_accepted', details={'email': ''})
        fremd = Event.log_event(license, 'auto_bind_lookup_failed', details={
            'email': 'fremd@kunde.de'})
        kaputt = Event.log_event(license, 'privacy_accepted', details='kein JSON')
        zahl = Event.log_event(license, 'eula_accepted', details={'email': 42})
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            'migrations', '19.0.2.19.3', 'post-migration.py')
        spec = importlib.util.spec_from_file_location('wb_sub_mig_19_0_2_19_3', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, None)  # Neuinstallation: nichts anfassen
        alt['eula_accepted'].invalidate_recordset(['details'])
        self.assertIn('Alt@Kunde.de', alt['eula_accepted'].details)
        expected = {'email_sha256': hashlib.sha256(b'alt@kunde.de').hexdigest()}
        alle = leer | fremd | kaputt | zahl
        for event in alt.values():
            alle |= event
        for _lauf in range(2):  # idempotent
            module.migrate(self.env.cr, '19.0.2.19.2')
            alle.invalidate_recordset(['details'])
            for event_type, event in alt.items():
                self.assertEqual(json.loads(event.details), expected, event_type)
            self.assertFalse(leer.details)
            self.assertIn('fremd@kunde.de', fremd.details,
                          "Andere Event-Typen fasst die Migration nicht an.")
            self.assertEqual(kaputt.details, 'kein JSON')
            self.assertFalse(zahl.details, "Kein Text, kein Nachweis.")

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

    def _newsletter_contact(self, email):
        return self.env['mailing.contact'].search(
            [('email_normalized', '=', email)], limit=1)

    def _newsletter_setup(self):
        newsletter = self.env['mailing.list'].create({'name': 'Newsletter Test',
                                                      'is_public': False})
        self.product_template.wb_newsletter_list_id = newsletter
        return newsletter

    def _confirm_mails(self, license):
        return self.env['mail.mail'].sudo().search([
            ('model', '=', 'wb.license.key'), ('res_id', '=', license.id),
            ('subject', 'ilike', 'Newsletter'),
        ])

    def _request_newsletter(self, email, uuid):
        license, code = self._make_issued_license()
        result = license.activate_with_code(
            code, 'kunde.example.com', uuid,
            consents=self._consents(newsletter=True, email=email),
        )
        self.assertEqual(result['status'], 'ok', result)
        license.invalidate_recordset()
        return license

    def test_newsletter_double_optin(self):
        newsletter = self._newsletter_setup()
        # Prefix- und Service-Liste duerfen keine Rolle spielen
        prefix_list = self.env['mailing.list'].create({'name': '[TEST] Allgemeine Updates'})
        service = self.product_template.wb_mailing_list_id
        license = self._request_newsletter('news@kunde.de', 'db-uuid-5')

        # Schritt 1: nur Anfrage + Bestaetigungsmail, noch kein Eintrag
        self.assertTrue(license.newsletter_optin_requested_at)
        self.assertFalse(license.newsletter_optin_at)
        self.assertEqual(license.newsletter_optin_email, 'news@kunde.de')
        self.assertFalse(self._newsletter_contact('news@kunde.de'))
        mail = self._confirm_mails(license)
        self.assertEqual(len(mail), 1)
        self.assertIn('news@kunde.de', mail.email_to or '')
        self.assertFalse(self.env['res.partner'].search_count(
            [('email', '=ilike', 'news@kunde.de')]), "Kein Kontakt aus unbestaetigter Adresse.")
        self.assertIn('/wb/newsletter/bestaetigen/%s/' % license.id, str(mail.body_html))

        # Schritt 2: Bestaetigung traegt ein und setzt den Nachweis
        self.assertTrue(license._wb_newsletter_confirm())
        contact = self._newsletter_contact('news@kunde.de')
        self.assertEqual(contact.list_ids, newsletter)
        self.assertNotIn(service.id, contact.list_ids.ids)
        self.assertNotIn(prefix_list.id, contact.list_ids.ids)
        self.assertTrue(license.newsletter_optin_at)
        self.assertGreaterEqual(license.newsletter_optin_at, license.newsletter_optin_requested_at)
        self.assertEqual(self.env['wb.license.event'].search_count([
            ('license_id', '=', license.id), ('event_type', '=', 'newsletter_optin')]), 1)
        # Zweite Bestaetigung: kein zweiter Nachweis
        first = license.newsletter_optin_at
        self.assertTrue(license._wb_newsletter_confirm())
        self.assertEqual(license.newsletter_optin_at, first)

        # Ablauf und Widerruf melden vom Newsletter nicht ab.
        license.write({'state': 'expired'})
        license.write({'state': 'revoked'})
        sub = self.env['mailing.subscription'].search([
            ('contact_id', '=', contact.id), ('list_id', '=', newsletter.id)])
        self.assertTrue(sub)
        self.assertFalse(sub.opt_out)

    def test_unconfirmed_request_deleted_after_30_days(self):
        """#100: unbestaetigte Anfragen (Adresse, Zeitpunkt, Event mit IP/UA)
        nach 30 Tagen loeschen; bestaetigte bleiben als Nachweis."""
        self._newsletter_setup()
        alt = self._request_newsletter('alt@kunde.de', 'db-uuid-10')
        bestaetigt = self._request_newsletter('ok@kunde.de', 'db-uuid-11')
        bestaetigt._wb_newsletter_confirm()
        frisch = self._request_newsletter('neu@kunde.de', 'db-uuid-12')
        vor_31_tagen = fields.Datetime.now() - timedelta(days=31)
        (alt | bestaetigt).sudo().write({'newsletter_optin_requested_at': vor_31_tagen})

        self.env['wb.license.event']._cron_apply_retention()
        (alt | bestaetigt | frisch).invalidate_recordset()
        self.assertFalse(alt.newsletter_optin_email)
        self.assertFalse(alt.newsletter_optin_requested_at)
        self.assertFalse(self.env['wb.license.event'].search_count([
            ('license_id', '=', alt.id), ('event_type', '=', 'newsletter_optin_requested')]))
        self.assertEqual(bestaetigt.newsletter_optin_email, 'ok@kunde.de')
        self.assertTrue(bestaetigt.newsletter_optin_at)
        self.assertEqual(frisch.newsletter_optin_email, 'neu@kunde.de')

    def test_confirmation_event_stores_hash_not_address(self):
        self._newsletter_setup()
        license = self._request_newsletter('hash@kunde.de', 'db-uuid-13')
        license._wb_newsletter_confirm()
        event = self.env['wb.license.event'].search([
            ('license_id', '=', license.id), ('event_type', '=', 'newsletter_optin')])
        self.assertIn(hashlib.sha256(b'hash@kunde.de').hexdigest(), event.details)
        self.assertNotIn('hash@kunde.de', event.details)

    def test_newsletter_token_valid_expired_forged(self):
        self._newsletter_setup()
        license = self._request_newsletter('news4@kunde.de', 'db-uuid-8')
        url = license._wb_newsletter_confirm_url()
        _lid, expires, token = url.rsplit('/', 3)[1:]
        self.assertTrue(license._wb_newsletter_check_token(expires, token))
        self.assertFalse(license._wb_newsletter_check_token(expires, token[:-1] + 'x'))
        self.assertFalse(license._wb_newsletter_check_token(int(expires) + 1, token),
                         "Ablaufzeit ist mitsigniert.")
        past = int((fields.Datetime.now() - timedelta(minutes=1)).timestamp())
        self.assertFalse(license._wb_newsletter_check_token(
            past, license._wb_newsletter_token(past)), "Abgelaufener Token.")
        other = self._request_newsletter('news5@kunde.de', 'db-uuid-9')
        self.assertFalse(other._wb_newsletter_check_token(expires, token),
                         "Token gilt nur fuer seine Lizenz.")
        self.assertFalse(license._wb_newsletter_check_token('kaputt', token))

    def test_newsletter_optin_resubscribes_after_opt_out(self):
        newsletter = self._newsletter_setup()
        contact = self.env['mailing.contact'].create({
            'name': 'news3', 'email': 'news3@kunde.de', 'list_ids': [(6, 0, newsletter.ids)]})
        sub = self.env['mailing.subscription'].search([
            ('contact_id', '=', contact.id), ('list_id', '=', newsletter.id)])
        sub.opt_out = True
        license = self._request_newsletter('News3@Kunde.de', 'db-uuid-7')
        self.assertTrue(sub.opt_out, "Vor der Bestaetigung bleibt opt_out.")
        license._wb_newsletter_confirm()
        self.assertFalse(sub.opt_out)
        self.assertEqual(self.env['mailing.contact'].search_count(
            [('email_normalized', '=', 'news3@kunde.de')]), 1)

    def test_newsletter_optin_without_newsletter_list_sends_nothing(self):
        self.product_template.wb_newsletter_list_id = False
        license = self._request_newsletter('news2@kunde.de', 'db-uuid-6')
        self.assertFalse(self._confirm_mails(license))
        self.assertFalse(license._wb_newsletter_confirm())
        self.assertFalse(self._newsletter_contact('news2@kunde.de'))
        self.assertFalse(license.newsletter_optin_at)
        # Anfrage trotzdem dokumentiert
        self.assertTrue(license.newsletter_optin_requested_at)
        from odoo.addons.wb_subscription.models import wb_license_key as modul
        with patch.object(modul._logger, 'info') as info:
            license._wb_newsletter_send_confirmation()
        meldungen = [c.args[0] % c.args[1:] for c in info.call_args_list]
        self.assertTrue(any('keine Newsletter-Liste' in m for m in meldungen), meldungen)
        self.assertFalse(any('news2@kunde.de' in m for m in meldungen))

    def test_optin_failed_event_without_address(self):
        """Fehlt mass_mailing, haelt das Event nur den Grund fest, nicht die
        Adresse: fuer diesen Event-Typ gilt keine Loeschfrist."""
        license, _code = self._make_issued_license()
        original_get = Environment.get

        def ohne_mass_mailing(env, name, default=None):
            if name == 'mailing.contact':
                return default
            return original_get(env, name, default)

        with patch.object(Environment, 'get', ohne_mass_mailing):
            self.assertFalse(license._add_to_product_newsletter('fehl@kunde.de'))
        event = self.env['wb.license.event'].search([
            ('license_id', '=', license.id),
            ('event_type', '=', 'newsletter_optin_failed')])
        self.assertEqual(len(event), 1)
        self.assertEqual(json.loads(event.details),
                         {'reason': 'mass_mailing_not_installed'})

    def test_migration_removes_address_from_old_optin_failed_events(self):
        license, _code = self._make_issued_license()
        Event = self.env['wb.license.event']
        alt = Event.log_event(license, 'newsletter_optin_failed', details={
            'reason': 'mass_mailing_not_installed', 'email': 'alt@kunde.de'})
        neu = Event.log_event(license, 'newsletter_optin_failed', details={
            'reason': 'mass_mailing_not_installed'})
        einwilligung = Event.log_event(license, 'privacy_accepted', details={
            'email': 'nachweis@kunde.de'})
        kaputt = Event.log_event(license, 'newsletter_optin_failed',
                                 details='kein JSON')
        liste = Event.log_event(license, 'newsletter_optin_failed', details='[]')
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            'migrations', '19.0.2.19.2', 'post-migration.py')
        spec = importlib.util.spec_from_file_location('wb_sub_mig_19_0_2_19_2', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, None)  # Neuinstallation: nichts anfassen
        alt.invalidate_recordset(['details'])
        self.assertIn('alt@kunde.de', alt.details)
        for _lauf in range(2):  # idempotent
            module.migrate(self.env.cr, '19.0.2.19.1')
            (alt | neu | einwilligung | kaputt | liste).invalidate_recordset(['details'])
            self.assertEqual(json.loads(alt.details),
                             {'reason': 'mass_mailing_not_installed'})
            self.assertEqual(json.loads(neu.details),
                             {'reason': 'mass_mailing_not_installed'})
            self.assertIn('nachweis@kunde.de', einwilligung.details,
                          "Einwilligungsnachweise bleiben unberuehrt.")
            self.assertEqual(kaputt.details, 'kein JSON')
            self.assertEqual(liste.details, '[]')


@tagged('wb_subscription', 'wb_activate_consents', '-at_install', 'post_install')
class TestNewsletterOptinRoute(HttpCase):
    """Oeffentliche Bestaetigungsroute: GET zeigt nur, POST mit CSRF bestaetigt."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = Fernet.generate_key().decode('utf-8')
        gen = cls.env['wb.key.generator']
        newsletter = cls.env['mailing.list'].create({'name': 'Newsletter Route'})
        tmpl = cls.env['product.template'].create({
            'name': 'NLRT Lizenz-Produkt', 'wb_is_license_product': True,
            'wb_technical_code': 'NLRT', 'wb_newsletter_list_id': newsletter.id})
        partner = cls.env['res.partner'].create({'name': 'Route-Kunde', 'email': 'r@example.com'})
        code = gen.generate_activation_code()
        cls.license = cls.env['wb.license.key'].create({
            'product_id': tmpl.product_variant_id.id, 'partner_id': partner.id,
            'state': 'issued', 'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=365),
            'activation_hash': gen.hash_activation_code(code),
            'activation_expires_at': fields.Datetime.now() + timedelta(days=90),
        })
        cls.license.activate_with_code(code, 'route.example.com', 'db-route', consents={
            'eula': True, 'terms': True, 'privacy': True, 'refund_waiver': True,
            'newsletter': True, 'email': 'route@kunde.de'})
        cls.path = cls.license._wb_newsletter_confirm_url().split('//', 1)[1].split('/', 1)[1]
        cls.path = '/' + cls.path

    @classmethod
    def tearDownClass(cls):
        if cls._fernet_env_backup is None:
            os.environ.pop('WB_SUBSCRIPTION_FERNET_KEY', None)
        else:
            os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = cls._fernet_env_backup
        super().tearDownClass()

    def _csrf(self, html):
        m = re.search(r'name="csrf_token" value="([^"]+)"', html)
        self.assertTrue(m, "Formular mit CSRF-Token erwartet")
        return m.group(1)

    def test_get_does_not_confirm_post_does(self):
        resp = self.url_open(self.path)
        self.assertEqual(resp.status_code, 200)
        self.license.invalidate_recordset()
        self.assertFalse(self.license.newsletter_optin_at, "GET bestaetigt nicht.")
        token = self._csrf(resp.text)
        resp = self.url_open(self.path, data={'csrf_token': token})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('angemeldet', resp.text)
        self.license.invalidate_recordset()
        self.assertTrue(self.license.newsletter_optin_at)

    def test_post_without_csrf_is_rejected(self):
        resp = self.url_open(self.path, data={'x': '1'})
        self.assertEqual(resp.status_code, 400)
        self.license.invalidate_recordset()
        self.assertFalse(self.license.newsletter_optin_at)

    def test_forged_and_expired_token(self):
        forged = self.path[:-1] + ('a' if self.path[-1] != 'a' else 'b')
        resp = self.url_open(forged)
        self.assertIn('ungültig', resp.text)
        lid, _exp, _tok = self.path.rsplit('/', 3)[1:]
        past = int((fields.Datetime.now() - timedelta(minutes=1)).timestamp())
        expired = '/wb/newsletter/bestaetigen/%s/%s/%s' % (
            lid, past, self.license._wb_newsletter_token(past))
        resp = self.url_open(expired)
        self.assertIn('ungültig', resp.text)
        self.license.invalidate_recordset()
        self.assertFalse(self.license.newsletter_optin_at)
