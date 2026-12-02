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
     Option anlegen, die Abo-Preisregeln der Lizenzprodukte mitkopieren und
     die Lizenzprodukte darauf umstellen.
   Wochenplaene lassen sich nicht ausrichten: nur Warnung im Log.
2. ``ir.actions.server`` des in 19.0.2.16.0 geloeschten Dezember-Crons
   entfernen (ir.cron loescht seine Serveraktion nicht mit).
3. Renewal-Erinnerungen 60/30 Tage (noupdate): Text ohne „Im Dezember …
   Renewal-Rechnung“. Ersetzt wird nur, wenn der gespeicherte Text noch dem
   alten Standard entspricht (Leerraum egal); sonst nur ein Log-Eintrag.

Idempotent. Rueckweg: betroffene Plaene/Produkte stehen mit ID im Log.
"""

import logging
import re

from markupsafe import Markup

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _preisregeln_kopieren(env, plan, kopie, produkte):
    """Abo-Preisregeln des alten Plans fuer die umgestellten Produkte kopieren.

    ``subscription_rule_ids`` (product.pricelist.item mit plan_id) sind nicht
    copy=True; ohne Kopie liefe die Kopie zu list_price. Mitgenommen werden
    nur Regeln, die diese Produkte betreffen (Vorlage oder Variante), nicht
    Regeln anderer Produkte auf demselben Plan.
    """
    Item = env['product.pricelist.item'].with_context(active_test=False)
    regeln = Item.search([
        ('plan_id', '=', plan.id),
        '|',
        ('product_tmpl_id', 'in', produkte.ids),
        ('product_id.product_tmpl_id', 'in', produkte.ids),
    ])
    neu = Item.browse()
    for regel in regeln:
        neu |= regel.copy({'plan_id': kopie.id})
    return neu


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
            # Name in jeder installierten Sprache, sonst stuende der englische
            # Name auch in der deutschen Oberflaeche
            sprachen = [code for code, _name in env['res.lang'].get_installed()]
            kopie.update_field_translations('name', {
                code: '%s (Lizenz)' % plan.with_context(lang=code).name for code in sprachen})
            regeln = _preisregeln_kopieren(env, plan, kopie, produkte)
            produkte.write({'wb_default_subscription_plan_id': kopie.id})
            _logger.info(
                "[wb_subscription] Migration 19.0.2.17.0: %d Preisregel(n) von Plan %s "
                "auf %s kopiert: %s", len(regeln), plan.id, kopie.id, regeln.ids)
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


_ALT_SATZ = {
    'wb_subscription.mail_template_renewal_reminder_60d': (
        'Im Dezember senden wir Ihnen automatisch die Renewal-Rechnung '
        'für das Folgejahr. Wenn Sie nicht verlängern möchten, antworten '
        'Sie einfach auf diese Mail.'),
    'wb_subscription.mail_template_renewal_reminder_30d': (
        'Die Renewal-Rechnung wird im Dezember automatisch erstellt. '
        'Bitte sorgen Sie für rechtzeitige Begleichung — bei überfälliger '
        'Rechnung wird die Lizenz nach Ablauf der Mahnstufen gesperrt.'),
}
_NEU_SATZ = {
    'wb_subscription.mail_template_renewal_reminder_60d': (
        'Wenn Sie verlängern möchten, antworten Sie einfach auf diese '
        'Mail. Wir schicken Ihnen dann ein Angebot.'),
    'wb_subscription.mail_template_renewal_reminder_30d': (
        'Für eine Verlängerung antworten Sie einfach auf diese Mail. '
        'Ohne Verlängerung endet die Lizenz zum genannten Datum.'),
}


def _norm(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def _erinnerungen_anpassen(env):
    """Absatz mit dem alten Satz ersetzen, je Sprache; nur unveraenderte Texte."""
    for xmlid, alt in _ALT_SATZ.items():
        vorlage = env.ref(xmlid, raise_if_not_found=False)
        if not vorlage:
            continue
        uebersetzungen = {}
        geaendert_von_hand = []
        for code, _name in env['res.lang'].get_installed():
            body = vorlage.with_context(lang=code).body_html or ''
            muster = re.compile(r'<p>\s*' + r'\s+'.join(map(re.escape, alt.split())) + r'\s*</p>')
            if muster.search(str(body)):
                uebersetzungen[code] = Markup(muster.sub(
                    '<p>%s</p>' % _NEU_SATZ[xmlid], str(body), count=1))
            elif 'Dezember' in _norm(str(body)):
                geaendert_von_hand.append(code)
        if uebersetzungen:
            # body_html ist termweise uebersetzt (html_translate): erst die
            # Quellsprache schreiben, dann nur Sprachen, die danach noch den
            # alten Satz zeigen (eigene Uebersetzung).
            reihenfolge = sorted(uebersetzungen, key=lambda c: c != 'en_US')
            for code in reihenfolge:
                aktuell = str(vorlage.with_context(lang=code).body_html or '')
                if code == 'en_US' or muster.search(aktuell):
                    vorlage.with_context(lang=code).write({'body_html': uebersetzungen[code]})
            _logger.info("[wb_subscription] Migration 19.0.2.17.0: Vorlage %s angepasst (%s).",
                         xmlid, ', '.join(uebersetzungen))
        if geaendert_von_hand:
            _logger.warning(
                "[wb_subscription] Migration 19.0.2.17.0: Vorlage %s nennt noch den "
                "Dezember, wurde aber von Hand geaendert (%s) — bitte selbst anpassen.",
                xmlid, ', '.join(geaendert_von_hand))


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    _plaene_ausrichten(env)
    _cron_reste_entfernen(env)
    _erinnerungen_anpassen(env)
