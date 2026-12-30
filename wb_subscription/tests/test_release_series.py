# -*- coding: utf-8 -*-
"""Releases je Odoo-Serie (DECISIONS.md #109).

Deckt:
* odoo_series aus der Version (19.0 / 20.0 / ohne Serie)
* 'is_current' je Produkt und Serie: 19er und 20er gleichzeitig aktuell,
  action_set_current verdraengt nur dieselbe Serie, Constraint je Serie
* /api/license/check meldet nur die aktuelle Release der Serie des Kunden
  (aus module_version, ersatzweise client_version; ohne Serie nur Releases
  ohne Serie)
"""

import importlib.util
import json
import os
from datetime import timedelta

from cryptography.fernet import Fernet
from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.wb_subscription.models.wb_product_release import odoo_series

DOMAIN = 'https://kunde-serie.example.com'
UUID = 'db-uuid-serie-1'


class _ReleaseSetup:

    @classmethod
    def _setup_release_data(cls):
        cls._fernet_env_backup = os.environ.get('WB_SUBSCRIPTION_FERNET_KEY')
        os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = Fernet.generate_key().decode('utf-8')
        cls.Release = cls.env['wb.product.release']
        cls.tmpl = cls.env['product.template'].create({
            'name': 'TEST Serien-Produkt',
            'wb_is_license_product': True,
            'wb_technical_code': 'SERI',
            'wb_module_technical_name': 'wb_test_serie',
            'wb_instance_limit': 1,
        })

    @classmethod
    def _restore_env(cls):
        if cls._fernet_env_backup is None:
            os.environ.pop('WB_SUBSCRIPTION_FERNET_KEY', None)
        else:
            os.environ['WB_SUBSCRIPTION_FERNET_KEY'] = cls._fernet_env_backup

    def _release(self, version, current=True):
        release = self.Release.create({
            'product_tmpl_id': self.tmpl.id,
            'version': version,
            'state': 'published',
        })
        release.attachment_id = self.env['ir.attachment'].create({
            'name': f'wb_test_serie-{version}.tar.gz',
            'res_model': 'wb.product.release',
            'res_id': release.id,
            'raw': b'fake',  # Odoo 20: ir.attachment.datas entfaellt
        })
        if current:
            release.action_set_current()
        return release


@tagged('wb_subscription', 'wb_release_series')
class TestReleaseSeries(_ReleaseSetup, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_release_data()

    @classmethod
    def tearDownClass(cls):
        cls._restore_env()
        super().tearDownClass()

    def test_series_from_version(self):
        self.assertEqual(odoo_series('19.0.1.2.0'), '19.0')
        self.assertEqual(odoo_series(' 20.0.2.18.6 '), '20.0')
        self.assertFalse(odoo_series('1.4.0'))
        self.assertFalse(odoo_series('19.0.1'))
        self.assertFalse(odoo_series(''))
        self.assertFalse(odoo_series(None))
        self.assertFalse(odoo_series(['19.0.1.2.0']))
        self.assertEqual(self._release('19.0.1.0.0', current=False).odoo_series, '19.0')

    def test_current_per_series_coexists(self):
        r19 = self._release('19.0.1.0.0')
        r20 = self._release('20.0.1.0.0')
        self.assertTrue(r19.is_current)
        self.assertTrue(r20.is_current)
        self.assertEqual(self.tmpl._wb_current_release('19.0'), r19)
        self.assertEqual(self.tmpl._wb_current_release('20.0'), r20)
        self.assertFalse(self.tmpl._wb_current_release(False))
        # Anzeige am Produkt: neueste Serie
        self.assertEqual(self.tmpl.wb_current_release_id, r20)
        self.assertEqual(self.tmpl.wb_latest_module_version, '20.0.1.0.0')

    def test_set_current_replaces_only_same_series(self):
        r19_old = self._release('19.0.1.0.0')
        r20 = self._release('20.0.1.0.0')
        r19_new = self._release('19.0.1.1.0')
        self.assertFalse(r19_old.is_current)
        self.assertTrue(r19_new.is_current)
        self.assertTrue(r20.is_current)

    def test_constraint_blocks_two_current_in_same_series(self):
        self._release('19.0.1.0.0')
        other = self._release('19.0.1.1.0', current=False)
        with self.assertRaises(ValidationError):
            other.write({'is_current': True})

    def test_archive_clears_only_own_series(self):
        r19 = self._release('19.0.1.0.0')
        r20 = self._release('20.0.1.0.0')
        r19.action_archive_release()
        self.assertFalse(self.tmpl._wb_current_release('19.0'))
        self.assertEqual(self.tmpl._wb_current_release('20.0'), r20)

    def test_version_change_within_series_keeps_current(self):
        r19 = self._release('19.0.1.1.0')
        r19.write({'version': '19.0.1.2.0'})
        self.assertEqual(self.tmpl._wb_current_release('19.0'), r19)
        self.assertEqual(self.tmpl.wb_latest_module_version, '19.0.1.2.0')

    def test_product_shows_older_series_if_newest_has_none(self):
        r19 = self._release('19.0.1.0.0')
        self._release('20.0.1.0.0', current=False)
        self.assertEqual(self.tmpl.wb_current_release_id, r19)

    def test_migration_fills_missing_series(self):
        release = self._release('19.0.1.0.0', current=False)
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE wb_product_release SET odoo_series = NULL WHERE id = %s", [release.id])
        release.invalidate_recordset(['odoo_series'])
        self.assertFalse(release.odoo_series)
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            'migrations', '19.0.2.19.0', 'post-migration.py')
        spec = importlib.util.spec_from_file_location('wb_sub_mig_19_0_2_19_0', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, '19.0.2.18.6')
        release.invalidate_recordset(['odoo_series'])
        self.assertEqual(release.odoo_series, '19.0')

    def test_constraint_on_version_change_into_other_series(self):
        self._release('20.0.1.0.0')
        r19 = self._release('19.0.1.0.0')
        with self.assertRaises(ValidationError):
            r19.write({'version': '20.0.0.9.0'})


