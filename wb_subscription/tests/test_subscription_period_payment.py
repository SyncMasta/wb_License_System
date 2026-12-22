# -*- coding: utf-8 -*-
"""Bezahlte Abo-Rechnung verlängert die Lizenz bis zum Periodenende (#102-#106).

Odoo 19 EE schreibt die abgerechnete Periode an die Rechnungszeile
(``subscription_id``, ``deferred_start_date``, ``deferred_end_date``). Die
Lizenz gilt bis zum ``deferred_end_date`` der zuletzt bezahlten Periode.
Lizenzpläne sind am Periodenanfang ausgerichtet (``billing_first_day``).

Zahlungen laufen, wo möglich, über ``account.payment.register``:
- Journal mit Zwischenkonto (wie Stripe/Mollie auf my., Konto 1203):
  Zahlung mit Buchungssatz, Abgleich → ``_invoice_paid_hook``, danach
  ``matched_payment_ids``; keine Doppelausgabe; Lösen des Abgleichs → #104
- Journal ohne Zwischenkonto: Zahlung ohne Buchungssatz → 'in_payment' über
  ``matched_payment_ids``

Fester Starttag 02.12.2026 (freeze_time).
"""
import os
from datetime import date, timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from freezegun import freeze_time
from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, new_test_user, tagged

START = '2026-12-02'


