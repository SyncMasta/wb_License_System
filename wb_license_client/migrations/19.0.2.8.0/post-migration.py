"""Ping-Startzeit einmalig streuen.

Bis 19.0.2.7.0 setzte der laufende Cron ``nextcall`` selbst; in Odoo 19 scheitert
das (gesperrter Cron) und der Lauf wurde zurückgerollt. Ab 19.0.2.8.0 wird die
Startzeit nur noch hier und bei der Installation gestreut.
"""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['wb.license.client']._ping_startzeit_streuen()
