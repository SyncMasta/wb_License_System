"""Erweiterungen auf product.template für Lizenz-Produkte.

Auf Template-Ebene (nicht Variant), weil Lizenz-Metadaten über
alle Varianten gleich sind. product.product erbt die Felder automatisch.
"""

import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from .wb_product_release import series_sort_key

_logger = logging.getLogger(__name__)

# 4 alphanumerische Großbuchstaben/Ziffern. Ziffern erlauben Versions-Suffixe
# wie MCP1, MCP2 (Model Context Protocol v1, v2). Einheitliche Länge bleibt bei 4.
PRODUCT_CODE_RE = re.compile(r'^[A-Z0-9]{4}$')


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    wb_is_license_product = fields.Boolean(
        string='Ist Lizenz-Produkt',
        default=False,
        help="Aktiviert wenn dieses Produkt über die WB-Lizenz-Plattform verkauft wird.",
    )
    wb_technical_code = fields.Char(
        string='Technischer Code',
        size=4,
        help="4-stelliger alphanumerischer Code (A-Z, 0-9), z.B. 'TELE', 'TEST' "
             "oder 'MCP1'. Geht in das Public-Key-Format WB-{CODE}-xxx ein.",
    )
    wb_dev_of_tmpl_id = fields.Many2one(
        'product.template',
        string='DEV-Lizenz für',
        domain=[('wb_is_license_product', '=', True), ('wb_dev_of_tmpl_id', '=', False)],
        ondelete='restrict',
        index=True,
        help="Gesetzt am DEV-Produkt: das Produktivprodukt, zu dem es gehört. "
             "Das DEV-Produkt hat keinen eigenen technischen Code; der DEV-Key "
             "läuft unter dem Produktivprodukt, damit Key-Format und Client "
             "gleich bleiben. Preis und Rechnungstext kommen vom DEV-Produkt "
             "(DECISIONS.md #91).",
    )
    wb_dev_tmpl_ids = fields.One2many(
        'product.template', 'wb_dev_of_tmpl_id', string='DEV-Produkte',
    )
    wb_module_technical_name = fields.Char(
        string='Odoo-Modul-Name',
        help="Technischer Name des auszuliefernden Odoo-Moduls, z.B. 'wb_telnyx_voip'.",
    )
    wb_release_ids = fields.One2many(
        'wb.product.release', 'product_tmpl_id',
        string='Modul-Releases',
        help="Versionierte Tarballs des Lizenz-Produkts. "
             "Pro Produkt und Odoo-Serie wird genau eine Release als "
             "'is_current' geführt und vom täglichen Lizenz-Ping an Kunden "
             "derselben Serie ausgeliefert.",
    )
    wb_current_release_id = fields.Many2one(
        'wb.product.release',
        string='Aktuelle Release (neueste Serie)',
        compute='_compute_wb_current_release_id',
        store=True,
        index=True,
        help="Aktuelle Release der neuesten Odoo-Serie, die eine hat; nur "
             "zur Anzeige. "
             "Der Lizenz-Ping nimmt die aktuelle Release der Serie des "
             "Kunden (_wb_current_release).",
    )
    wb_latest_module_version = fields.Char(
        string='Aktuelle Modul-Version',
        compute='_compute_wb_latest_module_version',
        store=True,
        help="Version der aktuellen Release der neuesten Odoo-Serie, nur "
             "zur Anzeige. Der Lizenz-Ping meldet jedem Kunden die aktuelle "
             "Release seiner eigenen Serie.",
    )
    wb_has_downloadable_tarball = fields.Boolean(
        string='Tarball verfügbar',
        compute='_compute_wb_latest_module_version',
        store=True,
    )

    @api.depends('product_variant_ids.wb_max_users')
    def _compute_wb_max_users(self):
        for rec in self:
            variants = rec.product_variant_ids
            rec.wb_max_users = variants.wb_max_users if len(variants) == 1 else 0

    def _inverse_wb_max_users(self):
        for rec in self:
            if len(rec.product_variant_ids) == 1:
                rec.product_variant_ids.wb_max_users = rec.wb_max_users

    def _get_related_fields_variant_template(self):
        # Beim Anlegen schreibt product.template diese Felder nach dem Erzeugen
        # der Variante erneut, damit die Inverse die Variante erreicht.
        return super()._get_related_fields_variant_template() + ['wb_max_users']

    def _wb_current_releases(self):
        """Aktuelle Releases je Odoo-Serie, neueste Serie zuerst."""
        self.ensure_one()
        return self.wb_release_ids.filtered(
            lambda r: r.is_current and r.state == 'published'
        ).sorted(lambda r: series_sort_key(r.odoo_series), reverse=True)

    def _wb_current_release(self, series):
        """Aktuelle Release einer Odoo-Serie (False = ohne Serie) oder leer."""
        self.ensure_one()
        return self._wb_current_releases().filtered(
            lambda r: r.odoo_series == series)[:1]

    @api.depends('wb_release_ids.is_current', 'wb_release_ids.state',
                 'wb_release_ids.odoo_series')
    def _compute_wb_current_release_id(self):
        for rec in self:
            rec.wb_current_release_id = rec._wb_current_releases()[:1]

    @api.depends('wb_current_release_id', 'wb_current_release_id.version',
                 'wb_current_release_id.has_attachment')
    def _compute_wb_latest_module_version(self):
        for rec in self:
            release = rec.wb_current_release_id
            rec.wb_latest_module_version = release.version if release else False
            rec.wb_has_downloadable_tarball = bool(
                release and release.has_attachment)
    wb_instance_limit = fields.Integer(
        string='Erlaubte Instanzen',
        default=1,
        help="Wie viele Odoo-Instanzen dürfen mit einem Key aktiviert werden.",
    )
    wb_extra_instance_price = fields.Float(
        string='Preis pro Zusatzinstanz',
    )
    wb_trial_days = fields.Integer(
        string='Trial-Tage',
        default=7,
        help="Laufzeit eines Tests per Klick im Kunden-Odoo (/api/license/trial). "
             "0 = kein Test für dieses Produkt.",
    )
    # Benutzergrenze je Paket (DECISIONS.md #95). Gespeichert an der Variante,
    # damit Starter/Team/Business als Varianten eines Produkts unterschiedliche
    # Grenzen haben. Am Template nur bei genau einer Variante bearbeitbar (wie
    # default_code im Odoo-Standard).
    wb_max_users = fields.Integer(
        string='Max. Benutzer',
        compute='_compute_wb_max_users',
        inverse='_inverse_wb_max_users',
        help="Höchstzahl der Benutzer, die das Produkt beim Kunden nutzen dürfen "
             "(z. B. VoIP-Benutzer). 0 = unbegrenzt. Wird beim Ausstellen in den "
             "Lizenzschlüssel übernommen und mit /api/license/check gemeldet. "
             "Bei mehreren Varianten an der Variante pflegen.",
    )
    wb_activation_grace_days = fields.Integer(
        string='Activation-Frist (Tage)',
        default=90,
        help="Tage nach Key-Erzeugung, in denen der Activation-Code noch benutzt werden kann.",
    )
    wb_eula_template_id = fields.Many2one(
        'mail.template',
        string='EULA-Template',
    )
    wb_certificate_template_id = fields.Many2one(
        'ir.actions.report',
        string='Zertifikat-Report',
    )
    wb_default_subscription_plan_id = fields.Many2one(
        'sale.subscription.plan',
        string='Default-Subscription-Plan',
        help="Standard-Odoo-Subscription-Plan (Recurrence) — bestimmt den "
             "Cron-Rhythmus der Folge-Rechnungen. Wird beim Bestätigen der "
             "Sale Order automatisch gesetzt, wenn die Order ein Lizenz-Produkt "
             "enthält und noch keinen Plan hat. Der Plan braucht die Option "
             "„Align to Period Start“ (#106).",
    )
    wb_mailing_list_id = fields.Many2one(
        'mailing.list',
        string='Service-Mail-Liste',
        ondelete='set null',
        copy=False,
        help="Mailingliste fuer Service-Mails (Changelog, Sicherheits-Patches) "
             "an Kunden mit aktiver Lizenz dieses Produkts. Wird beim Anlegen "
             "des Produkts (oder beim Setzen von wb_is_license_product=True) "
             "automatisch erzeugt mit Name '[<TECHNICAL_CODE>] <Produkt-Name>'. "
             "Lizenz-Aktivierung subscribed automatisch, expired/revoked/cancelled "
             "unsubscribed (DSGVO-konform per opt_out=True, Audit-Trail bleibt).",
    )
    wb_newsletter_list_id = fields.Many2one(
        'mailing.list',
        string='Newsletter-Liste',
        ondelete='set null',
        help="Liste fuer den Newsletter, getrennt von der Service-Liste "
             "(wb_mailing_list_id). Hierhin traegt der Newsletter-Haken bei der "
             "Aktivierung die Opt-In-Adresse ein. Ist keine Liste gesetzt, wird "
             "niemand eingetragen. Ablauf oder Widerruf der Lizenz meldet von "
             "dieser Liste nicht ab (Einwilligung unabhaengig von der Lizenz).",
    )
    # TOT seit 19.0.2.17.0 (#106): ohne Wirkung, nur noch fuer vorhandene
    # Daten. In einer spaeteren Version entfernen.
    wb_billing_calendar = fields.Selection(
        [
            ('monthly',   'Monatlich (1.–letzter Tag des Monats)'),
            ('quarterly', 'Quartalsweise (Q1: Jan-Mär, Q2: Apr-Jun, Q3: Jul-Sep, Q4: Okt-Dez)'),
            ('biannual',  'Halbjährlich (H1: Jan-Jun, H2: Jul-Dez)'),
            ('yearly',    'Jährlich (Jan-Dez)'),
        ],
        string='Abrechnungs-Kalender (ohne Wirkung)',
        default='monthly',
        help="Ohne Wirkung seit 19.0.2.17.0: Die anteilige Erstrechnung macht "
             "Odoo über die Planoption „Align to Period Start“ (#106). Das Feld "
             "bleibt nur, damit vorhandene Daten nicht verloren gehen.",
    )

    # Odoo 19 ignoriert _sql_constraints; deshalb models.Constraint
    _wb_technical_code_unique = models.Constraint(
        'UNIQUE(wb_technical_code)',
        'Technischer Produkt-Code muss einzigartig sein.',
    )

    @api.constrains('wb_dev_of_tmpl_id', 'wb_technical_code', 'wb_is_license_product')
    def _check_wb_dev_product(self):
        for rec in self.filtered('wb_dev_of_tmpl_id'):
            if not rec.wb_is_license_product:
                raise ValidationError(_("Ein DEV-Produkt muss ein Lizenz-Produkt sein."))
            if rec.wb_technical_code:
                raise ValidationError(_(
                    "Ein DEV-Produkt hat keinen eigenen technischen Code. Der "
                    "Code kommt vom Produktivprodukt."))
            if rec.wb_dev_of_tmpl_id.wb_dev_of_tmpl_id or rec.wb_dev_of_tmpl_id == rec:
                raise ValidationError(_("Ein DEV-Produkt muss auf ein Produktivprodukt verweisen."))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            # Lizenzen werden vorab abgerechnet. Ohne ausdruecklichen Wert
            # gaelte der Datenbank-Standard (auf s02 'delivery'): Odoo laesst
            # solche Zeilen aus Upsells weg und fakturiert Dienstleistungen
            # erst nach gelieferter Menge.
            if vals.get('wb_is_license_product') and 'invoice_policy' not in vals:
                vals['invoice_policy'] = 'order'
        records = super().create(vals_list)
        for rec in records:
            if rec.wb_is_license_product and not rec.wb_mailing_list_id:
                rec._wb_create_mailing_list()
        return records

    def write(self, vals):
        if vals.get('wb_is_license_product') and 'invoice_policy' not in vals:
            # Wie in create: Lizenzprodukte nach Bestellung abrechnen (#101)
            vals = dict(vals, invoice_policy='order')
        if 'wb_technical_code' in vals:
            # Der Code steckt in jedem ausgestellten Schlüssel (WB-<Code>-…) und in
            # product_code der Lizenzen: nach dem ersten Schlüssel nicht mehr änderbar (#97).
            neu = vals['wb_technical_code'] or False
            geaendert = self.filtered(lambda t: (t.wb_technical_code or False) != neu)
            if geaendert and self.env['wb.license.key'].sudo().search_count([
                    ('product_id.product_tmpl_id', 'in', geaendert.ids)], limit=1):
                raise ValidationError(_(
                    "Der technische Code kann nicht mehr geändert werden: Für das Produkt "
                    "gibt es bereits Lizenzschlüssel."))
        res = super().write(vals)
        # Auto-Create der Mailingliste, wenn Produkt nachtraeglich auf
        # Lizenz-Produkt umgestellt wird oder ein technischer Code dazukommt.
        if 'wb_is_license_product' in vals or 'wb_technical_code' in vals:
            for rec in self:
                if (rec.wb_is_license_product
                        and rec.wb_technical_code
                        and not rec.wb_mailing_list_id):
                    rec._wb_create_mailing_list()
        return res

    @api.onchange('wb_is_license_product')
    def _onchange_wb_is_license_product_invoice_policy(self):
        """Form: Lizenzprodukte nach Bestellung abrechnen (siehe create)."""
        if self.wb_is_license_product:
            self.invoice_policy = 'order'

    def _wb_create_mailing_list(self):
        """Erzeugt eine neue mailing.list mit '[<CODE>] <Name>' und verlinkt sie.

        Idempotent — wird nicht aufgerufen wenn schon eine Liste verlinkt ist.
        Best-effort: Fehler werden geloggt aber nicht weitergeworfen, damit
        ein mass_mailing-Konfigurationsproblem das Produkt-Speichern nicht blockt.
        """
        self.ensure_one()
        if self.wb_mailing_list_id:
            return
        if not self.wb_technical_code:
            _logger.warning(
                "[wb_subscription] Mailingliste fuer %s nicht angelegt — "
                "wb_technical_code fehlt.", self.display_name)
            return
        try:
            mailing_list = self.env['mailing.list'].sudo().create({
                'name': f'[{self.wb_technical_code}] {self.name}',
                'is_public': False,
            })
            self.wb_mailing_list_id = mailing_list.id
            _logger.info(
                "[wb_subscription] Mailingliste %s fuer Produkt %s angelegt.",
                mailing_list.name, self.display_name)
        except Exception as e:
            _logger.exception(
                "[wb_subscription] Mailinglisten-Erzeugung fuer %s "
                "fehlgeschlagen: %s", self.display_name, e)

    @api.constrains('wb_default_subscription_plan_id', 'wb_is_license_product')
    def _check_wb_plan_aligned(self):
        for rec in self.filtered('wb_is_license_product'):
            plan = rec.wb_default_subscription_plan_id
            if plan and (not plan.billing_first_day or plan.billing_period_unit == 'week'):
                raise ValidationError(_(
                    "Der Plan '%(plan)s' für das Lizenzprodukt '%(produkt)s' braucht "
                    "die Option „Align to Period Start“ und eine Periode in "
                    "Monaten oder Jahren: Die erste Rechnung läuft anteilig bis "
                    "zum Periodenende, die Lizenz gilt bis dahin (#106).",
                    plan=plan.display_name, produkt=rec.display_name))

    @api.constrains('wb_newsletter_list_id', 'wb_mailing_list_id')
    def _check_wb_newsletter_list(self):
        for rec in self:
            if rec.wb_newsletter_list_id and rec.wb_newsletter_list_id == rec.wb_mailing_list_id:
                raise ValidationError(_(
                    "Newsletter-Liste und Service-Mail-Liste müssen verschieden "
                    "sein: Ablauf oder Widerruf der Lizenz meldet von der "
                    "Service-Liste ab, vom Newsletter nicht."))

    @api.constrains('wb_is_license_product', 'wb_technical_code', 'wb_dev_of_tmpl_id')
    def _check_wb_license_fields(self):
        for rec in self:
            if rec.wb_is_license_product and not rec.wb_dev_of_tmpl_id:
                if not rec.wb_technical_code:
                    raise ValidationError(_(
                        "Lizenz-Produkt '%s' benötigt einen technischen Code "
                        "(4 alphanumerische Großbuchstaben/Ziffern)."
                    ) % rec.display_name)
                if not PRODUCT_CODE_RE.match(rec.wb_technical_code):
                    raise ValidationError(_(
                        "Technischer Code '%s' muss exakt 4 Zeichen aus A-Z/0-9 sein."
                    ) % rec.wb_technical_code)