@tagged('wb_subscription', 'wb_period_payment', '-at_install', 'post_install')
class TestSubscriptionPeriodPayment(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = Fernet.generate_key().decode('utf-8')
        cls.gen = cls.env['wb.key.generator']
        cls.plans = {
            name: cls.env['sale.subscription.plan'].create({
                'name': 'PERP %s' % name,
                'billing_period_value': value,
                'billing_period_unit': unit,
                'billing_first_day': True,
            })
            for name, value, unit in (('monat', 1, 'month'), ('quartal', 3, 'month'),
                                      ('jahr', 1, 'year'))
        }
        cls.tmpl = cls.env['product.template'].create({
            'name': 'PERP Lizenz-Produkt',
            'wb_is_license_product': True,
            'wb_technical_code': 'PERP',
            'list_price': 120.0,
            'type': 'service',
            'recurring_invoice': True,
            'wb_default_subscription_plan_id': cls.plans['monat'].id,
        })
        cls.product = cls.tmpl.product_variant_id
        cls.partner = cls.env['res.partner'].create({
            'name': 'Perioden-Kunde GmbH', 'email': 'perioden@example.com'})

        company = cls.env.company
        # Zwischenkonto wie "1203 Ausstehende Eingaenge" (Stripe/Mollie auf my.)
        cls.zwischenkonto = cls.env['account.account'].create({
            'name': 'WB-Test Ausstehende Eingaenge',
            'code': 'WBT1203',
            'account_type': 'asset_current',
            'reconcile': True,
        })
        cls.journal_zwischen = cls.env['account.journal'].create({
            'name': 'WB-Test Zahlungsanbieter', 'code': 'WBTZ', 'type': 'bank',
            'company_id': company.id,
        })
        cls.journal_zwischen.inbound_payment_method_line_ids.payment_account_id = cls.zwischenkonto
        cls.journal_ohne = cls.env['account.journal'].create({
            'name': 'WB-Test Bank ohne Zwischenkonto', 'code': 'WBTO', 'type': 'bank',
            'company_id': company.id,
        })
        cls.journal_ohne.inbound_payment_method_line_ids.payment_account_id = False
        cls.buchhalter = new_test_user(
            cls.env, login='wb_test_buchhaltung', groups='base.group_user,account.group_account_invoice')

    @classmethod
    def tearDownClass(cls):
        if cls._fernet_env_backup is None:
            os.environ.pop('WB_SUBSCRIPTION_FERNET_KEY', None)
        else:
            os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = cls._fernet_env_backup
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        Key = type(self.env['wb.license.key'])
        self.mails = patch.object(Key, '_send_template').start()
        patch.object(Key, '_send_telegram').start()
        self.telegram = patch.object(
            type(self.env['wb.telegram.notifier']), 'send_message').start()
        self.addCleanup(patch.stopall)
        self.freezer = freeze_time(START)
        self.freezer.start()
        self.addCleanup(self.freezer.stop)

    # ------------------------------------------------------------ Helfer

    def _order(self, plan='monat'):
        self.tmpl.wb_default_subscription_plan_id = self.plans[plan]
        order = self.env['sale.order'].sudo().create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1,
                                   'price_unit': 120.0})],
        })
        order.action_confirm()
        self.assertTrue(order.is_subscription)
        self.assertFalse(order.end_date, "Kein festes Ende mehr (#102).")
        return order

    def _invoice(self, order, post=True, due=None):
        move = order._create_invoices()
        line = move.invoice_line_ids.filtered(lambda l: l.product_id == self.product)
        self.assertEqual(line.subscription_id, order)
        self.assertTrue(line.deferred_end_date, "Odoo setzt das Periodenende.")
        if due:
            move.write({'invoice_payment_term_id': False, 'invoice_date_due': due})
        if post:
            move.action_post()
        return move, line.deferred_end_date

    def _register(self, move, journal, user=None):
        env = self.env(user=user) if user else self.env
        return env['account.payment.register'].with_context(
            active_model='account.move', active_ids=move.ids,
        ).create({'journal_id': journal.id})._create_payments()

    def _key(self, order):
        return self.env['wb.license.key'].search([('sale_order_id', '=', order.id)])

    def _events(self, key, typ):
        return self.env['wb.license.event'].search_count([
            ('license_id', '=', key.id), ('event_type', '=', typ)])

    def _activities(self, record):
        return self.env['mail.activity'].search([
            ('res_model', '=', record._name), ('res_id', '=', record.id)])

    # ------------------------------------------------------------ Perioden

    def test_plans_first_period_end(self):
        """Monat/Jahr bis 31.12., Quartal bis Ende Februar (Odoo richtet am
        Monatsanfang aus, Periode 3 Monate)."""
        erwartet = {'monat': date(2026, 12, 31), 'quartal': date(2027, 2, 28),
                    'jahr': date(2026, 12, 31)}
        for plan, ende_erwartet in erwartet.items():
            with self.subTest(plan=plan):
                order = self._order(plan)
                move, ende = self._invoice(order)
                self.assertEqual(ende, ende_erwartet)
                self._register(move, self.journal_ohne)
                self.assertEqual(self._key(order).valid_to, ende_erwartet)

    def test_payment_with_clearing_account_issues_once(self):
        """Zwischenkonto: Abgleich → _invoice_paid_hook; danach verknuepft das
        Register matched_payment_ids → kein zweites Ausstellen."""
        order = self._order()
        move, ende = self._invoice(order)
        payment = self._register(move, self.journal_zwischen)
        self.assertTrue(payment.move_id, "Zahlung mit Buchungssatz")
        self.assertIn(move.payment_state, ('paid', 'in_payment'))
        key = self._key(order)
        self.assertEqual(len(key), 1)
        self.assertEqual(key.valid_to, ende)
        self.assertEqual(self._events(key, 'key_generated'), 1)
        self.assertTrue(move.wb_license_extended)
        move._invoice_paid_hook()
        self.assertEqual(len(self._key(order)), 1)
        self.assertEqual(self._events(key, 'renewal'), 0)

    def _mit_buchhaltung(self):
        """Wie in WB `Main`: Die Enterprise-Buchhaltung (Modul `accountant`)
        meldet bezahlte Rechnungen als 'in_payment' und erzwingt fuer Zahlungen
        ohne Zwischenkonto keinen Buchungssatz. Ohne das Modul (reine
        Test-DB) bucht Odoo jede Zahlung sofort und die Rechnung ist 'paid'.
        Der Hook wird hier gesetzt, damit die Tests denselben Fall pruefen wie
        das Livesystem, unabhaengig von den installierten Modulen."""
        self.startPatcher(patch.object(
            type(self.env['account.move']), '_get_invoice_in_payment_state',
            return_value='in_payment'))

    def test_payment_without_journal_entry(self):
        self._mit_buchhaltung()
        order = self._order()
        move, ende = self._invoice(order)
        payment = self._register(move, self.journal_ohne)
        self.assertFalse(payment.move_id, "Zahlung ohne Buchungssatz")
        self.assertEqual(move.payment_state, 'in_payment')
        self.assertEqual(self._key(order).valid_to, ende, "'in_payment' gilt (#103).")

    def test_two_periods(self):
        order = self._order()
        move1, ende1 = self._invoice(order)
        self._register(move1, self.journal_zwischen)
        key = self._key(order)
        with freeze_time('2027-01-01'):
            move2, ende2 = self._invoice(order)
            self.assertEqual(ende2, date(2027, 1, 31))
            self._register(move2, self.journal_zwischen)
        self.assertEqual(key.valid_to, ende2)
        self.assertEqual(self._events(key, 'renewal'), 1)

    def test_partial_payment_does_not_extend(self):
        order = self._order()
        move, _ende = self._invoice(order)
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=move.ids,
        ).create({'journal_id': self.journal_zwischen.id,
                  'amount': move.amount_total / 2})._create_payments()
        self.assertEqual(move.payment_state, 'partial')
        self.assertFalse(self._key(order))
        self.assertFalse(move.wb_license_extended)

    def test_invoice_without_license(self):
        plain = self.env['product.template'].create({
            'name': 'Plain Service', 'type': 'service', 'list_price': 50.0,
            'invoice_policy': 'order'}).product_variant_id
        move = self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': self.partner.id,
            'invoice_line_ids': [(0, 0, {'product_id': plain.id, 'quantity': 1,
                                         'price_unit': 50.0})],
        })
        move.action_post()
        self._register(move, self.journal_zwischen)
        self.assertIn(move.payment_state, ('paid', 'in_payment'))
        self.assertFalse(move.wb_has_license_lines)
        self.assertFalse(move.wb_license_extended)
        move.line_ids.remove_move_reconcile()
        self.assertFalse(self.telegram.called)

    def test_expired_key_becomes_active(self):
        order = self._order()
        key = self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': self.partner.id,
            'sale_order_id': order.id, 'state': 'expired',
            'valid_from': date(2025, 11, 1), 'valid_to': date(2026, 10, 31),
            'activated_at': fields.Datetime.now() - timedelta(days=400),
        })
        move, ende = self._invoice(order)
        self._register(move, self.journal_zwischen)
        self.assertEqual(key.state, 'active')
        self.assertEqual(key.valid_to, ende)

    def test_unactivated_key_with_expired_window_gets_new_code(self):
        order = self._order()
        alter_code = self.gen.generate_activation_code()
        key = self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': self.partner.id,
            'sale_order_id': order.id, 'state': 'issued',
            'valid_from': date(2025, 11, 1), 'valid_to': date(2026, 10, 31),
            'activation_hash': self.gen.hash_activation_code(alter_code),
            'activation_expires_at': fields.Datetime.now() - timedelta(days=300),
        })
        move, ende = self._invoice(order)
        self._register(move, self.journal_zwischen)
        self.assertEqual(key.state, 'issued')
        self.assertEqual(key.valid_to, ende)
        self.assertFalse(self.gen.verify_activation_code(alter_code, key.activation_hash))
        self.assertEqual(self._events(key, 'activation_code_reissued'), 1)

    # ---------------------------------------------- Ablauf und Erinnerungen

    def _bezahlte_erste_periode(self):
        order = self._order()
        move, _ende = self._invoice(order)
        self._register(move, self.journal_zwischen)
        key = self._key(order)
        key.write({'state': 'active', 'activated_at': fields.Datetime.now()})
        return order, key

    def _abgelaufen_gemeldet(self):
        return any(c.args and c.args[0] == 'wb_subscription.mail_template_license_expired'
                   for c in self.mails.call_args_list)

    def test_subscription_key_stays_active_until_due_plus_14(self):
        """K1 (#105): Periode vorbei, Rechnung der neuen Periode offen →
        aktiv bis Zahlungsziel + 14 Tage, keine Ablauf-Mail; verspaetete
        Zahlung innerhalb der Frist verlaengert normal."""
        order, key = self._bezahlte_erste_periode()
        self.assertEqual(key.valid_to, date(2026, 12, 31))
        with freeze_time('2027-01-02'):
            move2, ende2 = self._invoice(order, due=date(2027, 1, 10))
        with freeze_time('2027-01-24'):
            self.env['wb.license.key']._cron_update_states()
            self.assertEqual(key.state, 'active')
            self.assertFalse(self._abgelaufen_gemeldet())
            self._register(move2, self.journal_zwischen)
        self.assertEqual(key.valid_to, ende2)
        self.assertEqual(key.state, 'active')

    def test_subscription_key_follows_old_path_after_deadline(self):
        order, key = self._bezahlte_erste_periode()
        with freeze_time('2027-01-02'):
            self._invoice(order, due=date(2027, 1, 10))
        with freeze_time('2027-01-25'):
            self.env['wb.license.key']._cron_update_states()
        self.assertIn(key.state, ('grace', 'expired'),
                      "Nach Ziel + 14 Tagen gilt der bisherige Weg (grace/expired).")

    def test_not_yet_invoiced_counts_from_valid_to(self):
        _order, key = self._bezahlte_erste_periode()
        with freeze_time('2027-01-14'):
            self.env['wb.license.key']._cron_update_states()
            self.assertEqual(key.state, 'active')
        with freeze_time('2027-01-15'):
            self.env['wb.license.key']._cron_update_states()
            self.assertNotEqual(key.state, 'active')

    def test_no_renewal_reminder_for_running_subscription(self):
        _order, key = self._bezahlte_erste_periode()
        ohne_abo = self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': self.partner.id,
            'state': 'active', 'activated_at': fields.Datetime.now(),
            'valid_from': date(2026, 1, 1), 'valid_to': date(2026, 12, 31),
        })
        self.env['wb.license.key']._cron_send_renewal_reminders()
        self.assertFalse(key.notified_renewal_30d_at)
        self.assertTrue(ohne_abo.notified_renewal_30d_at, "Ohne Abo bleibt die Erinnerung.")

    # ------------------------------------------------------- Rueckabwicklung

    def test_unreconcile_with_journal_entry_notifies_once(self):
        """Echtbetrieb (#104): Abgleich der Zahlung mit Buchungssatz loesen →
        account.partial.reconcile.unlink → eine Meldung, keine Ruecknahme.
        Als Buchhaltungsbenutzer ohne Lizenzgruppe (W1)."""
        order = self._order()
        move, ende = self._invoice(order)
        self._register(move, self.journal_zwischen, user=self.buchhalter)
        key = self._key(order)
        self.assertEqual(key.valid_to, ende)
        move.with_user(self.buchhalter).line_ids.remove_move_reconcile()
        self.assertNotIn(move.payment_state, ('paid', 'in_payment'))
        self.assertEqual(key.valid_to, ende)
        self.assertEqual(len(self._activities(key)), 1)
        self.assertEqual(self.telegram.call_count, 1)
        self.assertTrue(move.wb_reversal_notified)
        move._wb_notify_license_reversal('payment')
        self.assertEqual(self.telegram.call_count, 1)

    def test_payment_without_entry_reset_notifies(self):
        self._mit_buchhaltung()
        order = self._order()
        move, ende = self._invoice(order)
        payment = self._register(move, self.journal_ohne, user=self.buchhalter)
        key = self._key(order)
        payment.with_user(self.buchhalter).action_draft()
        self.assertNotIn(move.payment_state, ('paid', 'in_payment'))
        self.assertEqual(key.valid_to, ende)
        self.assertEqual(len(self._activities(key)), 1)

    def test_refund_does_not_extend_but_notifies_once(self):
        order = self._order()
        move, ende = self._invoice(order)
        self._register(move, self.journal_zwischen)
        key = self._key(order)
        refund = move._reverse_moves()
        # _post statt action_post: action_post kann in dieser DB einen Dialog
        # (Gutschriftgrund, Modul wb_anpassungen) zurueckgeben statt zu buchen
        refund._post(soft=False)
        self.assertEqual(key.valid_to, ende, "Gutschrift nimmt nichts zurück (#104).")
        self.assertEqual(len(self._activities(key)), 1)
        self.assertTrue(refund.wb_reversal_notified)
        refund._wb_notify_license_reversal('refund')
        self.assertEqual(len(self._activities(key)), 1)

    def test_refund_of_invoice_without_issuance_is_silent(self):
        order = self._order()
        move, _ende = self._invoice(order)
        self.assertFalse(move.wb_license_extended)
        refund = move._reverse_moves()
        refund._post(soft=False)
        self.assertFalse(refund.wb_reversal_notified)
        self.assertFalse(self.telegram.called)

    # ------------------------------------------------------------ Fehler (W2)

    def test_failing_issuance_notifies_and_keeps_marker(self):
        order = self._order()
        move, _ende = self._invoice(order)
        with patch.object(type(order), '_wb_issue_license_keys', side_effect=RuntimeError('x')), \
                self.assertLogs('odoo.addons.wb_subscription.models.account_move',
                                level='ERROR') as logs:
            self._register(move, self.journal_zwischen)
        self.assertIn('fehlgeschlagen', logs.output[0])
        self.assertFalse(move.wb_license_extended)
        self.assertEqual(len(self._activities(move)), 1)
        self.assertEqual(self.telegram.call_count, 1)

    def test_marker_only_with_issuance_or_repayment(self):
        """W2/W4: Der Meldemarker wird zurueckgesetzt, wenn die Rechnung
        Lizenzen ausgestellt hat und (wieder) bezahlt ist; eine Rechnung, die
        nie etwas ausgestellt hat, setzt nichts."""
        order = self._order()
        move, _ende = self._invoice(order)
        with patch.object(type(order), '_wb_issue_license_keys', return_value=False):
            move._invoice_paid_hook()
        self.assertFalse(move.wb_license_extended)
        self._register(move, self.journal_zwischen)
        self.assertTrue(move.wb_license_extended)
        move.sudo().write({'wb_reversal_notified': True})
        # Wieder bezahlt gemeldet, ohne neue Verlaengerung: Marker zurueck, damit
        # eine spaetere Ruecklastschrift erneut gemeldet wird (W4). Vorher blieb
        # er stehen, das unterdrueckte die zweite Meldung.
        move._invoice_paid_hook()
        self.assertFalse(move.wb_reversal_notified)

    def test_unreconcile_reconcile_unreconcile_notifies_twice(self):
        """W4: Loesen → neu abgleichen → Ruecklastschrift meldet erneut."""
        order = self._order()
        move, _ende = self._invoice(order)
        self._register(move, self.journal_zwischen)
        key = self._key(order)
        move.line_ids.remove_move_reconcile()
        self.assertEqual(self.telegram.call_count, 1)
        self._register(move, self.journal_zwischen)
        self.assertFalse(move.wb_reversal_notified)
        move.line_ids.remove_move_reconcile()
        self.assertEqual(self.telegram.call_count, 2)
        self.assertEqual(len(self._activities(key)), 2)

    # ------------------------------------------------- Erstzahlung spaet (W1)

    def test_first_payment_after_period_end(self):
        with freeze_time('2026-12-20'):
            order = self._order()
            move, ende = self._invoice(order)
        self.assertEqual(ende, date(2026, 12, 31))
        with freeze_time('2027-01-03'):
            self._register(move, self.journal_zwischen)
        key = self._key(order)
        self.assertEqual(len(key), 1, "Schluessel trotz Zahlung nach Periodenende")
        self.assertEqual(key.valid_from, date(2026, 12, 20))
        self.assertEqual(key.valid_to, date(2026, 12, 31))

    # ------------------------------------------------- Bestaetigen (W2)

    def test_confirm_rejects_unaligned_plan_and_non_recurring(self):
        plan = self.env['sale.subscription.plan'].create({
            'name': 'PERP ohne', 'billing_period_value': 1,
            'billing_period_unit': 'month', 'billing_first_day': False})
        order = self.env['sale.order'].sudo().create({
            'partner_id': self.partner.id, 'plan_id': plan.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1})],
        })
        with self.assertRaises(UserError):
            order.action_confirm()
        einmalig = self.env['product.template'].create({
            'name': 'PERP einmalig', 'wb_is_license_product': True,
            'wb_technical_code': 'PERE', 'type': 'service'}).product_variant_id
        order2 = self.env['sale.order'].sudo().create({
            'partner_id': self.partner.id, 'plan_id': self.plans['monat'].id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1}),
                           (0, 0, {'product_id': einmalig.id, 'product_uom_qty': 1})],
        })
        with self.assertRaises(UserError):
            order2.action_confirm()

    # ------------------------------------------- Verlaengerung/Planwechsel (W3)

    def _renewal(self, order, plan=None):
        move, _ende = self._invoice(order)
        self._register(move, self.journal_zwischen)
        key = self._key(order)
        renewal = self.env['sale.order'].browse(order.prepare_renewal_order()['res_id'])
        if plan:
            renewal.plan_id = self.plans[plan]
        renewal.action_confirm()
        self.assertEqual(order.subscription_state, '5_renewed')
        return key, renewal

    def test_renewal_same_plan_keeps_key(self):
        order = self._order()
        key, renewal = self._renewal(order)
        self.assertEqual(key.sale_order_id, renewal, "Schluessel zieht zum Nachfolger um")
        self.assertEqual(key._wb_running_subscription(), renewal)
        with freeze_time('2027-01-01'):
            move, ende = self._invoice(renewal)
            self._register(move, self.journal_zwischen)
        self.assertEqual(self.env['wb.license.key'].search_count([
            ('sale_order_id', 'in', (order | renewal).ids)]), 1, "kein neuer Schluessel")
        self.assertEqual(key.valid_to, ende)
        self.assertEqual(self._events(key, 'key_generated'), 1)

    def test_plan_change_month_to_year(self):
        order = self._order()
        key, renewal = self._renewal(order, plan='jahr')
        self.assertEqual(renewal.plan_id, self.plans['jahr'])
        with freeze_time('2027-01-01'):
            move, ende = self._invoice(renewal)
            self._register(move, self.journal_zwischen)
        self.assertEqual(ende, date(2027, 12, 31))
        self.assertEqual(key.valid_to, ende)
        self.assertEqual(len(self.env['wb.license.key'].search([
            ('sale_order_id', 'in', (order | renewal).ids)])), 1)

    def test_old_period_invoice_paid_after_renewal(self):
        """W-neu-1: Die Rechnung des alten Auftrags wird erst nach der
        Verlaengerung bezahlt → kein Schluessel am alten Auftrag, der
        Nachfolger fuehrt; dessen Rechnung verlaengert denselben Schluessel."""
        order = self._order()
        move1, ende1 = self._invoice(order)  # gebucht, noch offen
        renewal = self.env['sale.order'].browse(order.prepare_renewal_order()['res_id'])
        renewal.action_confirm()
        self.assertEqual(order.subscription_state, '5_renewed')
        self._register(move1, self.journal_zwischen)
        keys = self.env['wb.license.key'].search([('sale_order_id', 'in', (order | renewal).ids)])
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys.sale_order_id, renewal)
        self.assertEqual(keys.valid_to, ende1)
        with freeze_time('2027-01-01'):
            move2, ende2 = self._invoice(renewal)
            self._register(move2, self.journal_zwischen)
        self.assertEqual(keys.valid_to, ende2)
        # Erneuter Abgleich der alten Rechnung (W4): kein neuer Schluessel,
        # valid_to wird nicht verkuerzt
        move1._invoice_paid_hook()
        self.assertEqual(self.env['wb.license.key'].search_count(
            [('sale_order_id', 'in', (order | renewal).ids)]), 1)
        self.assertEqual(keys.valid_to, ende2)
        self.assertEqual(self._events(keys, 'key_generated'), 1)

    def test_renewal_chain_a_b_c(self):
        a = self._order()
        key, b = self._renewal(a)
        with freeze_time('2027-01-01'):
            move_b, ende_b = self._invoice(b)
            self._register(move_b, self.journal_zwischen)
            c = self.env['sale.order'].browse(b.prepare_renewal_order()['res_id'])
            c.action_confirm()
        self.assertEqual(b.subscription_state, '5_renewed')
        self.assertEqual(key.sale_order_id, c)
        self.assertEqual(key._wb_running_subscription(), c)
        self.assertEqual(a._wb_current_renewal(), c)
        self.assertEqual(a._wb_renewal_chain(), a | b | c)
        # Alte Rechnungen von A und B erneut abgeglichen: nichts Neues
        for move in (a | b).invoice_ids:
            move._invoice_paid_hook()
        self.assertEqual(self.env['wb.license.key'].search_count(
            [('sale_order_id', 'in', (a | b | c).ids)]), 1)
        self.assertEqual(key.valid_to, ende_b)

    def test_late_first_payment_key_can_be_activated(self):
        """Nach W1 entsteht ein Schluessel 'issued' mit valid_to in der
        Vergangenheit. Er laesst sich aktivieren (Aktivierung prueft nur das
        Aktivierungsfenster) und bleibt bei laufendem Abo in der Kulanzfrist
        aktiv (#105)."""
        with freeze_time('2026-12-20'):
            order = self._order()
            move, _ende = self._invoice(order, due=date(2026, 12, 31))
        with freeze_time('2027-01-03'):
            self._register(move, self.journal_zwischen)
            key = self._key(order)
            ticket = self.env['wb.activation.ticket'].sudo().search(
                [('license_id', '=', key.id)], limit=1)
            code = self.gen.decrypt_code(ticket.encrypted_code)
            result = key.activate_with_code(code, 'spaet.example.com', 'db-spaet')
            self.assertEqual(result['status'], 'ok', result)
            self.assertEqual(key.state, 'active')
            self.env['wb.license.key']._cron_update_states()
            self.assertEqual(key.state, 'active', "valid_to 31.12. + 14 Tage Kulanz")

    def test_non_license_order_with_unaligned_plan_confirms(self):
        plan = self.env['sale.subscription.plan'].create({
            'name': 'PERP ohne Ausrichtung', 'billing_period_value': 1,
            'billing_period_unit': 'month', 'billing_first_day': False})
        produkt = self.env['product.template'].create({
            'name': 'PERP kein Lizenzprodukt', 'type': 'service',
            'recurring_invoice': True, 'invoice_policy': 'order'}).product_variant_id
        order = self.env['sale.order'].sudo().create({
            'partner_id': self.partner.id, 'plan_id': plan.id,
            'order_line': [(0, 0, {'product_id': produkt.id, 'product_uom_qty': 1})],
        })
        order.action_confirm()
        self.assertEqual(order.state, 'sale')

    # ------------------------------------------------- Bestand und Dashboard

    def test_keys_without_order_unchanged_by_state_cron(self):
        """Die Schluessel auf my. haben kein sale_order_id (NFR/manuell): der
        Zustands-Cron behandelt sie wie bisher (laufend → bleibt aktiv)."""
        key = self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': self.partner.id,
            'state': 'active', 'activated_at': fields.Datetime.now(),
            'valid_from': date(2026, 1, 1), 'valid_to': date(2027, 6, 30),
        })
        self.assertFalse(key._wb_running_subscription())
        self.env['wb.license.key']._cron_update_states()
        self.assertEqual(key.state, 'active')
        self.assertEqual(key.valid_to, date(2027, 6, 30))

    def test_dashboard_expiring_ignores_running_subscriptions(self):
        before = self.env['wb.dashboard']._kpi_data()['expiring_30d']
        self._bezahlte_erste_periode()  # valid_to 31.12., laufendes Abo
        self.assertEqual(self.env['wb.dashboard']._kpi_data()['expiring_30d'], before)
        self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': self.partner.id,
            'state': 'active', 'activated_at': fields.Datetime.now(),
            'valid_from': date(2026, 1, 1), 'valid_to': date(2026, 12, 31),
        })
        self.assertEqual(self.env['wb.dashboard']._kpi_data()['expiring_30d'], before + 1)

    def test_reversed_invoice_not_counted_as_open(self):
        order, key = self._bezahlte_erste_periode()
        with freeze_time('2027-01-02'):
            move2, _ende = self._invoice(order, due=date(2027, 1, 3))
            move2._reverse_moves(cancel=True)
        self.assertEqual(move2.payment_state, 'reversed')
        # ohne offene Rechnung zaehlt valid_to + 14
        self.assertEqual(key._wb_abo_zahlfrist(order), date(2027, 1, 14))
