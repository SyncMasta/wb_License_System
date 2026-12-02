"""19.0.2.17.0: Lizenz-Plaene am Periodenanfang ausrichten (#106), Reste des
Dezember-Crons entfernen.

1. Die eigene Anteilsrechnung entfaellt; Odoo rechnet die erste Rechnung ueber
   die Planoption ``billing_first_day`` („Align to Period Start“) anteilig bis
   zum Periodenende. Fuer jeden Plan, der als Standardplan an einem
   Lizenzprodukt haengt:
   - Option schon gesetzt: nichts zu tun.
   - Plan wird nur von Lizenzprodukten bzw. Lizenzauftraegen genutzt: Option
     setzen.
   - Plan wird auch von anderen Auftraegen genutzt: nicht anfassen (deren
     Abrechnung aenderte sich sonst), sondern eine Kopie „<Name> (Lizenz)“ mit
     Option anlegen und die Lizenzprodukte darauf umstellen.
   Wochenplaene lassen sich nicht ausrichten: nur Warnung im Log.
2. ``ir.actions.server`` des in 19.0.2.16.0 geloeschten Dezember-Crons
   entfernen (ir.cron loescht seine Serveraktion nicht mit).

Idempotent. Rueckweg: betroffene Plaene/Produkte stehen mit ID im Log.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _plaene_ausrichten(env):
    Template = env['product.template'].with_context(active_test=False)
    lizenzprodukte = Template.search([
        ('wb_is_license_product', '=', True),
        ('wb_default_subscription_plan_id', '!=', False),
    ])
    for plan in lizenzprodukte.wb_default_subscription_plan_id:
        if plan.billing_first_day:
            continue
        if plan.billing_period_unit == 'week':
            _logger.warning(
                "[wb_subscription] Migration 19.0.2.17.0: Wochenplan %s (ID %s) an "
                "Lizenzprodukten kann nicht ausgerichtet werden, bitte von Hand "
                "einen Monats- oder Jahresplan waehlen.", plan.display_name, plan.id)
            continue
        fremd = env['sale.order'].with_context(active_test=False).search_count([
            ('plan_id', '=', plan.id), ('wb_is_license_sub', '=', False)])
        produkte = lizenzprodukte.filtered(lambda t: t.wb_default_subscription_plan_id == plan)
        if fremd:
            kopie = plan.copy({'name': '%s (Lizenz)' % plan.name, 'billing_first_day': True})
            produkte.write({'wb_default_subscription_plan_id': kopie.id})
            _logger.info(
                "[wb_subscription] Migration 19.0.2.17.0: Plan %s (ID %s) wird von %d "
                "anderen Auftraegen genutzt; Kopie %s (ID %s) mit „Align to Period "
                "Start“ fuer Lizenzprodukte %s angelegt.", plan.display_name, plan.id,
                fremd, kopie.display_name, kopie.id, produkte.ids)
        else:
            plan.billing_first_day = True
            _logger.info(
                "[wb_subscription] Migration 19.0.2.17.0: Plan %s (ID %s) auf „Align to "
                "Period Start“ gestellt (Lizenzprodukte %s).", plan.display_name,
                plan.id, produkte.ids)


def _cron_reste_entfernen(env):
    aktionen = env['ir.actions.server'].with_context(active_test=False).search([
        ('code', 'ilike', '_cron_generate_renewal_invoices'),
    ])
    crons = env['ir.cron'].with_context(active_test=False).search([
        ('ir_actions_server_id', 'in', aktionen.ids)])
    anzahl_crons = len(crons)
    crons.unlink()
    rest = aktionen.exists()
    anzahl_aktionen = len(rest)
    rest.unlink()
    _logger.info(
        "[wb_subscription] Migration 19.0.2.17.0: %d Cron(s) und %d Serveraktion(en) "
        "des Dezember-Renewals entfernt.", anzahl_crons, anzahl_aktionen)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    _plaene_ausrichten(env)
    _cron_reste_entfernen(env)
