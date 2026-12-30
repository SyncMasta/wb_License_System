"""Versionierte Releases von Lizenz-Produkt-Modulen.

Source of Truth für „welcher Tarball liegt für welche Version bereit".
Pro ``product.template`` und Odoo-Serie (19.0, 20.0, ...) darf zu jeder Zeit
höchstens eine Release auf ``is_current=True`` stehen — diese wird vom
täglichen Lizenz-Ping Kunden derselben Serie als neueste Version
ausgeliefert (DECISIONS.md #109). Ein 19er-Kunde bekommt nie einen
20er-Tarball angeboten und umgekehrt.

Ältere Releases bleiben mit ``state='published'`` weiter über das
Kunden-Portal abrufbar (Rollback-Szenario), bis sie auf ``archived``
gesetzt werden.
"""

import base64
import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import SQL

_logger = logging.getLogger(__name__)


RELEASE_STATES = [
    ('draft', 'Entwurf (intern)'),
    ('published', 'Veröffentlicht'),
    ('archived', 'Archiviert'),
]


# Odoo-Modulversion: <Serie>.<x>.<y>.<z>, z. B. 19.0.1.2.0. Andere Formate
# (PHP-Client "1.4.0") haben keine Serie.
_ODOO_VERSION_RE = re.compile(r'^(\d{2}\.0)\.\d+\.\d+\.\d+$')


def odoo_series(version):
    """Odoo-Serie einer Modulversion: '19.0.1.2.0' -> '19.0', sonst False.

    Nimmt auch ungepruefte Eingaben aus der Lizenz-API entgegen.
    """
    if not isinstance(version, str):
        return False
    match = _ODOO_VERSION_RE.match(version.strip())
    return match.group(1) if match else False


def series_sort_key(series):
    """Sortierschluessel fuer Serien: (20, 0) > (19, 0) > ohne Serie."""
    return tuple(int(part) for part in series.split('.')) if series else (0,)


