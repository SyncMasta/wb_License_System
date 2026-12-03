"""19.0.2.17.0: Lizenz-Plaene am Periodenanfang ausrichten (#106), Reste des
Dezember-Crons entfernen.

1. Die eigene Anteilsrechnung entfaellt; Odoo rechnet die erste Rechnung ueber
   die Planoption ``billing_first_day`` („Align to Period Start“) anteilig bis
   zum Periodenende. Fuer jeden Plan, der als Standardplan an einem
   Lizenzprodukt haengt oder Abo-Preise eines Lizenzprodukts traegt:
   - Option schon gesetzt: nichts zu tun.
   - Plan wird nur von Lizenzprodukten bzw. Lizenzauftraegen genutzt (keine
     anderen Auftraege, keine Preisregeln anderer Produkte): Option setzen.
   - Plan wird auch anderweitig genutzt: nicht anfassen (deren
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


def _lizenzregeln(env, plan, lizenz):
    """Abo-Preisregeln des Plans, die Lizenzprodukte betreffen."""
    return env['product.pricelist.item'].with_context(active_test=False).search([
        ('plan_id', '=', plan.id),
        '|',
        ('product_tmpl_id', 'in', lizenz.ids),
        ('product_id.product_tmpl_id', 'in', lizenz.ids),
    ])


def _plan_geteilt(env, plan, lizenz):
    """Nutzt etwas ausser Lizenzprodukten den Plan? Dann darf er nicht
    umgestellt werden, sonst aenderte sich dessen Abrechnung."""
    if env['sale.order'].with_context(active_test=False).search_count([
            ('plan_id', '=', plan.id), ('wb_is_license_sub', '=', False)], limit=1):
        return True
    alle = env['product.pricelist.item'].with_context(active_test=False).search([
        ('plan_id', '=', plan.id)])
    return bool(alle - _lizenzregeln(env, plan, lizenz))


def _plaene_ausrichten(env):
    """Plaene ausrichten, die Lizenzprodukte als Standardplan nutzen oder auf
    denen Abo-Preise von Lizenzprodukten stehen (z. B. Jahrespreise einer
    Lizenz auf dem allgemeinen Jahresplan). Geteilte Plaene bekommen eine
    Kopie mit den Preisregeln der Lizenzprodukte (K1: plan.copy() kopiert
    subscription_rule_ids nicht, sonst liefe die Kopie zu list_price)."""
    Template = env['product.template'].with_context(active_test=False)
    lizenz = Template.search([('wb_is_license_product', '=', True)])
    Item = env['product.pricelist.item'].with_context(active_test=False)
    regeln = Item.search([
        ('plan_id', '!=', False),
        '|',
        ('product_tmpl_id', 'in', lizenz.ids),
        ('product_id.product_tmpl_id', 'in', lizenz.ids),
    ])
    plaene = lizenz.wb_default_subscription_plan_id | regeln.plan_id
    for plan in plaene:
        if plan.billing_first_day:
            continue
        standard = lizenz.filtered(lambda t: t.wb_default_subscription_plan_id == plan)
        if plan.billing_period_unit == 'week':
            _logger.warning(
                "[wb_subscription] Migration 19.0.2.17.0: Wochenplan %s (ID %s) mit "
                "Lizenzprodukten kann nicht ausgerichtet werden, bitte von Hand "
                "einen Monats- oder Jahresplan waehlen.", plan.display_name, plan.id)
            continue
        if not _plan_geteilt(env, plan, lizenz):
            plan.billing_first_day = True
            _logger.info(
                "[wb_subscription] Migration 19.0.2.17.0: Plan %s (ID %s) auf „Align to "
                "Period Start“ gestellt (Standardplan von %s).", plan.display_name,
                plan.id, standard.ids)
            continue
        # Idempotent: die Kopie traegt eine XML-ID je Ursprungsplan
        xmlid_name = 'plan_lizenz_%s' % plan.id
        kopie = env.ref('wb_subscription.%s' % xmlid_name, raise_if_not_found=False)
        if not kopie:
            kopie = plan.copy({'name': '%s (Lizenz)' % plan.name, 'billing_first_day': True})
            env['ir.model.data'].create({
                'module': 'wb_subscription', 'name': xmlid_name, 'noupdate': True,
                'model': kopie._name, 'res_id': kopie.id})
            # Name in jeder installierten Sprache, sonst stuende der englische
            # Name auch in der deutschen Oberflaeche
            sprachen = [code for code, _name in env['res.lang'].get_installed()]
            kopie.update_field_translations('name', {
                code: '%s (Lizenz)' % plan.with_context(lang=code).name for code in sprachen})
        vorhanden = {
            (r.pricelist_id.id, r.applied_on, r.product_tmpl_id.id, r.product_id.id)
            for r in Item.search([('plan_id', '=', kopie.id)])}
        neu = Item.browse()
        for regel in _lizenzregeln(env, plan, lizenz):
            schluessel = (regel.pricelist_id.id, regel.applied_on,
                          regel.product_tmpl_id.id, regel.product_id.id)
            if schluessel not in vorhanden:
                neu |= regel.copy({'plan_id': kopie.id})
        standard.write({'wb_default_subscription_plan_id': kopie.id})
        _logger.info(
            "[wb_subscription] Migration 19.0.2.17.0: Plan %s (ID %s) wird auch ausserhalb "
            "der Lizenzen genutzt; Kopie %s (ID %s) mit „Align to Period Start“ angelegt, "
            "%d Preisregel(n) kopiert %s, Standardplan umgestellt fuer %s.",
            plan.display_name, plan.id, kopie.display_name, kopie.id, len(neu), neu.ids,
            standard.ids)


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
        sprachen = ['en_US'] + [code for code, _name in env['res.lang'].get_installed()
                                if code != 'en_US']
        for code in sprachen:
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
