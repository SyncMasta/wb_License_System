"""Tests: die Datenbank-Regeln existieren wirklich (Odoo 19).

Odoo 19 ignoriert ``_sql_constraints`` und schreibt nur eine Warnung ins Log.
Bis 19.0.2.14.1 fehlten deshalb u. a. die Eindeutigkeit der Lizenzschlüssel und
der Rate-Limit-Buckets in der Datenbank.
"""
from odoo.tests import TransactionCase, tagged


@tagged('wb_subscription', 'wb_constraints')
class TestConstraintsOdoo19(TransactionCase):

    ERWARTET = {
        'wb_license_key': {'wb_license_key_name_unique', 'wb_license_key_instance_limit_positive',
                           'wb_license_key_max_users_not_negative'},
        'wb_license_install': {'wb_license_install_install_unique'},
        'wb_license_tag': {'wb_license_tag_name_unique'},
        'wb_product_release': {'wb_product_release_version_unique_per_product'},
        'wb_rate_limit_entry': {'wb_rate_limit_entry_bucket_unique'},
        'product_template': {'product_template_wb_technical_code_unique'},
    }

    def test_regeln_in_der_datenbank(self):
        for tabelle, namen in self.ERWARTET.items():
            self.env.cr.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass",
                (tabelle,))
            vorhanden = {zeile[0] for zeile in self.env.cr.fetchall()}
            with self.subTest(tabelle=tabelle):
                self.assertTrue(namen <= vorhanden, f"fehlt: {sorted(namen - vorhanden)}")

    def test_rate_limit_bucket_eindeutig(self):
        from psycopg2 import IntegrityError
        from odoo.tools import mute_logger
        Bucket = self.env['wb.rate.limit.entry'].sudo()
        werte = {'bucket_key': 'test:constraint', 'endpoint': 'test', 'window_seconds': 60}
        Bucket.create(werte)
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            Bucket.create(werte)

    def test_rate_limit_nicht_per_rpc_aufrufbar(self):
        """Öffentliche Methoden sind per RPC für jeden angemeldeten Benutzer aufrufbar."""
        Bucket = self.env['wb.rate.limit.entry']
        self.assertFalse(hasattr(Bucket, 'check_and_increment'))
        self.assertFalse(hasattr(Bucket, 'get_limit_from_config'))

    def test_rate_limit_zaehlt_im_vorhandenen_bucket(self):
        Bucket = self.env['wb.rate.limit.entry'].sudo()
        self.assertTrue(Bucket._check_and_increment('test:zaehlen', 'test', 2, 60))
        self.assertTrue(Bucket._check_and_increment('test:zaehlen', 'test', 2, 60))
        self.assertFalse(Bucket._check_and_increment('test:zaehlen', 'test', 2, 60))
        self.assertEqual(Bucket.search_count([('bucket_key', '=', 'test:zaehlen')]), 1)
