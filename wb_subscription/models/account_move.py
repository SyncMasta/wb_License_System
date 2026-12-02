"""Rechnungs-Erweiterung für Lizenz-Zeilen + Payment-Hook für License-Issuance.

Zwei Aufgaben:

1. wb_license_ids-Felder auf account.move(.line) für die QWeb-Rechnung,
   damit pro Zeile Key + Domain + Laufzeit angezeigt werden können.

2. **Payment-Hook**: Wird die Rechnung 'in_payment' oder 'paid', wird auf den
   verknüpften sale.order(s) `_wb_issue_license_keys` aufgerufen, bei
   Abo-Rechnungen mit dem Ende der bezahlten Periode (#102). So wird die
   Lizenz erst erzeugt bzw. verlängert, wenn das Geld da ist.

3. **Rückabwicklung** (#104): Fällt eine Rechnung, die Lizenzen verlängert
   hat, aus 'in_payment'/'paid' zurück (Zahlung gelöst, Rücklastschrift) oder
   wird sie gutgeschrieben, wird nichts automatisch zurückgenommen. Es gibt
   eine Telegram-Meldung und eine Aktivität am Lizenzschlüssel.

   Primärer Trigger ist `_invoice_paid_hook`, der vom Odoo-Core garantiert
   aufgerufen wird wenn payment_state auf 'paid' wechselt — unabhängig vom
   Reconcile-Pfad (manuelle Zahlung, SEPA, Stripe-Webhook, ...).
   `payment_state` ist ein computed Field; ein direkter `write`-Override
   greift nicht zuverlässig.

   Der `write`-Override bleibt als Safety-Net für Code-Pfade die `payment_state`
   doch direkt setzen (z.B. Tests oder Custom-Module). _wb_issue_license_keys
   ist idempotent über existing-Lookup, Doppel-Trigger schadet nicht.
"""

import logging

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)


# Ab hier gilt eine Rechnung als bezahlt (#103). 'partial' bewusst nicht:
# eine Teilzahlung verlaengert keine Lizenz.
PAID_STATES = ('paid', 'in_payment')


class AccountMoveLine(models.Model):
    _inherit = 'account.move.line'

    wb_license_ids = fields.Many2many(
        'wb.license.key',
        compute='_compute_wb_license_ids',
        string='WB-Lizenzen',
        groups='wb_subscription.group_wb_subscription_user',
        help="Lizenzschlüssel, die zu dieser Rechnungszeile gehören. "
             "Wird über die verknüpfte Sale Order → Subscription ermittelt.",
    )

    @api.depends('sale_line_ids.order_id')
    def _compute_wb_license_ids(self):
        for line in self:
            if not line.product_id.wb_is_license_product:
                line.wb_license_ids = self.env['wb.license.key']
                continue
            keys = self.env['wb.license.key']
            for sol in line.sale_line_ids:
                keys |= sol.order_id.wb_license_key_ids.filtered(
                    lambda k: k.product_id == line.product_id
                )
            line.wb_license_ids = keys


