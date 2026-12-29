"""Tests für wb.license.info — Cache-Logik, is_valid-Policy."""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.wb_license_client.models.wb_license_client import _PING_SPERRE


@tagged('wb_license_client', 'wb_license_info')
class TestLicenseInfo(TransactionCase):

    def _create_info(self, **overrides):
        vals = {
            'product_code': 'TEST',
            'company_id': self.env.company.id,
            'state': 'unlicensed',
        }
        vals.update(overrides)
        return self.env['wb.license.info'].create(vals)

    def test_active_is_valid(self):
        info = self._create_info(state='active')
        self.assertTrue(info.is_valid)

    def test_grace_is_valid(self):
        info = self._create_info(state='grace')
        self.assertTrue(info.is_valid)

    def test_expired_is_not_valid(self):
        info = self._create_info(state='expired')
        self.assertFalse(info.is_valid)

    def test_unlicensed_is_not_valid(self):
        info = self._create_info(state='unlicensed')
        self.assertFalse(info.is_valid)

    def test_unknown_without_prior_check_is_not_valid(self):
        info = self._create_info(state='unknown', last_server_check=False)
        self.assertFalse(info.is_valid)

    def test_unknown_recent_check_is_valid_default_30d(self):
        info = self._create_info(
            state='unknown',
            last_server_check=fields.Datetime.now() - timedelta(days=10),
        )
        self.assertTrue(info.is_valid, "10d alt sollte innerhalb der 30d-Default-Toleranz liegen.")

    def test_unknown_old_check_invalid_default_30d(self):
        info = self._create_info(
            state='unknown',
            last_server_check=fields.Datetime.now() - timedelta(days=35),
        )
        self.assertFalse(info.is_valid)

    def test_unknown_strict_policy_7d(self):
        """Mit min_cache_age_days=7 wird ein 10d alter Cache als unvalid gewertet."""
        info = self._create_info(
            state='unknown',
            last_server_check=fields.Datetime.now() - timedelta(days=10),
            effective_min_cache_age_days=7,
        )
        self.assertFalse(info.is_valid)

    def test_key_masked(self):
        info = self._create_info(key='WB-TELE-a3f28c919K')
        self.assertEqual(info.key_masked, 'WB-TELE-...9K')

    def test_key_masked_short(self):
        info = self._create_info(key='x')
        self.assertEqual(info.key_masked, 'x')

    def test_apply_server_response_sets_state_and_timestamp(self):
        info = self._create_info()
        before = fields.Datetime.now()
        info.apply_server_response({
            'state': 'active',
            'valid_from': '2026-01-01',
            'valid_to': '2026-12-31',
        })
        self.assertEqual(info.state, 'active')
        self.assertTrue(info.last_check_success)
        self.assertGreaterEqual(info.last_server_check, before)

    def test_apply_server_response_bad_state_falls_back_to_unknown(self):
        info = self._create_info(state='active')
        info.apply_server_response({'state': 'garbage'})
        self.assertEqual(info.state, 'unknown')

    def test_record_check_failure_transitions_active_to_unknown(self):
        info = self._create_info(state='active', last_server_check=fields.Datetime.now())
        info.record_check_failure(500, {'error': 'SERVER_DOWN'})
        self.assertEqual(info.state, 'unknown')
        self.assertFalse(info.last_check_success)
        self.assertIn('SERVER_DOWN', info.last_error_message or '')

    def test_record_check_failure_keeps_expired_state(self):
        info = self._create_info(state='expired', last_server_check=fields.Datetime.now())
        info.record_check_failure(0, None)
        self.assertEqual(info.state, 'expired',
                         "Expired darf NICHT zu unknown degradieren — sonst würde der Kunde "
                         "nach Expired + Server-Ausfall plötzlich wieder arbeiten können.")

    def test_user_message_for_grace_contains_grace_until(self):
        info = self._create_info(state='grace',
                                 grace_until=fields.Date.today() + timedelta(days=5))
        self.assertIn(info.grace_until.isoformat(), info.user_message)

    def test_unique_constraint_on_product_company(self):
        from psycopg2 import IntegrityError
        from odoo.tools import mute_logger
        self._create_info(product_code='TEST')
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError):
            self._create_info(product_code='TEST')

    def test_instance_eval_is_valid_with_message(self):
        info = self._create_info()
        info.apply_server_response({
            'state': 'active',
            'valid_to': '2026-12-31',
            'instance': {'status': 'eval', 'until': '2026-12-18'},
        })
        self.assertTrue(info.is_valid)
        self.assertEqual(info.instance_status, 'eval')
        self.assertEqual(info.instance_until.isoformat(), '2026-12-18')
        self.assertIn('2026-12-18', info.user_message)

    def test_instance_mismatch_blocks(self):
        info = self._create_info()
        info.apply_server_response({
            'state': 'expired',
            'instance': {'status': 'mismatch', 'until': None},
        })
        self.assertFalse(info.is_valid)
        self.assertEqual(info.instance_status, 'mismatch')
        self.assertIn('migration', info.user_message.lower())

    def test_instance_status_cleared_without_instance_block(self):
        info = self._create_info(instance_status='eval',
                                 instance_until=fields.Date.today())
        info.apply_server_response({'state': 'active'})
        self.assertFalse(info.instance_status)
        self.assertFalse(info.instance_until)
        self.assertFalse(info.user_message)

    def test_unknown_instance_status_is_ignored(self):
        info = self._create_info()
        info.apply_server_response({'state': 'active', 'instance': {'status': 'garbage'}})
        self.assertFalse(info.instance_status)

    def test_ping_sends_neutralized_flag(self):
        Client = self.env['wb.license.client']
        ICP = self.env['ir.config_parameter'].sudo()
        info = self._create_info(state='active')
        sent = []
        # _do_ping schreibt in die Speicher-Sperre je Worker (Modulzustand): danach leeren,
        # sonst sehen spätere Tests im selben Prozess eine Sperre aus diesem Test
        self.addCleanup(_PING_SPERRE.clear)

        def fake_request(endpoint, payload, **kwargs):
            sent.append(payload)
            return {'state': 'active'}, 200

        with patch.object(type(Client), '_do_request', side_effect=fake_request):
            ICP.set_param('database.is_neutralized', False)
            Client._do_ping(info, 'TEST', 'WB-TEST-abcdef12AB')
            ICP.set_param('database.is_neutralized', 'true')
            Client._do_ping(info, 'TEST', 'WB-TEST-abcdef12AB')
        self.assertIs(sent[0]['is_neutralized'], False)
        self.assertIs(sent[1]['is_neutralized'], True)


