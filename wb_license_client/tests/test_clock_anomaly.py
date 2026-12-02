# -*- coding: utf-8 -*-
"""L-H1 (Sprint 5): Clock-Anomaly-Detection in wb.license.info.

Stand vorher in wb_subscription/tests/test_sprint5_polish.py. Dort lief der
Test nie gruen: wb.license.info gehoert zu diesem Modul, und wb_subscription
haengt nicht davon ab.
"""
from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


# -------------------------------------------------- L-H1 Clock-Anomaly

@tagged('wb_license_client', 'security_regression')
class TestClockAnomalyDetection(TransactionCase):
    """L-H1: zukunfts-datierter last_server_check → is_valid=False
    + Anomalie-Marker beim naechsten Server-Response."""

    def _make_info(self):
        return self.env['wb.license.info'].sudo().create({
            'product_code': 'TEST',
            'state': 'active',
            'company_id': self.env.company.id,
        })

    def test_future_dated_check_blocks_is_valid(self):
        info = self._make_info()
        future = fields.Datetime.now() + timedelta(hours=10)
        info.write({'last_server_check': future})
        info.invalidate_recordset(['is_valid'])
        self.assertFalse(info.is_valid,
                         'Zukunfts-datierter last_server_check muss '
                         'is_valid auf False zwingen — schuetzt vor '
                         'Uhr-Manipulation als Cache-Hold.')

    def test_within_tolerance_still_valid(self):
        info = self._make_info()
        # 30 Minuten Drift sind im Tolerance-Window — Cache bleibt valid
        slightly_future = fields.Datetime.now() + timedelta(minutes=30)
        info.write({'last_server_check': slightly_future})
        info.invalidate_recordset(['is_valid'])
        self.assertTrue(info.is_valid,
                        'NTP-Drift unter 60min darf Cache nicht killen')

    def test_anomaly_marker_set_on_next_server_response(self):
        info = self._make_info()
        # Backdate last_server_check in die Zukunft (Snapshot-Rollback-
        # Szenario: DB-Backup von morgen eingespielt)
        info.write({
            'last_server_check': fields.Datetime.now() + timedelta(hours=10),
        })
        # Naechster Ping kommt → apply_server_response prueft und
        # markiert die Anomalie
        self.assertFalse(info.last_clock_anomaly_at,
                         'Vorm Aufruf: noch keine Anomalie persistiert')
        info.apply_server_response({
            'state': 'active',
            'valid_to': '2027-12-31',
        })
        self.assertTrue(info.last_clock_anomaly_at,
                        'apply_server_response muss Anomalie-Marker '
                        'setzen wenn vorheriger last_server_check in der '
                        'Zukunft lag')
