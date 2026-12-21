"""Rechnungs-Erweiterung für Lizenz-Zeilen, Lizenzausgabe nach Zahlung,
Hinweis bei Rückabwicklung.

1. ``wb_license_ids`` an account.move(.line) für die QWeb-Rechnung (Key,
   Domain, Laufzeit je Zeile; nur für Lizenz-Benutzer lesbar).
   ``wb_has_license_lines`` hängt nur am Produkt und braucht keinen
   Lizenzzugriff, damit Buchhaltungsbenutzer Zahlungen erfassen können.

2. **Ausgabe/Verlängerung nach Zahlung** (#102, #103): Wird eine Rechnung
   'in_payment' oder 'paid', ruft ``_wb_trigger_license_issuance`` je Auftrag
   ``_wb_issue_license_keys`` auf, bei Abo-Rechnungen mit dem Ende der
   bezahlten Periode (``deferred_end_date``). Drei Wege führen dorthin:

   - ``_invoice_paid_hook``: Abgleich mit einer Zahlung mit Buchungssatz
     (z. B. Stripe/Mollie über das Zwischenkonto), Bankabgleich.
   - ``write`` auf ``matched_payment_ids``/``payment_state``: Zahlung ohne
     Buchungssatz macht die Rechnung 'in_payment' ohne Abgleich, Odoo ruft
     dann ``_invoice_paid_hook`` nicht auf.
   - ``account.payment.write`` (Zustand der Zahlung ändert sich später).

   Die Ausgabe ist idempotent; ``wb_license_extended`` wird nur gesetzt,
   wenn wirklich ein Schlüssel ausgestellt oder verlängert wurde. Scheitert
   sie, gibt es Telegram und eine Aktivität an der Rechnung (W2).

3. **Rückabwicklung** (#104): Gutschrift zu einer Rechnung, die Lizenzen
   ausgestellt/verlängert hat, gelöster Abgleich
   (``account.partial.reconcile.unlink``) oder zurückgesetzte Zahlung:
   nichts wird zurückgenommen, sondern Telegram + Aktivität am Schlüssel,
   einmal je Ereignis (``wb_reversal_notified``).
"""