@tagged('wb_subscription', 'wb_release_series', 'post_install', '-at_install')
class TestCheckReportsOwnSeries(_ReleaseSetup, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_release_data()
        cls.license = cls.env['wb.license.key'].create({
            'product_id': cls.tmpl.product_variant_id.id,
            'partner_id': cls.env['res.partner'].create({'name': 'Serien-Kunde'}).id,
            'state': 'active',
            'valid_from': fields.Date.today(),
            'valid_to': fields.Date.today() + timedelta(days=30),
            'activated_at': fields.Datetime.now(),
        })

    @classmethod
    def tearDownClass(cls):
        cls._restore_env()
        super().tearDownClass()

    def _check(self, **params):
        resp = self.url_open(
            '/api/license/check',
            data=json.dumps({'jsonrpc': '2.0', 'method': 'call', 'params': dict(
                key=self.license.name, domain=DOMAIN, db_uuid=UUID, **params)}),
            headers={'Content-Type': 'application/json'},
        )
        return resp.json()['result']

    def test_each_series_gets_its_own_release(self):
        self._release('19.0.1.1.0')
        self._release('20.0.1.0.0')
        res = self._check(module_version='19.0.1.0.0')
        self.assertEqual(res['latest_module_version'], '19.0.1.1.0')
        self.assertTrue(res['download_url'])
        res = self._check(module_version='20.0.0.9.0')
        self.assertEqual(res['latest_module_version'], '20.0.1.0.0')

    def test_no_release_of_other_series(self):
        # Nur eine 20er-Release: ein 19er-Kunde bekommt kein Update gemeldet.
        self._release('20.0.1.0.0')
        res = self._check(module_version='19.0.1.0.0')
        self.assertIsNone(res['latest_module_version'])
        self.assertIsNone(res['download_url'])

    def test_up_to_date_has_no_download_url(self):
        self._release('19.0.1.1.0')
        res = self._check(module_version='19.0.1.1.0')
        self.assertEqual(res['latest_module_version'], '19.0.1.1.0')
        self.assertIsNone(res['download_url'])

    def test_old_client_without_module_version_uses_client_version(self):
        self._release('19.0.1.1.0')
        self._release('20.0.1.0.0')
        res = self._check(client_version='20.0.2.9.1')
        self.assertEqual(res['latest_module_version'], '20.0.1.0.0')

    def test_without_series_only_releases_without_series(self):
        self._release('19.0.1.1.0')
        res = self._check()
        self.assertIsNone(res['latest_module_version'])
        # PHP-Client: Versionen ohne Odoo-Praefix
        self._release('1.5.0')
        res = self._check(module_version='1.4.0')
        self.assertEqual(res['latest_module_version'], '1.5.0')

    def test_invalid_version_types_do_not_break_check(self):
        self._release('19.0.1.1.0')
        res = self._check(client_version=['19.0.1.0.0'])
        self.assertIsNone(res['latest_module_version'])
        # Ungueltige module_version zaehlt wie "keine": es gilt client_version
        res = self._check(module_version=['20.0.1.0.0'], client_version='19.0.2.9.2')
        self.assertEqual(res['latest_module_version'], '19.0.1.1.0')
        res = self._check(module_version=20, client_version='19.0.2.9.2')
        self.assertEqual(res['latest_module_version'], '19.0.1.1.0')

    def test_archived_release_is_not_reported(self):
        r19 = self._release('19.0.1.1.0')
        r19.action_archive_release()
        res = self._check(module_version='19.0.1.0.0')
        self.assertIsNone(res['latest_module_version'])
