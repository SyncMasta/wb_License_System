"""Rechnungs-Erweiterung für Lizenz-Zeilen + Payment-Hook für License-Issuance.

Zwei Aufgaben:

1. wb_license_ids-Felder auf account.move(.line) für die QWeb-Rechnung,
   damit pro Zeile Key + Domain + Laufzeit angezeigt werden können.

2. **Payment-Hook**: Wenn die Rechnung auf 'paid' wechselt, wird auf den
   verknüpften sale.order(s) `_wb_issue_license_keys` aufgerufen. So wird
   die Lizenz erst erzeugt wenn das Geld da ist.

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

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


PAID_STATES = ('paid', 'in_payment', 'partial')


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

        Primärer Trigger. Vom Odoo-Core garantiert aufgerufen wenn
        payment_state auf 'paid' wechselt — egal über welchen Reconcile-
        Pfad (manuelle Zahlung, SEPA, Stripe-Webhook). Zuverlässiger als
        write()-Override auf computed payment_state.
        """
        super()._invoice_paid_hook()
        for move in self.filtered(
            lambda m: m.move_type == 'out_invoice' and m.wb_has_license_lines
        ):
            self._wb_trigger_license_issuance(move)

    def write(self, vals):
        """Safety-Net für Code-Pfade die payment_state direkt setzen.

        Greift in Tests und manchen Custom-Modulen, die nicht den normalen
        Reconcile-Pfad nutzen. _invoice_paid_hook ist der primäre Trigger.
        _wb_issue_license_keys ist idempotent — Doppel-Trigger schadet nicht.
        """
        moves_just_paid = self.env['account.move']
        if 'payment_state' in vals and vals['payment_state'] in PAID_STATES:
            moves_just_paid = self.filtered(
                lambda m: m.move_type == 'out_invoice'
                and m.payment_state not in PAID_STATES
                and m.wb_has_license_lines
            )

        result = super().write(vals)

        for move in moves_just_paid:
            self._wb_trigger_license_issuance(move)
        return result

    @staticmethod
    def _wb_trigger_license_issuance(move):
        """Findet alle SOs der Move-Lines und ruft _wb_issue_license_keys.

        Exceptions werden geloggt aber nicht weitergeworfen — eine
        Lizenz-Issuance darf den Payment-Hook nicht blockieren.
        """
        try:
            orders = move.invoice_line_ids.mapped('sale_line_ids.order_id')
            for order in orders:
                order._wb_issue_license_keys()
            # Verlaengerungsrechnungen aus dem Dezember-Cron haben keine
            # sale_line_ids, nur invoice_origin (siehe _wb_renewal_orders).
            for order in move._wb_renewal_orders() - orders:
                order._wb_renew_license_keys_from_invoice(move)
        except Exception as e:
            _logger.exception(
                "[wb_subscription] License-Issuance auf Rechnung %s "
                "fehlgeschlagen: %s", move.name, e)

    def _wb_renewal_orders(self):
        """Return the license subscriptions a cron renewal invoice belongs to.

        ``sale.order._cron_generate_renewal_invoices`` creates the yearly
        renewal draft without ``sale_line_ids`` and links it to its order only
        via ``invoice_origin`` (the order name). Linking the lines to the order
        lines (or setting ``subscription_id``) would make Odoo count the
        renewal as an invoiced subscription period (``qty_invoiced``,
        ``next_invoice_date`` moved on posting) and interfere with Odoo's own
        recurring invoicing. So the renewal is resolved here instead.

        Only license lines without ``sale_line_ids`` count, and only license
        orders of the same company and commercial partner.
        """
        self.ensure_one()
        Order = self.env['sale.order']
        if self.move_type != 'out_invoice' or not self.invoice_origin:
            return Order
        lines = self.invoice_line_ids.filtered(
            lambda l: l.product_id.wb_is_license_product and not l.sale_line_ids)
        if not lines:
            return Order
        names = [n.strip() for n in self.invoice_origin.split(',') if n.strip()]
        orders = Order.sudo().search([
            ('name', 'in', names),
            ('company_id', '=', self.company_id.id),
            ('wb_is_license_sub', '=', True),
        ])
        return orders.filtered(
            lambda o: o.partner_id.commercial_partner_id == self.commercial_partner_id)

