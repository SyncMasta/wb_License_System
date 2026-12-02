"""Anteilige Erstrechnung über Odoos „Align to Period Start“ (#106).

Früher rechnete wb_subscription die Erstrechnung selbst anteilig
(``_wb_apply_pro_rata_to_invoices``, Kalenderperioden je
``wb_billing_calendar``). Das ist entfallen: Odoo 19 EE rechnet bei
``sale.subscription.plan.billing_first_day`` die erste Periode anteilig bis
zum Periodenende (``sale.order.line._get_invoice_line_parameters``, Faktor
Tage bis zum 1. / Tage der vollen Periode). Die Tests prüfen dasselbe
Verhalten wie vorher aus Kundensicht: erste Rechnung anteilig, Folgerechnung
voll, Nicht-Lizenzzeilen unberührt, Lizenz bis zum Periodenende.

Fester Starttag 02.12.2026 (freeze_time).
"""
import os
from datetime import date
from unittest.mock import patch

from cryptography.fernet import Fernet
from freezegun import freeze_time
from odoo.tests import TransactionCase, tagged


@tagged('wb_subscription', 'wb_pro_rata', '-at_install', 'post_install')
class TestProRataInvoice(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = Fernet.generate_key().decode('utf-8')
        cls.plan_monat = cls.env['sale.subscription.plan'].create({
            'name': 'TPR Monat', 'billing_period_value': 1,
            'billing_period_unit': 'month', 'billing_first_day': True})
        cls.plan_jahr = cls.env['sale.subscription.plan'].create({
            'name': 'TPR Jahr', 'billing_period_value': 1,
            'billing_period_unit': 'year', 'billing_first_day': True})
        cls.product_monthly = cls.env['product.template'].create({
            'name': 'TEST Pro-Rata Monthly',
            'wb_is_license_product': True,
            'wb_technical_code': 'TPRM',
            'list_price': 100.0,
            'type': 'service',
            'recurring_invoice': True,
            'wb_default_subscription_plan_id': cls.plan_monat.id,
        }).product_variant_id
        cls.product_yearly = cls.env['product.template'].create({
            'name': 'TEST Pro-Rata Yearly',
            'wb_is_license_product': True,
            'wb_technical_code': 'TPRY',
            'list_price': 365.0,
            'type': 'service',
            'recurring_invoice': True,
            'wb_default_subscription_plan_id': cls.plan_jahr.id,
        }).product_variant_id
        cls.partner = cls.env['res.partner'].create({
            'name': 'Pro-Rata-Test-Kunde', 'email': 'prorata@example.com'})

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

    def _order(self, product, price, extra_lines=()):
        lines = [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': price})]
        lines += [(0, 0, vals) for vals in extra_lines]
        order = self.env['sale.order'].sudo().create({
            'partner_id': self.partner.id, 'order_line': lines})
        order.action_confirm()
        return order

    @staticmethod
    def _line(move, product):
        return move.invoice_line_ids.filtered(lambda l: l.product_id == product)

    @freeze_time('2026-12-02')
    def test_monthly_first_invoice_prorated_to_month_end(self):
        order = self._order(self.product_monthly, 100.0)
        move = order._create_invoices()
        line = self._line(move, self.product_monthly)
        self.assertEqual(line.deferred_start_date, date(2026, 12, 2))
        self.assertEqual(line.deferred_end_date, date(2026, 12, 31))
        # Odoo: (01.01. - 02.12.) / (02.01. - 02.12.) = 30/31
        self.assertAlmostEqual(line.price_unit, 100.0 * 30 / 31, places=2)

        move.write({'payment_state': 'paid'})
        key = self.env['wb.license.key'].search([('sale_order_id', '=', order.id)])
        self.assertEqual(key.valid_to, date(2026, 12, 31))

        move.action_post()
        self.assertEqual(order.next_invoice_date, date(2027, 1, 1))
        with freeze_time('2027-01-01'):
            move2 = order._create_invoices()
        line2 = self._line(move2, self.product_monthly)
        self.assertEqual(line2.deferred_start_date, date(2027, 1, 1))
        self.assertEqual(line2.deferred_end_date, date(2027, 1, 31))
        self.assertAlmostEqual(line2.price_unit, 100.0, places=2,
                               msg="Folgerechnung zum vollen Preis.")

    @freeze_time('2026-12-02')
    def test_yearly_first_invoice_until_dec_31(self):
        order = self._order(self.product_yearly, 365.0)
        line = self._line(order._create_invoices(), self.product_yearly)
        self.assertEqual(line.deferred_end_date, date(2026, 12, 31))
        self.assertLess(line.price_unit, 365.0 * 31 / 365 + 0.01)

    @freeze_time('2026-12-01')
    def test_start_on_first_is_full_period(self):
        order = self._order(self.product_monthly, 100.0)
        line = self._line(order._create_invoices(), self.product_monthly)
        self.assertEqual(line.deferred_end_date, date(2026, 12, 31))
        self.assertAlmostEqual(line.price_unit, 100.0, places=2)

    @freeze_time('2026-12-02')
    def test_non_recurring_line_unchanged(self):
        plain = self.env['product.template'].create({
            'name': 'Plain Service', 'type': 'service', 'list_price': 50.0,
            'invoice_policy': 'order'}).product_variant_id
        order = self._order(self.product_monthly, 100.0, extra_lines=[
            {'product_id': plain.id, 'product_uom_qty': 1, 'price_unit': 50.0}])
        move = order._create_invoices()
        self.assertAlmostEqual(self._line(move, plain).price_unit, 50.0, places=2)
        self.assertLess(self._line(move, self.product_monthly).price_unit, 100.0)
