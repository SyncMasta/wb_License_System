# -*- coding: utf-8 -*-
"""Bezahlte Abo-Rechnung verlängert die Lizenz bis zum Periodenende (#102-#104).

Odoo 19 EE schreibt die abgerechnete Periode an die Rechnungszeile
(``subscription_id``, ``deferred_start_date``, ``deferred_end_date``). Die
Lizenz gilt bis zum ``deferred_end_date`` der zuletzt bezahlten Periode.

Deckt:
* Monats-, Quartals- und Jahresplan: Erstausgabe bis Periodenende
* zwei Perioden nacheinander, erneuter Zahlungsabgleich ändert nichts
* 'in_payment' zählt als bezahlt, 'partial' nicht
* Gutschrift verlängert nicht, meldet aber (Telegram + Aktivität, einmal)
* Zahlung fällt zurück (echte Zahlung, Abgleich gelöst) → Meldung, keine Rücknahme
* nie aktivierter Key mit abgelaufenem Fenster: verlängert + neuer Code
* abgelaufener Key wird wieder aktiv
"""
import os
from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from odoo import fields
from odoo.tests import TransactionCase, tagged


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
            'wb_billing_calendar': 'monthly',
        })
        cls.product = cls.tmpl.product_variant_id
        cls.partner = cls.env['res.partner'].create({
            'name': 'Perioden-Kunde GmbH', 'email': 'perioden@example.com'})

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
        for name in ('_send_template', '_send_telegram'):
            patcher = patch.object(Key, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(type(self.env['wb.telegram.notifier']), 'send_message')
        self.telegram = patcher.start()
        self.addCleanup(patcher.stop)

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

    def _invoice(self, order):
        move = order._create_invoices()
        line = move.invoice_line_ids.filtered(lambda l: l.product_id == self.product)
        self.assertEqual(line.subscription_id, order)
        self.assertTrue(line.deferred_end_date, "Odoo setzt das Periodenende.")
        return move, line.deferred_end_date

    def _pay(self, move, state='paid'):
        move.write({'payment_state': state})

    def _key(self, order):
        return self.env['wb.license.key'].search([('sale_order_id', '=', order.id)])

    # ------------------------------------------------------------ Perioden

    def _check_first_period(self, plan):
        order = self._order(plan)
        move, ende = self._invoice(order)
        self._pay(move)
        key = self._key(order)
        self.assertEqual(len(key), 1)
        self.assertEqual(key.valid_to, ende)
        self.assertTrue(move.wb_license_extended)
        return order, key, ende

    def test_monthly_plan(self):
        self._check_first_period('monat')

    def test_quarterly_plan(self):
        _order, _key, ende = self._check_first_period('quartal')
        self.assertGreater(ende, fields.Date.today() + timedelta(days=28))

    def test_yearly_plan(self):
        _order, _key, ende = self._check_first_period('jahr')
        self.assertGreater(ende, fields.Date.today() + timedelta(days=150))

    def test_two_periods_and_repeated_reconcile(self):
        order, key, ende1 = self._check_first_period('monat')
        # Erneuter Zahlungsabgleich derselben Rechnung: keine weitere Verlaengerung
        move1 = order.invoice_ids
        renewals = self.env['wb.license.event'].search_count([
            ('license_id', '=', key.id), ('event_type', '=', 'renewal')])
        move1._invoice_paid_hook()
        self.assertEqual(key.valid_to, ende1)
        # Zweite Periode: Rechnung 1 buchen, Odoo schiebt next_invoice_date
        move1.action_post()
        move2, ende2 = self._invoice(order)
        self.assertGreater(ende2, ende1)
        self._pay(move2, 'in_payment')
        self.assertEqual(key.valid_to, ende2, "'in_payment' gilt als bezahlt (#103).")
        self.assertEqual(self.env['wb.license.event'].search_count([
            ('license_id', '=', key.id), ('event_type', '=', 'renewal')]), renewals + 1)

    def test_partial_payment_does_not_extend(self):
        order = self._order('monat')
        move, _ende = self._invoice(order)
        self._pay(move, 'partial')
        self.assertFalse(self._key(order))
        self.assertFalse(move.wb_license_extended)

    def test_expired_key_becomes_active(self):
        order = self._order('monat')
        key = self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': self.partner.id,
            'sale_order_id': order.id, 'state': 'expired',
            'valid_from': fields.Date.today() - timedelta(days=400),
            'valid_to': fields.Date.today() - timedelta(days=35),
            'activated_at': fields.Datetime.now() - timedelta(days=400),
        })
        move, ende = self._invoice(order)
        self._pay(move)
        self.assertEqual(key.state, 'active')
        self.assertEqual(key.valid_to, ende)

    def test_unactivated_key_with_expired_window_gets_new_code(self):
        order = self._order('monat')
        alter_code = self.gen.generate_activation_code()
        key = self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': self.partner.id,
            'sale_order_id': order.id, 'state': 'issued',
            'valid_from': fields.Date.today() - timedelta(days=400),
            'valid_to': fields.Date.today() - timedelta(days=35),
            'activation_hash': self.gen.hash_activation_code(alter_code),
            'activation_expires_at': fields.Datetime.now() - timedelta(days=300),
        })
        move, ende = self._invoice(order)
        self._pay(move)
        self.assertEqual(key.state, 'issued')
        self.assertEqual(key.valid_to, ende)
        self.assertFalse(self.gen.verify_activation_code(alter_code, key.activation_hash))
        self.assertTrue(self.env['wb.license.event'].search_count([
            ('license_id', '=', key.id), ('event_type', '=', 'activation_code_reissued')]))

    # ------------------------------------------------------- Rueckabwicklung

    def _activities(self, key):
        return self.env['mail.activity'].search([
            ('res_model', '=', 'wb.license.key'), ('res_id', '=', key.id)])

    def test_refund_does_not_extend_but_notifies_once(self):
        order, key, ende = self._check_first_period('monat')
        move = order.invoice_ids
        move.action_post()
        refund = move._reverse_moves()
        self.assertEqual(refund.move_type, 'out_refund')
        # _post statt action_post: action_post kann in dieser DB einen Dialog
        # (Gutschriftgrund, Modul wb_anpassungen) zurueckgeben statt zu buchen
        refund._post(soft=False)
        self.assertEqual(refund.state, 'posted')
        self.assertEqual(key.valid_to, ende, "Gutschrift nimmt nichts zurück (#104).")
        self.assertEqual(len(self._activities(key)), 1)
        self.assertEqual(self.telegram.call_count, 1)
        self.assertTrue(refund.wb_reversal_notified)
        # Erneuter Aufruf: keine Doppelmeldung
        refund._wb_notify_license_reversal('refund')
        self.assertEqual(len(self._activities(key)), 1)
        self.assertEqual(self.telegram.call_count, 1)
        # Die Gutschrift selbst loest keine Lizenzausgabe aus
        refund._invoice_paid_hook()
        self.assertEqual(key.valid_to, ende)

    def test_payment_falls_back_notifies_without_rollback(self):
        order, key, ende = self._check_first_period('monat')
        move = order.invoice_ids
        self._pay(move, 'not_paid')
        self.assertEqual(key.valid_to, ende)
        self.assertEqual(key.state, 'issued')
        self.assertEqual(len(self._activities(key)), 1)
        self.assertEqual(self.telegram.call_count, 1)
        # Zweite Meldung ohne neue Zahlung: keine
        move._wb_notify_license_reversal('payment')
        self.assertEqual(self.telegram.call_count, 1)
        # Neue Zahlung setzt den Marker zurueck
        move.write({'payment_state': 'paid'})
        self.assertFalse(move.wb_reversal_notified)

    def test_real_payment_unreconciled_notifies(self):
        order = self._order('monat')
        move, ende = self._invoice(order)
        move.action_post()
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=move.ids).create({})._create_payments()
        self.assertIn(move.payment_state, ('paid', 'in_payment'))
        key = self._key(order)
        self.assertEqual(key.valid_to, ende, "Echter Zahlungsweg loest den Hook aus: %s" % (
            [move.state, move.payment_state, move.wb_license_extended,
             move._wb_license_orders_with_period(),
             move.invoice_line_ids.mapped(lambda l: (l.product_id.display_name, l.sale_line_ids.ids))],))
        move.line_ids.remove_move_reconcile()
        self.assertNotIn(move.payment_state, ('paid', 'in_payment'))
        self.assertEqual(key.valid_to, ende)
        self.assertEqual(len(self._activities(key)), 1)
        self.assertTrue(move.wb_reversal_notified)

    # ------------------------------------------------------------ Savepoint

    def test_failing_order_is_rolled_back_alone(self):
        order = self._order('monat')
        move, _ende = self._invoice(order)
        with patch.object(type(order), '_wb_issue_license_keys', side_effect=RuntimeError('x')), \
                self.assertLogs('odoo.addons.wb_subscription.models.account_move',
                                level='ERROR') as logs:
            self._pay(move)
        self.assertIn('fehlgeschlagen', logs.output[0])
        self.assertFalse(move.wb_license_extended)
