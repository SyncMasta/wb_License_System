"""Tests: der tägliche Ping-Cron schreibt nie seinen eigenen Datensatz.

Odoo 19 sperrt einen laufenden Cron (``ir.cron.write`` → ``lock_for_update``).
Setzte der Lauf ``nextcall`` selbst, endete jeder Lauf mit ``UserError`` und
alle Ping-Ergebnisse wurden zurückgerollt. Die Streuung der Startzeit wird
deshalb einmalig gesetzt (Installation, Update), das 24-h-Intervall hält sie.
"""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.wb_license_client.models.wb_license_client import (
    PING_STREUUNG_STUNDEN,
)


@tagged('wb_license_client', 'wb_ping_cron')
class TestPingCron(TransactionCase):

    def setUp(self):
        super().setUp()
        self.client = self.env['wb.license.client']
        self.cron = self.env.ref('wb_license_client.ir_cron_daily_ping')

    def test_cron_schreibt_eigenen_datensatz_nicht(self):
        """Der Lauf darf ir.cron nicht schreiben (im echten Lauf ist er gesperrt)."""
        vorher = self.cron.nextcall
        with patch.object(type(self.cron), 'write',
                          side_effect=AssertionError('ir.cron.write im Lauf')):
            self.client._cron_daily_ping()
        self.assertEqual(self.cron.nextcall, vorher)

    def test_ping_ergebnis_bleibt_auch_bei_gesperrtem_cron(self):
        """Pings laufen durch, auch wenn der Cron-Datensatz gesperrt wäre."""
        self.env['ir.config_parameter'].sudo().set_param(
            'wb_license_client.key_PCRN', 'WB-PCRN-abc12345AB')
        with patch.object(self.env.registry['wb.license.client'], '_do_request',
                          return_value=({'state': 'active', 'valid_to': '2030-12-31'}, 200)), \
                patch.object(type(self.cron), 'write',
                             side_effect=AssertionError('ir.cron.write im Lauf')):
            self.client._cron_daily_ping()
        info = self.client._get_or_create_info('PCRN')
        self.assertTrue(info.last_check_success)

    def test_startzeit_streuen(self):
        jetzt = fields.Datetime.now()
        self.client._ping_startzeit_streuen()
        self.assertGreaterEqual(self.cron.nextcall, jetzt + timedelta(hours=1))
        self.assertLessEqual(
            self.cron.nextcall,
            fields.Datetime.now() + timedelta(hours=1 + PING_STREUUNG_STUNDEN))

    def test_startzeit_streuen_bei_gesperrtem_cron_ohne_fehler(self):
        """Läuft der Cron gerade (Update während des Laufs), bleibt alles wie es ist."""
        from odoo.exceptions import UserError
        vorher = self.cron.nextcall
        with patch.object(type(self.cron), 'write', side_effect=UserError('gesperrt')):
            self.client._ping_startzeit_streuen()
        self.assertEqual(self.cron.nextcall, vorher)