import html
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
        compute='_compute_wb_has_license_lines',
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
             "Wird zurückgesetzt, wenn eine neue Zahlung wieder Lizenzen "
             "ausstellt oder verlängert.",
    )

    @api.depends('invoice_line_ids.wb_license_ids')
    def _compute_wb_license_ids(self):
        for move in self:
            move.wb_license_ids = move.invoice_line_ids.mapped('wb_license_ids')

    @api.depends('invoice_line_ids.product_id.wb_is_license_product')
    def _compute_wb_has_license_lines(self):
        # Nur am Produkt, ohne Lizenzzugriff (W1): Buchhaltungsbenutzer ohne
        # Lizenzgruppe muessen Zahlungen erfassen und loesen koennen. Beim
        # Erstkauf gibt es noch keinen Key, der Hook muss trotzdem greifen.
        for move in self:
            move.wb_has_license_lines = any(
                move.invoice_line_ids.product_id.mapped('wb_is_license_product'))

    def _invoice_paid_hook(self):
        """Override: nach Zahlungseingang Lizenz-Issuance auslösen.

        Odoo ruft ihn beim Abgleich auf, sobald die Rechnung 'in_payment'
        oder 'paid' wird (``account.move.line._reconcile_post_hook``).
        """
        super()._invoice_paid_hook()
        for move in self.filtered(
            lambda m: m.move_type == 'out_invoice' and m.wb_has_license_lines
        ):
            self._wb_trigger_license_issuance(move)

    def write(self, vals):
        """Zahlungsstand-Wechsel, die nicht über den Abgleich laufen.

        - ``payment_state`` direkt gesetzt (Custom-Module)
        - ``matched_payment_ids`` verknüpft: Zahlung ohne Buchungssatz macht
          die Rechnung 'in_payment' ohne Abgleich (#103)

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
            lambda m: m.move_type == 'out_refund'
            and m.reversed_entry_id.wb_license_extended
        )._wb_notify_license_reversal('refund')
        return posted

    def _wb_license_orders_with_period(self):
        """Map each license order of this invoice to the paid period.

        Odoo 19 EE writes the invoiced subscription period on the invoice
        lines (``subscription_id``, ``deferred_start_date``,
        ``deferred_end_date``, see sale_subscription
        ``sale.order.line._prepare_invoice_line``). Result per order:
        ``(earliest deferred_start_date, latest deferred_end_date)`` of its
        license lines, ``(None, None)`` without such a line.
        """
        self.ensure_one()
        result = {}
        for line in self.invoice_line_ids:
            if not line.product_id.wb_is_license_product:
                continue
            for order in line.sale_line_ids.order_id:
                start, ende = result.get(order, (None, None))
                if line.subscription_id and line.deferred_end_date:
                    ende = max(filter(None, [ende, line.deferred_end_date]))
                    if line.deferred_start_date:
                        start = min(filter(None, [start, line.deferred_start_date]))
                result[order] = (start, ende)
        return result

    @staticmethod
    def _wb_trigger_license_issuance(move):
        """Ruft _wb_issue_license_keys je Auftrag der Rechnung auf.

        Je Auftrag ein Savepoint: Scheitert einer, bleiben die anderen
        bestehen und dieser bleibt vollständig ungeändert. Ein Fehler wird
        geloggt und gemeldet (Telegram + Aktivität an der Rechnung, W2),
        aber nicht weitergeworfen: die Zahlung darf nicht scheitern.
        """
        if move.move_type != 'out_invoice':
            return
        # sudo: Lizenzausgabe ist ein Systemvorgang. Wer die Zahlung bucht
        # (Buchhaltung, Zahlungsanbieter), braucht weder Verkaufs- noch
        # Lizenzrechte (W1). Damit sind auch die Marker-Felder unten (readonly,
        # gehoeren zum System) schreibbar.
        move = move.sudo()
        geaendert = False
        fehler = []
        for order, (period_start, period_end) in move._wb_license_orders_with_period().items():
            try:
                with move.env.cr.savepoint():
                    geaendert |= bool(order._wb_issue_license_keys(
                        period_end=period_end, period_start=period_start))
            except Exception as e:
                _logger.exception(
                    "[wb_subscription] License-Issuance auf Rechnung %s für "
                    "Auftrag %s fehlgeschlagen: %s", move.name, order.name, e)
                fehler.append(order.name)
        if geaendert or move.wb_license_extended:
            # Wieder bezahlt (auch ohne neue Verlaengerung, W4): eine spaetere
            # Ruecklastschrift soll erneut gemeldet werden.
            move.write({'wb_license_extended': True, 'wb_reversal_notified': False})
        if fehler:
            move._wb_notify_issuance_failed(fehler)

    def _wb_admin_user(self):
        admin = self.env.ref('base.user_admin', raise_if_not_found=False)
        return admin if admin and admin.active else self.env.user

    def _wb_notify_issuance_failed(self, order_names):
        """W2: Ausgabe nach Zahlung gescheitert → Telegram + Aktivität."""
        self.ensure_one()
        text = _("Zahlung zu Rechnung %(move)s ist eingegangen, die Lizenzausgabe "
                 "für %(orders)s ist fehlgeschlagen (siehe Log). Bitte von Hand "
                 "prüfen und nachholen.", move=self.name, orders=', '.join(order_names))
        # sudo: Aktivitaet fuer die Systemverwaltung, auch wenn der Buchende
        # selbst keine Aktivitaeten fuer andere anlegen darf.
        self.sudo().activity_schedule(
            'mail.mail_activity_data_todo',
            summary=_("Lizenzausgabe fehlgeschlagen"),
            note=text,
            user_id=self._wb_admin_user().id,
        )
        # parse_mode=HTML: Belegnamen escapen
        self.env['wb.telegram.notifier'].sudo().send_message(
            "⚠️ " + html.escape(text, quote=False))

    def _wb_affected_license_keys(self):
        """License keys a reversed invoice/refund refers to."""
        self.ensure_one()
        # sudo: Auftraege und Schluessel sind fuer Buchhaltungsbenutzer nicht
        # zwingend lesbar; es wird nur gelesen und eine Aktivitaet angelegt.
        quelle = (self.reversed_entry_id or self).sudo()
        orders = quelle.invoice_line_ids.filtered(
            lambda l: l.product_id.wb_is_license_product).sale_line_ids.order_id
        orders |= orders.filtered('subscription_id').subscription_id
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
        admin = self._wb_admin_user()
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
                    user_id=admin.id,
                )
            self.env['wb.telegram.notifier'].sudo().send_message(
                "⚠️ Rückabwicklung: %s Betroffene Lizenzen: %s. Nichts automatisch "
                "geändert, bitte prüfen." % (
                    html.escape(text, quote=False),
                    html.escape(', '.join(keys.mapped('name')), quote=False)))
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

