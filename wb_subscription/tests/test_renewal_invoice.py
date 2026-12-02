# -*- coding: utf-8 -*-
"""Bezahlte Verlaengerungsrechnung aus dem Dezember-Cron verlaengert die Lizenz.

Der Cron ``_cron_generate_renewal_invoices`` legt die Rechnung ohne
``sale_line_ids`` an, verknuepft nur ueber ``invoice_origin``. Frueher fand der
Zahlungs-Hook darueber keinen Auftrag, der Schluessel blieb beim alten
valid_to.

Deckt:
* Zahlung verlaengert aktiven Key bis 31.12. des Rechnungsjahres, auch wenn er
  noch laeuft (kein Mid-Cycle)
* zweites Zahlungsereignis aendert nichts (idempotent)
* gesperrter Key wird nicht verlaengert
* Rechnung an einen fremden Kunden mit gleicher Herkunft verlaengert nichts
"""
import os
from datetime import date
from unittest.mock import patch

from cryptography.fernet import Fernet
from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('wb_subscription', 'wb_renewal_invoice', '-at_install', 'post_install')
class TestRenewalInvoicePayment(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = Fernet.generate_key().decode('utf-8')
        cls.gen = cls.env['wb.key.generator']
        plan = cls.env['sale.subscription.plan'].create({
            'name': 'Monthly RNW', 'billing_period_value': 1, 'billing_period_unit': 'month'})
        cls.tmpl = cls.env['product.template'].create({
            'name': 'RNW Lizenz-Produkt',
            'wb_is_license_product': True,
            'wb_technical_code': 'RNWT',
            'list_price': 100.0,
            'type': 'service',
            'recurring_invoice': True,
            'wb_default_subscription_plan_id': plan.id,
        })
        cls.product = cls.tmpl.product_variant_id
        cls.partner = cls.env['res.partner'].create({
            'name': 'Renewal-Kunde GmbH', 'email': 'renewal@example.com'})
        cls.order = cls.env['sale.order'].sudo().create({
            'partner_id': cls.partner.id,
            'order_line': [(0, 0, {'product_id': cls.product.id, 'product_uom_qty': 1,
                                   'price_unit': 100.0})],
        })
        cls.order.action_confirm()
        today = fields.Date.today()
        # Zieljahr wie im Cron
        cls.target_year = today.year + 1 if today.month == 12 else today.year

    @classmethod
    def tearDownClass(cls):
        if cls._fernet_env_backup is None:
            os.environ.pop('WB_SUBSCRIPTION_FERNET_KEY', None)
        else:
            os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = cls._fernet_env_backup
        super().tearDownClass()

    def _key(self, state='active'):
        jahr = self.target_year - 1
        return self.env['wb.license.key'].sudo().create({
            'product_id': self.product.id,
            'partner_id': self.partner.id,
            'sale_order_id': self.order.id,
            'state': state,
            'valid_from': date(jahr, 1, 1),
            'valid_to': date(jahr, 12, 31),
            'activated_at': fields.Datetime.now(),
            'bound_domain': 'renewal.example.com',
            'bound_db_uuid': 'db-renewal-1',
        })

    def _cron_invoice(self):
        with patch.object(type(self.env['wb.telegram.notifier']), 'send_message'):
            self.env['sale.order']._cron_generate_renewal_invoices(force=True)
        move = self.env['account.move'].search([
            ('invoice_origin', '=', self.order.name),
            ('move_type', '=', 'out_invoice'),
            ('state', '=', 'draft'),
        ])
        self.assertEqual(len(move), 1)
        # Ursache des Fehlers: keine Verknuepfung mit den Auftragszeilen
        self.assertFalse(move.invoice_line_ids.sale_line_ids)
        return move

    def _paid(self, move):
        Key = type(self.env['wb.license.key'])
        with patch.object(Key, '_send_template'), patch.object(Key, '_send_telegram'):
            move._invoice_paid_hook()

    def test_payment_extends_running_key(self):
        key = self._key()
        move = self._cron_invoice()
        self._paid(move)
        key.invalidate_recordset()
        self.assertEqual(key.valid_to, date(self.target_year, 12, 31))
        self.assertEqual(key.state, 'active')
        self.assertTrue(key.last_renewal_date)

        renewals = self.env['wb.license.event'].search_count([
            ('license_id', '=', key.id), ('event_type', '=', 'renewal')])
        self._paid(move)
        key.invalidate_recordset()
        self.assertEqual(key.valid_to, date(self.target_year, 12, 31))
        self.assertEqual(self.env['wb.license.event'].search_count([
            ('license_id', '=', key.id), ('event_type', '=', 'renewal')]), renewals,
            "Zweites Zahlungsereignis darf nicht erneut verlaengern.")

    def test_revoked_key_is_not_extended(self):
        key = self._key()
        key.write({'state': 'revoked'})
        move = self._cron_invoice()
        self._paid(move)
        key.invalidate_recordset()
        self.assertEqual(key.valid_to, date(self.target_year - 1, 12, 31))
        self.assertEqual(key.state, 'revoked')

    def test_foreign_partner_with_same_origin_extends_nothing(self):
        key = self._key()
        fremd = self.env['res.partner'].create({'name': 'Fremd GmbH'})
        move = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': fremd.id,
            'invoice_origin': self.order.name,
            'invoice_date': date(self.target_year, 1, 1),
            'invoice_line_ids': [(0, 0, {'product_id': self.product.id,
                                         'quantity': 1, 'price_unit': 100.0})],
        })
        self.assertFalse(move._wb_renewal_orders())
        self._paid(move)
        key.invalidate_recordset()
        self.assertEqual(key.valid_to, date(self.target_year - 1, 12, 31))