@tagged('wb_license_client', 'wb_license_info')
class TestUpdateAvailableSeries(TransactionCase):
    """Update-Hinweis nur innerhalb der eigenen Odoo-Serie (DECISIONS.md #109)."""

    def _info(self, latest):
        # Der Client selbst ist sicher installiert: seine Version ist die
        # "installierte" Vergleichsversion.
        return self.env['wb.license.info'].create({
            'product_code': 'TEST',
            'company_id': self.env.company.id,
            'state': 'active',
            'module_technical_name': 'wb_license_client',
            'latest_module_version': latest,
        })

    def _installed(self):
        return self.env['ir.module.module'].search(
            [('name', '=', 'wb_license_client')]).latest_version

    def _series(self):
        return '.'.join(self._installed().split('.')[:2])

    def test_newer_version_same_series_is_update(self):
        info = self._info(self._series() + '.99.0.0')
        self.assertTrue(info.update_available)

    def test_other_series_is_no_update(self):
        major = int(self._series().split('.')[0])
        info = self._info('%d.0.1.0.0' % (major + 1))
        self.assertFalse(info.update_available)
        info.latest_module_version = '%d.0.99.0.0' % (major - 1)
        self.assertFalse(info.update_available)

    def test_same_version_is_no_update(self):
        self.assertFalse(self._info(self._installed()).update_available)