class ProductProduct(models.Model):
    _inherit = 'product.product'

    wb_technical_code = fields.Char(
        related='product_tmpl_id.wb_technical_code',
        store=True,
        index=True,
    )
    wb_is_license_product = fields.Boolean(
        related='product_tmpl_id.wb_is_license_product',
        store=True,
    )
    wb_max_users = fields.Integer(
        string='Max. Benutzer',
        default=0,
        help="Höchstzahl der Benutzer für diese Variante (Paket). 0 = unbegrenzt.",
    )

    _wb_max_users_not_negative = models.Constraint(
        'CHECK(wb_max_users >= 0)',
        'Max. Benutzer darf nicht negativ sein (0 = unbegrenzt).',
    )

    @api.model
    def _wb_trial_variant(self, product_code):
        """Variant a click trial is issued for: the largest package of the product.

        Unlimited (0) wins, otherwise the highest user limit; ties by id so the
        choice is deterministic. Returns an empty recordset if none exists.
        """
        variants = self.search([
            ('wb_technical_code', '=', product_code),
            ('wb_is_license_product', '=', True),
        ])
        if not variants:
            return variants
        return variants.sorted(
            key=lambda p: (p.wb_max_users == 0, p.wb_max_users, -p.id), reverse=True)[:1]


class SaleSubscriptionPlan(models.Model):
    _inherit = 'sale.subscription.plan'

    @api.constrains('billing_first_day', 'billing_period_unit')
    def _check_wb_license_plan_aligned(self):
        """Ein Plan eines Lizenzprodukts bleibt am Periodenanfang ausgerichtet (#106)."""
        self.env['product.template'].with_context(active_test=False).search([
            ('wb_default_subscription_plan_id', 'in', self.ids),
            ('wb_is_license_product', '=', True),
        ])._check_wb_plan_aligned()