class WbProductRelease(models.Model):
    _name = 'wb.product.release'
    _description = 'Modul-Release (versionierte Tarballs für Lizenz-Produkte)'
    _order = 'product_tmpl_id, released_at desc, id desc'
    _rec_name = 'display_name'

    product_tmpl_id = fields.Many2one(
        'product.template',
        string='Produkt',
        required=True,
        ondelete='cascade',
        index=True,
        domain=[('wb_is_license_product', '=', True)],
    )
    product_code = fields.Char(
        related='product_tmpl_id.wb_technical_code',
        store=True,
        index=True,
    )
    version = fields.Char(
        required=True,
        index=True,
        help="Modul-Version aus __manifest__.py, z.B. '19.0.1.2.0'.",
    )
    attachment_id = fields.Many2one(
        'ir.attachment',
        string='Tarball-Anhang',
        ondelete='restrict',
        domain=[('res_model', '=', 'wb.product.release')],
        help="ir.attachment mit dem .tar.gz-Build der Modul-Version. "
             "Wird von /my/downloads gestreamt.",
    )
    filename = fields.Char(
        string='Dateiname',
        help="Wird im Content-Disposition-Header beim Download verwendet, "
             "z. B. 'wb_bitwarden_pro-19.0.1.2.0.tar.gz'. "
             "Leer = Name aus dem Attachment.",
    )
    released_at = fields.Datetime(
        required=True,
        default=fields.Datetime.now,
        index=True,
    )
    odoo_series = fields.Char(
        string='Odoo-Serie',
        compute='_compute_odoo_series',
        store=True,
        index=True,
        help="Aus der Version abgeleitet, z. B. '19.0'. Leer bei Versionen "
             "ohne Odoo-Präfix (PHP-Client). 'Aktuell' gilt je Serie.",
    )
    state = fields.Selection(
        RELEASE_STATES,
        required=True,
        default='draft',
        index=True,
    )
    is_current = fields.Boolean(
        index=True,
        help="Genau eine Release pro Produkt und Odoo-Serie darf "
             "'is_current' sein. Diese Release meldet der Lizenz-Ping "
             "Kunden derselben Serie als neueste Version. Wird durch "
             "action_set_current gesetzt.",
    )
    changelog = fields.Html(
        string='Changelog',
        help="Optional. Wird im Kunden-Portal über der Release angezeigt.",
    )
    download_count = fields.Integer(
        readonly=True,
        default=0,
        help="Wie oft die Release über das Kunden-Portal heruntergeladen wurde.",
    )
    has_attachment = fields.Boolean(
        compute='_compute_has_attachment',
        store=True,
    )

    display_name = fields.Char(compute='_compute_display_name', store=True)

    company_id = fields.Many2one(
        related='product_tmpl_id.company_id', store=True, index=True,
    )

    # Odoo 19 ignoriert _sql_constraints; deshalb models.Constraint
    _version_unique_per_product = models.Constraint(
        'UNIQUE(product_tmpl_id, version)',
        'Pro Produkt darf jede Versionsnummer nur einmal vergeben werden.',
    )

    @api.depends('product_tmpl_id', 'version')
    def _compute_display_name(self):
        for rec in self:
            tmpl = rec.product_tmpl_id
            label = tmpl.wb_module_technical_name or tmpl.name or '?'
            rec.display_name = f"{label} {rec.version or '?'}"

    @api.depends('version')
    def _compute_odoo_series(self):
        for rec in self:
            rec.odoo_series = odoo_series(rec.version)

    def _same_series_domain(self):
        self.ensure_one()
        return [
            ('product_tmpl_id', '=', self.product_tmpl_id.id),
            ('odoo_series', '=', self.odoo_series),
            ('id', '!=', self.id),
        ]

    @api.depends('attachment_id')
    def _compute_has_attachment(self):
        for rec in self:
            rec.has_attachment = bool(rec.attachment_id)

    @api.constrains('is_current', 'product_tmpl_id', 'state', 'version')
    def _check_single_current_per_product(self):
        for rec in self:
            if not rec.is_current:
                continue
            if rec.state != 'published':
                raise ValidationError(_(
                    "Nur 'published' Releases können auf 'is_current' "
                    "gesetzt werden — Release '%s' ist '%s'."
                ) % (rec.display_name, rec.state))
            duplicates = self.sudo().search(
                rec._same_series_domain() + [('is_current', '=', True)])
            if duplicates:
                raise ValidationError(_(
                    "Pro Produkt und Odoo-Serie darf nur eine Release "
                    "'is_current' sein. Bestehende: %s. Bitte "
                    "action_set_current verwenden, die das automatisch umsetzt."
                ) % ', '.join(duplicates.mapped('display_name')))

    def action_set_current(self):
        """Markiert diese Release als aktuelle Version.

        Setzt ``is_current=False`` auf allen anderen Releases desselben
        Produkts **und derselben Odoo-Serie** und ``is_current=True`` auf
        dieser. Die aktuelle Release anderer Serien bleibt. Falls die Release
        noch im Draft ist, wird sie zugleich auf 'published' gesetzt.
        """
        self.ensure_one()
        if not self.attachment_id:
            raise UserError(_(
                "Release '%s' hat keinen Tarball-Anhang — bitte zuerst "
                "eine Datei hochladen."
            ) % self.display_name)

        # Zwei gleichzeitige Aufrufe fuer dasselbe Produkt nacheinander: der
        # Constraint sieht nur die eigene Transaktion, beide koennten sonst
        # je eine Release derselben Serie auf aktuell setzen.
        self.env.cr.execute(SQL(
            "SELECT id FROM product_template WHERE id = %s FOR UPDATE",
            self.product_tmpl_id.id))
        siblings = self.sudo().search(
            self._same_series_domain() + [('is_current', '=', True)])
        siblings.write({'is_current': False})

        vals = {'is_current': True}
        if self.state == 'draft':
            vals['state'] = 'published'
        self.write(vals)
        return True

    def action_publish(self):
        """Setzt eine Draft-Release auf 'published' (ohne is_current zu ändern)."""
        for rec in self:
            if rec.state == 'draft':
                rec.state = 'published'
        return True

    def action_archive_release(self):
        """Setzt Release auf 'archived'. Wenn sie current war, wird is_current
        entfernt — der Kunde sieht dann keine current-Version mehr,
        bis eine andere Release als current markiert wird."""
        for rec in self:
            rec.write({'state': 'archived', 'is_current': False})
        return True

    @api.private
    def increment_download_count(self):
        """Wird vom Portal-Controller bei jedem Download aufgerufen."""
        for rec in self:
            rec.sudo().download_count = rec.download_count + 1

    # @api.private: legt per sudo veroeffentlichte Releases an, die der
    # Lizenz-Ping an alle Kunden ausliefert. Ueber RPC waere das fuer jeden
    # Login (auch Portal) eine Lieferketten-Luecke. Nur serverseitig nutzen.
    @api.private
    @api.model
    def create_with_file(self, product_tmpl_id, version, file_b64, filename,
                          changelog=None, set_current=False):
        """Convenience-Helper: legt Release + Attachment in einem Rutsch an.

        :param product_tmpl_id: ID des Lizenz-Produkts
        :param version: Versions-String, z. B. '19.0.1.2.0'
        :param file_b64: Base64-encoded Tarball-Inhalt
        :param filename: Dateiname für Content-Disposition
        :param changelog: Optional HTML-String
        :param set_current: Wenn True, sofort als current setzen
        :return: erzeugte wb.product.release
        """
        release = self.sudo().create({
            'product_tmpl_id': product_tmpl_id,
            'version': version,
            'filename': filename,
            'changelog': changelog or False,
            'state': 'published' if set_current else 'draft',
        })
        attachment = self.env['ir.attachment'].sudo().create({
            'name': filename,
            'res_model': 'wb.product.release',
            'res_id': release.id,
            # Odoo 20: ir.attachment.datas entfaellt, Inhalt als Rohbytes.
            'raw': base64.b64decode(file_b64),
        })
        release.attachment_id = attachment
        if set_current:
            release.action_set_current()
        return release
