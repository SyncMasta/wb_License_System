"""sale.order Erweiterungen + License-Issuance-Logik.

Lizenz-Erzeugung läuft NICHT auf sale.order._action_confirm, sondern erst
wenn die zugehörige Rechnung als bezahlt markiert ist — siehe
account_move.py. So folgt der Bestell-/Zahlungs-Flow dem Odoo-Standard:

  1. Bestellung wird angelegt (Webseite POST oder manuell)
  2. Tobias bestätigt sale.order → Rechnung-Draft entsteht
  3. Rechnung wird versendet (mit Standard-Payment-Link)
  4. Kunde zahlt über den Link (Stripe / SEPA / was auch immer in Odoo
     als Payment-Provider konfiguriert ist)
  5. Zahlungseingang setzt account.move.payment_state = 'paid'
  6. account.move.write hook → _wb_issue_license_keys auf der zugehörigen Order

Damit ist wb_subscription frei von Stripe-spezifischem Code (DECISION #7:
Odoo-Standards nutzen). Tobias kann Provider wechseln ohne dieses Modul anzufassen.

Klartext-Activation-Code lebt nur im RAM zwischen Generate und Mail-Versand,
wird danach mit `del` verworfen. In der DB steht nur der bcrypt-Hash + der
Fernet-encrypted Code im Ticket (siehe DECISION #48).
"""

import html
import logging
from datetime import date, timedelta

