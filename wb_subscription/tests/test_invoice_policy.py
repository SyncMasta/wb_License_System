# -*- coding: utf-8 -*-
"""Lizenzprodukte werden nach Bestellung abgerechnet (19.0.2.15.0).

Deckt:
* neues Lizenzprodukt: invoice_policy='order', auch wenn die Datenbank einen
  anderen Standard vorgibt (ir.default, auf s02 'delivery')
* ausdruecklich gesetzter Wert bleibt
* Nicht-Lizenzprodukte behalten den Datenbank-Standard
* Onchange im Formular
* Migration 19.0.2.15.0: Lizenzprodukte auf 'order', UMAN wiederkehrend,
  andere Produkte unberuehrt, zweiter Lauf aendert nichts
"""
import importlib.util
from pathlib import Path
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import Form, TransactionCase, tagged

MIGRATION = (Path(__file__).resolve().parent.parent
             / 'migrations' / '19.0.2.15.0' / 'post-migration.py')


def _migration():
    spec = importlib.util.spec_from_file_location('wb_sub_mig_19_0_2_15_0', MIGRATION)
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul


@tagged('wb_subscription', 'wb_invoice_policy', '-at_install', 'post_install')
class TestLicenseInvoicePolicy(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Datenbank-Standard wie auf s02 erzwingen (unabhaengig von der Kopie)
        cls.env['ir.default'].set('product.template', 'invoice_policy', 'delivery')

    def _tmpl(self, code=None, **vals):
        base = {'name': 'IP-Test %s' % (code or 'plain'), 'type': 'service'}
        if code:
            base.update({'wb_is_license_product': True, 'wb_technical_code': code})
        base.update(vals)
        return self.env['product.template'].create(base)

    def test_new_license_product_defaults_to_order(self):
        self.assertEqual(self._tmpl().invoice_policy, 'delivery',
                         "Voraussetzung: Datenbank-Standard ist 'delivery'.")
        self.assertEqual(self._tmpl('IPA1').invoice_policy, 'order')

    def test_explicit_value_is_kept(self):
        self.assertEqual(self._tmpl('IPA2', invoice_policy='delivery').invoice_policy,
                         'delivery')

    def test_write_license_flag_sets_order(self):
        tmpl = self._tmpl()
        self.assertEqual(tmpl.invoice_policy, 'delivery')
        tmpl.write({'wb_is_license_product': True, 'wb_technical_code': 'IPA7'})
        self.assertEqual(tmpl.invoice_policy, 'order')

    def test_newsletter_and_service_list_must_differ(self):
        """W5: Service-Liste meldet bei Ablauf ab, Newsletter nicht."""
        tmpl = self._tmpl('IPA8')
        self.assertTrue(tmpl.wb_mailing_list_id)
        with self.assertRaises(ValidationError):
            tmpl.wb_newsletter_list_id = tmpl.wb_mailing_list_id
        tmpl.wb_newsletter_list_id = self.env['mailing.list'].create({'name': 'IPA8 NL'})

    def test_form_onchange_sets_order(self):
        form = Form(self.env['product.template'])
        form.name = 'IP-Test Formular'
        form.type = 'service'
        self.assertEqual(form.invoice_policy, 'delivery')
        form.wb_is_license_product = True
        form.wb_technical_code = 'IPA3'
        self.assertEqual(form.invoice_policy, 'order')

    def test_migration_fixes_license_products_only(self):
        lizenz = self._tmpl('IPA4', invoice_policy='delivery')
        archiviert = self._tmpl('IPA5', invoice_policy='delivery', active=False)
        dev = self._tmpl(None, wb_is_license_product=True, wb_dev_of_tmpl_id=lizenz.id,
                         invoice_policy='delivery')
        plain = self._tmpl(invoice_policy='delivery')
        uman = self.env['product.template'].with_context(active_test=False).search(
            [('wb_technical_code', '=', 'UMAN')], limit=1)
        if not uman:
            uman = self._tmpl('UMAN', invoice_policy='delivery')
        uman.write({'recurring_invoice': False, 'invoice_policy': 'delivery'})

        _migration().migrate(self.env.cr, '19.0.2.14.3')
        self.env.invalidate_all()

        for tmpl in (lizenz, archiviert, dev, uman):
            self.assertEqual(tmpl.invoice_policy, 'order', tmpl.name)
        self.assertTrue(uman.recurring_invoice)
        self.assertFalse(lizenz.recurring_invoice, "Nur UMAN wird wiederkehrend.")
        self.assertEqual(plain.invoice_policy, 'delivery')

        # Zweiter Lauf: nichts mehr zu tun
        modul = _migration()
        with patch.object(modul._logger, 'info') as info:
            modul.migrate(self.env.cr, '19.0.2.14.3')
        anzahlen = [c.args[1] for c in info.call_args_list]
        self.assertEqual(anzahlen, [0, 0], info.call_args_list)

    def test_migration_skips_fresh_install(self):
        lizenz = self._tmpl('IPA6', invoice_policy='delivery')
        _migration().migrate(self.env.cr, None)
        self.env.invalidate_all()
        self.assertEqual(lizenz.invoice_policy, 'delivery')
