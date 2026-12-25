"""Zustandswechsel active/grace nach Mahnwesen des Kunden (_cron_update_states).

Jede überfällige Rechnung führt in die Gnadenfrist. Odoo 20 kennt
``followup_status`` nicht mehr; maßgeblich ist ``total_overdue_followup``.
"""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLicenseGrace(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tmpl = cls.env['product.template'].create({
            'name': 'GRAC Lizenz-Produkt', 'wb_is_license_product': True,
            'wb_technical_code': 'GRAC', 'type': 'service'})
        cls.product = tmpl.product_variant_id
        cls.partner = cls.env['res.partner'].create({'name': 'Mahnkunde GmbH'})

    def setUp(self):
        super().setUp()
        Key = type(self.env['wb.license.key'])
        self.startPatcher(patch.object(Key, '_send_template'))
        self.startPatcher(patch.object(Key, '_send_telegram'))
        self.overdue = 0.0
        # Wie im Mahnwesen hängt der offene Betrag am Handelspartner.
        self.startPatcher(patch.object(
            type(self.env['res.partner']), 'total_overdue_followup',
            property(lambda partner: self.overdue if partner == partner.commercial_partner_id else 0.0)))
        self.startPatcher(patch.object(
            type(self.env['res.partner']), 'followup_line_id',
            property(lambda partner: SimpleNamespace(delay=30) if partner == partner.commercial_partner_id
                     else False)))

    def _key(self, state, partner=None):
        return self.env['wb.license.key'].create({
            'product_id': self.product.id, 'partner_id': (partner or self.partner).id,
            'state': state, 'activated_at': fields.Datetime.now(),
            'valid_from': date(2026, 1, 1), 'valid_to': date(2099, 12, 31),
        })

    def _cron(self, overdue):
        self.overdue = overdue
        self.env['wb.license.key']._cron_update_states()

    def test_overdue_starts_grace(self):
        key = self._key('active')
        self._cron(120.0)
        self.assertEqual(key.state, 'grace')

    def test_grace_stays_while_overdue(self):
        key = self._key('grace')
        self._cron(120.0)
        self.assertEqual(key.state, 'grace')

    def test_grace_ends_when_nothing_is_overdue(self):
        key = self._key('grace')
        self._cron(0.0)
        self.assertEqual(key.state, 'active')

    def test_active_stays_without_overdue(self):
        key = self._key('active')
        self._cron(0.0)
        self.assertEqual(key.state, 'active')

    def test_overdue_of_company_counts_for_contact(self):
        contact = self.env['res.partner'].create({
            'name': 'Erika Muster', 'parent_id': self.partner.id})
        key = self._key('active', partner=contact)
        self._cron(120.0)
        self.assertEqual(key.state, 'grace')
        self.assertEqual(key.grace_until, fields.Date.today() + timedelta(days=30))

    def test_contact_stays_active_without_overdue_of_company(self):
        contact = self.env['res.partner'].create({
            'name': 'Erika Muster', 'parent_id': self.partner.id})
        key = self._key('active', partner=contact)
        self._cron(0.0)
        self.assertEqual(key.state, 'active')