from odoo import _, api, fields, models
from odoo.exceptions import RedirectWarning, UserError

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    wb_license_key_ids = fields.One2many(
        'wb.license.key',
        'sale_order_id',
        string='WB-Lizenzschlüssel',
        groups='wb_subscription.group_wb_subscription_user',
    )
    wb_is_license_sub = fields.Boolean(
        compute='_compute_wb_is_license_sub',
        store=True,
        help="True wenn ≥1 Order-Line ein Lizenz-Produkt referenziert.",
    )
    wb_license_count = fields.Integer(
        compute='_compute_wb_license_count',
        string='Anzahl Lizenzen',
        groups='wb_subscription.group_wb_subscription_user',
    )
    wb_upgrade_license_id = fields.Many2one(
        'wb.license.key', string='Upgrade der DEV-Lizenz', readonly=True, copy=False,
        help="Gesetzt am Upsell DEV -> Produktiv. Nach Zahlungseingang wird "
             "diese DEV-Lizenz in eine Produktivlizenz umgewandelt (DECISIONS.md #92).",
    )

    @api.depends('order_line.product_id.wb_is_license_product')
    def _compute_wb_is_license_sub(self):
        for order in self:
            order.wb_is_license_sub = any(
                line.product_id.wb_is_license_product for line in order.order_line
            )

    @api.depends('wb_license_key_ids')
    def _compute_wb_license_count(self):
        for order in self:
            order.wb_license_count = len(order.wb_license_key_ids)

    def _wb_compute_valid_to(self):
        """Rueckfall ohne Abo-Periode: Laufzeit bis 31.12. (alte DECISION #4).

        Nur noch fuer Aufrufe ohne bezahlte Abo-Rechnung (z. B. DEV-Angebot
        von Hand); mit Abo gilt das Periodenende (#102). Wenn schon im
        Dezember bestellt → bis 31.12. nächstes Jahr.
        """
        today = fields.Date.context_today(self)
        eoy = date(today.year, 12, 31)
        if (eoy - today).days < 30:
            eoy = date(today.year + 1, 12, 31)
        return eoy

    def action_confirm(self):
        """Override: bei Lizenz-Orders Subscription-Setup automatisch durchführen."""
        # Plan vor dem Bestaetigen setzen: Odoo 19 lehnt eine Order mit
        # wiederkehrendem Produkt ohne Plan schon in super() ab.
        self._wb_set_default_plan()
        self._wb_check_license_order()
        res = super().action_confirm()
        self._wb_promote_to_subscription()
        self._wb_adopt_renewed_keys()
        return res

    def _wb_check_license_order(self):
        """Lizenzauftraege nur mit ausgerichtetem Plan und wiederkehrenden
        Lizenzprodukten bestaetigen (#106). Gilt auch fuer am Auftrag gewaehlte
        Plaene und Verlaengerungen/Planwechsel; Upsells erben den Plan."""
        for order in self.filtered('wb_is_license_sub'):
            if 'plan_id' not in order._fields or order._wb_is_upsell():
                continue
            lizenz = order.order_line.product_id.filtered('wb_is_license_product')
            nicht_wiederkehrend = lizenz.filtered(lambda p: not p.recurring_invoice)
            if nicht_wiederkehrend:
                raise UserError(_(
                    "Lizenzprodukte werden als Abo verkauft und müssen "
                    "wiederkehrend sein: %s", ', '.join(nicht_wiederkehrend.mapped('display_name'))))
            plan = order.plan_id
            if plan and (not plan.billing_first_day or plan.billing_period_unit == 'week'):
                raise UserError(_(
                    "Der Plan '%(plan)s' am Auftrag %(order)s braucht die Option „Align "
                    "to Period Start“ und eine Periode in Monaten oder Jahren (#106).",
                    plan=plan.display_name, order=order.name))

    def _wb_predecessor_orders(self):
        """Vorgaenger-Abos einer Verlaengerung (Kette ueber subscription_id)."""
        self.ensure_one()
        kette = self.browse()
        vorgaenger = self.subscription_id
        while vorgaenger and vorgaenger not in kette and vorgaenger != self:
            kette |= vorgaenger
            vorgaenger = vorgaenger.subscription_id
        return kette

    def _wb_current_renewal(self):
        """Laufender Nachfolger einer Odoo-Verlaengerung (#107).

        Ist der Auftrag '5_renewed', fuehrt der Verlaengerungsauftrag
        (subscription_id = dieser) das Abo weiter; dem wird gefolgt, auch ueber
        mehrere Verlaengerungen (A → B → C). Sonst der Auftrag selbst.
        """
        self.ensure_one()
        if 'subscription_state' not in self._fields:
            return self
        order, gesehen = self, self.browse()
        while order.subscription_state == '5_renewed' and order not in gesehen:
            gesehen |= order
            nachfolger = self.search([
                ('subscription_id', '=', order.id),
                ('subscription_state', 'in', ('3_progress', '4_paused', '5_renewed', '6_churn')),
            ], limit=1)
            if not nachfolger:
                break
            order = nachfolger
        return order

    def _wb_renewal_chain(self):
        """Alle Auftraege derselben Verlaengerungskette (Vorgaenger und Nachfolger)."""
        self.ensure_one()
        if 'subscription_state' not in self._fields:
            return self
        aktuell = self._wb_current_renewal()
        return aktuell | aktuell._wb_predecessor_orders()

    def _wb_adopt_renewed_keys(self):
        """Odoo-Verlaengerung/Planwechsel (#107): Der neue Auftrag fuehrt das Abo
        weiter, der alte ist '5_renewed'. Die Schluessel ziehen um
        (sale_order_id), es entstehen keine neuen Schluessel oder Codes."""
        if 'subscription_state' not in self._fields:
            return
        for order in self.filtered(lambda o: o.wb_is_license_sub and o.subscription_id
                                   and not o._wb_is_upsell()
                                   and o.subscription_state in ('3_progress', '4_paused')):
            kette = order._wb_predecessor_orders()
            # sudo: Schluessel gehoeren zum System, der Verkauf bestaetigt nur
            keys = self.env['wb.license.key'].sudo().search([('sale_order_id', 'in', kette.ids)])
            if keys:
                keys.write({'sale_order_id': order.id})
                _logger.info(
                    "[wb_subscription] Verlaengerung %s: %d Schluessel von %s uebernommen.",
                    order.name, len(keys), ', '.join(kette.mapped('name')))

    def _wb_set_default_plan(self):
        if 'plan_id' not in self._fields:
            return
        for order in self.filtered(lambda o: o.wb_is_license_sub and not o.plan_id):
            if order._wb_is_upsell():
                continue
            license_products = order.order_line.product_id.filtered('wb_is_license_product')
            plan = license_products.wb_default_subscription_plan_id[:1]
            if not plan:
                # Hier und nicht erst nach super(): Bei wiederkehrendem
                # Produkt ohne Plan bricht Odoo 19 schon in super() mit einer
                # allgemeinen Meldung ab, der Hinweis aufs Produkt kaeme nie an.
                order._wb_raise_missing_plan(license_products[:1])
            order.plan_id = plan.id

    @api.model
    def _wb_raise_missing_plan(self, missing):
        """Raise a RedirectWarning pointing to the license product without default plan."""
        raise RedirectWarning(
            _("Lizenz-Produkt '%s' hat keinen Default-Subscription-Plan "
              "konfiguriert. Ohne Plan kann keine Subscription erstellt "
              "werden.\n\n"
              "Bitte am Produkt unter Tab 'WB Lizenz' einen Plan setzen, "
              "dann hier nochmal auf 'Bestätigen' klicken.")
            % missing.display_name,
            {
                'type': 'ir.actions.act_window',
                'res_model': 'product.template',
                'res_id': missing.product_tmpl_id.id,
                'views': [(False, 'form')],
                'target': 'current',
            },
            _("Produkt öffnen"),
        )

    def _wb_promote_to_subscription(self):
        """Setzt is_subscription + plan_id + Eckdaten bei Lizenz-Orders.

        Idempotent: überschreibt nichts was schon gesetzt ist.

        Wirft RedirectWarning wenn das Lizenz-Produkt keinen Default-Plan hat —
        Tobias bekommt einen "Produkt öffnen"-Button und kann das Feld dort
        pflegen, dann nochmal auf Bestätigen klicken.

        Eckdaten:
        - is_subscription = True
        - plan_id = Default vom Produkt
        - start_date = today (falls leer)
        - kein end_date: das Abo laeuft offen, jede bezahlte Abo-Rechnung
          verlaengert die Schluessel bis zum Ende ihrer Periode (#102)
        - next_invoice_date setzt Odoo; die Erstrechnung rechnet Odoo über die
          Planoption „Align to Period Start“ (billing_first_day) anteilig bis
          zum Periodenende (#106)
        """
        for order in self.filtered('wb_is_license_sub'):
            if order._wb_is_upsell():
                # Upsells sind kein eigenes Abo; Plan und Daten kommen vom Abo.
                continue
            if 'is_subscription' not in order._fields:
                _logger.warning(
                    "[wb_subscription] sale.order.is_subscription nicht verfügbar "
                    "— Subscription-Promote skipped für %s", order.name)
                continue
            license_lines = order.order_line.filtered(
                lambda l: l.product_id.wb_is_license_product
            )
            if not license_lines:
                continue
            # Plan setzen (mit RedirectWarning-Fallback)
            if 'plan_id' in order._fields and not order.plan_id:
                plans = license_lines.product_id.wb_default_subscription_plan_id
                plan = plans[:1]
                if not plan:
                    order._wb_raise_missing_plan(license_lines[0].product_id)
                order.plan_id = plan.id
            # is_subscription
            if not order.is_subscription:
                order.is_subscription = True
            # Eckdaten
            if 'start_date' in order._fields and not order.start_date:
                order.start_date = fields.Date.context_today(order)
            _logger.info(
                "[wb_subscription] Subscription-Promote für %s: plan=%s, "
                "next_invoice_date=%s",
                order.name,
                order.plan_id.display_name if order.plan_id else '-',
                order.next_invoice_date if 'next_invoice_date' in order._fields else '-',
            )

    def _wb_is_upsell(self):
        self.ensure_one()
        return ('subscription_state' in self._fields
                and self.subscription_state == '7_upsell')

    def _wb_issue_license_keys(self, period_end=None, period_start=None):
        """Erzeugt oder verlängert für jede Lizenz-Zeile einen wb.license.key.

        ``period_end``: Ende der bezahlten Abo-Periode (aus den Rechnungszeilen,
        ``deferred_end_date``, siehe account_move.py). Mit Periode (#102):

        - kein Key            → neuer Key bis period_end
        - valid_to >= period_end → nichts zu tun (idempotent)
        - sonst (issued/active/grace/expired) → action_renew bis period_end;
          nie aktivierter Key mit abgelaufenem Fenster bekommt einen neuen Code
        - revoked/cancelled   → keine Auto-Reaktivierung

        Ohne Periode (Aufruf ohne Abo-Rechnung, z. B. DEV-Angebot von Hand)
        gilt die bisherige Logik mit Laufzeit bis 31.12.:

        - issued/active/grace → Mid-Cycle-Payment (z.B. monatliche Teil-Rechnung
          innerhalb eines Jahresvertrags). Key bleibt unverändert, keine Mails.
        - expired              → Year-Rollover (Folgerechnung wurde bezahlt).
                                 action_renew verlängert valid_to, state wird 'active'.
        - issued, valid_to vorbei → Year-Rollover eines nie aktivierten Keys
                                 (der wird nie 'expired'): valid_to verlängert,
                                 state bleibt 'issued'; ist das Aktivierungsfenster
                                 abgelaufen, gibt es einen neuen Code samt Ticket
                                 und Aktivierungs-Mail.
        - revoked/cancelled    → bewusst abgeschaltet, keine Auto-Reaktivierung.
        - kein Key vorhanden   → Initial-Sale, neuen Key erzeugen + Mails versenden.

        Wird ausgelöst durch account.move._invoice_paid_hook, wenn die
        Rechnung 'in_payment' oder 'paid' wird — siehe account_move.py.

        :return: True, wenn ein Schlüssel ausgestellt, verlängert oder
            umgewandelt wurde (Grundlage für wb_license_extended, #104).
        """
        self.ensure_one()
        Key = self.env['wb.license.key'].sudo()
        Ticket = self.env['wb.activation.ticket'].sudo()
        gen = self.env['wb.key.generator'].sudo()

        if self._wb_is_upsell():
            # Upsells erzeugen keine Keys aus ihren (vom Abo kopierten)
            # Zeilen. Einzige Ausnahme: das Upgrade DEV -> Produktiv.
            if self.wb_upgrade_license_id:
                self.wb_upgrade_license_id._convert_to_production(self)
                return True
            return False

        # Rechnung eines verlaengerten Auftrags ('5_renewed') bezahlt: Die
        # Schluessel haengen am Nachfolger (#107), dort weitermachen. Keine
        # neuen Schluessel fuer die alte Periode.
        aktuell = self._wb_current_renewal()
        if aktuell != self:
            _logger.info(
                "[wb_subscription] Zahlung fuer %s (verlaengert) → weiter bei %s.",
                self.name, aktuell.name)
            return aktuell._wb_issue_license_keys(
                period_end=period_end, period_start=period_start)
        kette = self._wb_renewal_chain()

        geaendert = False

        for line in self.order_line:
            if not line.product_id.wb_is_license_product or line.product_uom_qty <= 0:
                continue
            dev_of = line.product_id.product_tmpl_id.wb_dev_of_tmpl_id
            # DEV-Keys laufen unter dem Produktivprodukt (#91).
            key_product = dev_of.product_variant_id if dev_of else line.product_id

            # Ueber die ganze Verlaengerungskette: Schluessel, die (noch) an
            # einem Vorgaenger haengen, zaehlen mit und ziehen hierher um.
            existing = Key.search([
                ('sale_order_id', 'in', kette.ids),
                ('product_id', '=', key_product.id),
            ], limit=1, order='create_date desc')
            if existing and existing.sale_order_id != self:
                existing.sale_order_id = self.id

            if existing and period_end:
                if existing.state in ('revoked', 'cancelled'):
                    _logger.info(
                        "[wb_subscription] Lizenz-ID %s ist %s — keine Auto-Reaktivierung "
                        "auf Order %s.", existing.id, existing.state, self.name)
                    continue
                if existing.valid_to and existing.valid_to >= period_end:
                    _logger.info(
                        "[wb_subscription] Order %s: Lizenz-ID %s gilt schon bis %s "
                        "(Periode bis %s).", self.name, existing.id,
                        existing.valid_to, period_end)
                    continue
                existing.action_renew(new_valid_to=period_end)
                # Tut nur etwas bei nie aktiviertem Key mit abgelaufenem Fenster
                existing._wb_reissue_activation_code()
                geaendert = True
                continue

            if existing:
                # Nie aktivierte Keys werden nicht 'expired' (das verbietet
                # _check_state_activation), sie bleiben 'issued'. Ist ihre
                # Laufzeit vorbei, ist eine neue Zahlung der Year-Rollover.
                issued_abgelaufen = (
                    existing.state == 'issued' and existing.valid_to
                    and existing.valid_to < fields.Date.context_today(self))
                if existing.state in ('issued', 'active', 'grace') and not issued_abgelaufen:
                    _logger.info(
                        "[wb_subscription] Mid-cycle Payment auf Order %s — "
                        "Lizenz-ID %s (state=%s) bleibt unverändert.",
                        self.name, existing.id, existing.state)
                    continue
                if existing.state == 'expired' or issued_abgelaufen:
                    new_valid_to = self._wb_compute_valid_to()
                    _logger.info(
                        "[wb_subscription] Year-Rollover auf Order %s — "
                        "Lizenz-ID %s (activated_at=%s) wird auf %s verlängert.",
                        self.name, existing.id, bool(existing.activated_at),
                        new_valid_to)
                    existing.action_renew(new_valid_to=new_valid_to)
                    if issued_abgelaufen:
                        # Fenster fuer den alten Code meist laengst zu
                        existing._wb_reissue_activation_code()
                    geaendert = True
                    continue
                # revoked / cancelled → bewusst abgeschaltet
                _logger.info(
                    "[wb_subscription] Lizenz-ID %s ist %s — keine Auto-Reaktivierung "
                    "auf Order %s.", existing.id, existing.state, self.name)
                continue

            if dev_of:
                instance = line.wb_license_instance_id
                if not instance:
                    _logger.warning(
                        "[wb_subscription] DEV-Zeile auf Order %s ohne Instanz — "
                        "keine DEV-Lizenz erzeugt.", self.name)
                    self.env['wb.telegram.notifier'].send_message(
                        f"⚠️ DEV-Zeile auf {html.escape(self.name, quote=False)} "
                        "ohne Instanz bezahlt. "
                        "Bitte DEV-Lizenz von Hand zuordnen.")
                    continue
                instance._issue_dev_license(self, valid_to=period_end, valid_from=period_start)
                geaendert = True
                continue

            # Erstzahlung nach Periodenende (W1): valid_from darf nicht nach
            # valid_to liegen, deshalb hoechstens der Periodenbeginn.
            valid_from = min(filter(None, [fields.Date.context_today(self), period_start]))
            valid_to = period_end or self._wb_compute_valid_to()
            instance_limit = line.product_id.wb_instance_limit or 1
            grace_days = line.product_id.wb_activation_grace_days or 90

            activation_code = gen.generate_activation_code()
            activation_hash = gen.hash_activation_code(activation_code)

            key = Key.create({
                'product_id': line.product_id.id,
                'partner_id': self.partner_id.id,
                'sale_order_id': self.id,
                'state': 'issued',
                'valid_from': valid_from,
                'valid_to': valid_to,
                'instance_limit': instance_limit,
                'activation_hash': activation_hash,
                'activation_expires_at': fields.Datetime.now() + timedelta(days=grace_days),
                'company_id': self.company_id.id,
            })

            Ticket.create({
                'license_id': key.id,
                'email': self.partner_id.email or '',
                'encrypted_code': gen.encrypt_code(activation_code),
            })

            try:
                key.action_generate_certificate_pdf()
            except Exception as e:
                _logger.exception(
                    "[wb_subscription] Cert-Auto-Generate für Lizenz-ID %s fehlgeschlagen: %s",
                    key.id, e)

            cert_attachments = key.certificate_ids.ids
            key._send_template(
                'wb_subscription.mail_template_payment_received',
                attachments=cert_attachments,
            )
            key._send_template('wb_subscription.mail_template_activation_instructions')
            key._send_telegram(
                "💰 Neuer Kauf: {partner} — {product} ({key})",
                partner=self.partner_id.name or '',
                product=line.product_id.name,
                key=key.name,
            )
            geaendert = True

            del activation_code
        return geaendert


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    wb_license_instance_id = fields.Many2one(
        'wb.license.instance', string='Instanz (DEV-Lizenz)', copy=False,
        ondelete='set null',
        help="Fuer DEV-Zeilen: die neutralisierte Instanz, an die die "
             "DEV-Lizenz nach Zahlungseingang gebunden wird.",
    )