class AccountMove(models.Model):
    _inherit = 'account.move'

    wb_license_ids = fields.Many2many(
        'wb.license.key',
        compute='_compute_wb_license_ids',
        string='WB-Lizenzen auf Rechnung',
        groups='wb_subscription.group_wb_subscription_user',
    )
    wb_has_license_lines = fields.Boolean(
        compute='_compute_wb_license_ids',
        store=False,
    )
    wb_license_extended = fields.Boolean(
        string='Hat Lizenzen ausgestellt/verlängert',
        readonly=True, copy=False,
        help="Gesetzt, sobald die bezahlte Rechnung Lizenzschlüssel erzeugt "
             "oder verlängert hat. Grundlage für den Hinweis bei Rückabwicklung.",
    )
    wb_reversal_notified = fields.Boolean(
        string='Rückabwicklung gemeldet',
        readonly=True, copy=False,
        help="Idempotenz-Marker: Hinweis zur Rückabwicklung ist verschickt. "
             "Wird bei erneutem Zahlungseingang zurückgesetzt.",
    )

    @api.depends('invoice_line_ids.wb_license_ids', 'invoice_line_ids.product_id')
    def _compute_wb_license_ids(self):
        for move in self:
            move.wb_license_ids = move.invoice_line_ids.mapped('wb_license_ids')
            # Am Produkt festmachen, nicht an vorhandenen Keys: beim Erstkauf
            # gibt es noch keinen Key, der Zahlungs-Hook muss trotzdem greifen.
            move.wb_has_license_lines = any(
                move.invoice_line_ids.product_id.mapped('wb_is_license_product'))

    def _invoice_paid_hook(self):
        """Override: nach Zahlungseingang Lizenz-Issuance auslösen.

        Primärer Trigger. Odoo ruft ihn auf, sobald die Rechnung 'in_payment'
        oder 'paid' wird (``account.move.line._reconcile_post_hook``), egal
        über welchen Pfad (manuelle Zahlung, SEPA, Stripe-Webhook).
        """
        super()._invoice_paid_hook()
        for move in self.filtered(
            lambda m: m.move_type == 'out_invoice' and m.wb_has_license_lines
        ):
            self._wb_trigger_license_issuance(move)

    def write(self, vals):
        """Zahlungsstand-Wechsel, die nicht über den Abgleich laufen.

        - ``payment_state`` direkt gesetzt (Tests, Custom-Module)
        - ``matched_payment_ids`` verknüpft: Zahlung ohne Buchungssatz macht
          die Rechnung 'in_payment' ohne Abgleich, Odoo ruft dann
          ``_invoice_paid_hook`` nicht auf (#103)

        Wird die Rechnung bezahlt, Ausgabe/Verlängerung (idempotent); fällt
        sie zurück, Hinweis statt Rücknahme (#104).
        """
        kandidaten = self.env['account.move']
        vorher = {}
        if 'payment_state' in vals or 'matched_payment_ids' in vals:
            kandidaten = self.filtered(
                lambda m: m.move_type == 'out_invoice' and m.wb_has_license_lines)
            vorher = {m.id: m.payment_state for m in kandidaten}

        result = super().write(vals)

        for move in kandidaten:
            alt, neu = vorher[move.id], move.payment_state
            if neu in PAID_STATES and alt not in PAID_STATES:
                self._wb_trigger_license_issuance(move)
            elif alt in PAID_STATES and neu not in PAID_STATES and move.wb_license_extended:
                move._wb_notify_license_reversal('payment')
        return result

    def _post(self, soft=True):
        posted = super()._post(soft=soft)
        posted.filtered(
            lambda m: m.move_type == 'out_refund' and m._wb_refund_concerns_licenses()
        )._wb_notify_license_reversal('refund')
        return posted

    def _wb_refund_concerns_licenses(self):
        self.ensure_one()
        if self.reversed_entry_id:
            return self.reversed_entry_id.wb_license_extended
        return self.wb_has_license_lines

    def _wb_license_orders_with_period(self):
        """Map each license order of this invoice to the paid period end.

        Odoo 19 EE writes the invoiced subscription period on the invoice
        lines (``subscription_id``, ``deferred_start_date``,
        ``deferred_end_date``, see sale_subscription
        ``sale.order.line._prepare_invoice_line``). The latest
        ``deferred_end_date`` of the order's license lines is the end of the
        paid period. Orders without such a line map to ``None``.
        """
        self.ensure_one()
        result = {}
        for line in self.invoice_line_ids:
            if not line.product_id.wb_is_license_product:
                continue
            for order in line.sale_line_ids.order_id:
                ende = line.deferred_end_date if line.subscription_id else None
                bisher = result.get(order)
                if ende and (not bisher or ende > bisher):
                    result[order] = ende
                else:
                    result.setdefault(order, None)
        return result

    @staticmethod
    def _wb_trigger_license_issuance(move):
        """Ruft _wb_issue_license_keys je Auftrag der Rechnung auf.

        Je Auftrag ein Savepoint: Scheitert einer, bleiben die anderen
        bestehen und dieser bleibt vollständig ungeändert. Exceptions werden
        geloggt, aber nicht weitergeworfen — eine Lizenz-Issuance darf den
        Payment-Hook nicht blockieren.
        """
        if move.move_type != 'out_invoice':
            return
        erledigt = False
        for order, period_end in move._wb_license_orders_with_period().items():
            try:
                with move.env.cr.savepoint():
                    order._wb_issue_license_keys(period_end=period_end)
                erledigt = True
            except Exception as e:
                _logger.exception(
                    "[wb_subscription] License-Issuance auf Rechnung %s für "
                    "Auftrag %s fehlgeschlagen: %s", move.name, order.name, e)
        if erledigt:
            # sudo: Marker-Felder sind readonly und gehoeren zum System, der
            # Zahlungs-Hook laeuft oft im Kontext eines Buchhaltungsbenutzers.
            move.sudo().write({'wb_license_extended': True, 'wb_reversal_notified': False})

    def _wb_affected_license_keys(self):
        """License keys a reversed invoice/refund refers to."""
        self.ensure_one()
        quelle = self.reversed_entry_id or self
        orders = quelle.invoice_line_ids.filtered(
            lambda l: l.product_id.wb_is_license_product).sale_line_ids.order_id
        orders |= orders.filtered('subscription_id').subscription_id
        # sudo: Schluessel sind fuer Buchhaltungsbenutzer nicht lesbar; es wird
        # nur gelesen und eine Aktivitaet angelegt.
        return self.env['wb.license.key'].sudo().search([
            ('sale_order_id', 'in', orders.ids),
            ('state', 'not in', ('cancelled',)),
        ])

    def _wb_notify_license_reversal(self, grund):
        """Telegram + Aktivität am Schlüssel, keine automatische Rücknahme (#104).

        Idempotent über ``wb_reversal_notified``.
        """
        if not self:
            return
        texte = {
            'payment': _("Zahlung der Rechnung %s ist nicht mehr gebucht "
                         "(z. B. Rücklastschrift)."),
            'refund': _("Zur Rechnung wurde die Gutschrift %s gebucht."),
        }
        admin = self.env.ref('base.user_admin', raise_if_not_found=False)
        for move in self:
            if move.wb_reversal_notified:
                continue
            keys = move._wb_affected_license_keys()
            if not keys:
                continue
            text = texte[grund] % move.name
            for key in keys:
                key.activity_schedule(
                    'mail.mail_activity_data_todo',
                    summary=_("Lizenz prüfen: Rechnung rückabgewickelt"),
                    note=_("%(text)s Die Lizenz %(key)s wurde vorher verlängert "
                           "bzw. ausgestellt und bleibt unverändert. Bitte "
                           "prüfen, ob sie gesperrt oder gekürzt werden soll.",
                           text=text, key=key.name),
                    user_id=(admin if admin and admin.active else self.env.user).id,
                )
            self.env['wb.telegram.notifier'].send_message(
                "⚠️ Rückabwicklung: %s Betroffene Lizenzen: %s. Nichts automatisch "
                "geändert, bitte prüfen." % (text, ', '.join(keys.mapped('name'))))
            # sudo: Marker-Feld ist readonly (siehe _wb_trigger_license_issuance)
            move.sudo().write({'wb_reversal_notified': True})
            _logger.info(
                "[wb_subscription] Rückabwicklung %s (%s) gemeldet, %d Lizenz(en).",
                move.name, grund, len(keys))


class AccountPartialReconcile(models.Model):
    _inherit = 'account.partial.reconcile'

    def unlink(self):
        """Fällt eine Lizenzrechnung dadurch aus 'in_payment'/'paid' zurück
        (Zahlung gelöst, Rücklastschrift), Hinweis statt Rücknahme (#104)."""
        invoices = (self.debit_move_id.move_id | self.credit_move_id.move_id).filtered(
            lambda m: m.move_type == 'out_invoice' and m.wb_license_extended
            and m.payment_state in PAID_STATES)
        res = super().unlink()
        if invoices:
            invoices.filtered(
                lambda m: m.payment_state not in PAID_STATES
            )._wb_notify_license_reversal('payment')
        return res


class AccountPayment(models.Model):
    _inherit = 'account.payment'

    def write(self, vals):
        """Zahlungen ohne Buchungssatz (Journal ohne Zwischenkonto) machen die
        Rechnung über ``matched_payment_ids`` 'in_payment', ohne Abgleich.
        Dann ruft Odoo ``_invoice_paid_hook`` nicht auf; ausgelöst wird hier
        beim Zustandswechsel der Zahlung (#103). Fällt die Rechnung dadurch
        zurück (Zahlung storniert/zurückgesetzt), Hinweis statt Rücknahme (#104).
        """
        if 'state' not in vals:
            return super().write(vals)
        invoices = self.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.wb_has_license_lines)
        vorher_bezahlt = invoices.filtered(lambda m: m.payment_state in PAID_STATES)
        res = super().write(vals)
        for invoice in invoices:
            if invoice.payment_state in PAID_STATES:
                if invoice not in vorher_bezahlt:
                    invoice._wb_trigger_license_issuance(invoice)
            elif invoice in vorher_bezahlt and invoice.wb_license_extended:
                invoice._wb_notify_license_reversal('payment')
        return res

