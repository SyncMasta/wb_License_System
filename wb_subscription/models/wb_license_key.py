"""Hauptmodell der Lizenz-Plattform.

Enthält Public Key, bcrypt-Hash des Activation-Codes, Instanz-Bindung,
Laufzeiten und State-Machine. Siehe ARCHITECTURE.md Kapitel 5.4.

Sicherheits-Kritisch:
- Activation-Code wird NUR als bcrypt-Hash gespeichert (activation_hash).
- Nach erfolgreicher Activation wird activation_hash auf False gesetzt ("burned").
- Activation-Code darf NIEMALS geloggt werden.
"""

import base64
import hashlib
import hmac as py_hmac
import html
import logging
import re
import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import email_normalize
from odoo.tools.misc import hmac as hmac_tool

_logger = logging.getLogger(__name__)

# Abo-Schluessel bleiben nach Periodenende aktiv bis Zahlungsziel + so viele
# Tage (#105), uebersteuerbar per ir.config_parameter wb_subscription.abo_kulanz_tage
ABO_KULANZ_TAGE = 14

# Double-Opt-In (#100): Gueltigkeit des Bestaetigungslinks und HMAC-Scope
NEWSLETTER_CONFIRM_DAYS = 7
NEWSLETTER_TOKEN_SCOPE = 'wb_subscription.newsletter_optin'

# Pruef-Token fuer QR-Code und /license/verify (Audit 12/2026, Entscheidung
# 21.12.2026). Ersetzt die fortlaufende Zertifikat-Nr. als Suchschluessel,
# weil sich die Nummern durchzaehlen lassen. Alphabet ohne 0/O/1/I/L
# (verwechslungsarm beim Abtippen): 23 Buchstaben + 8 Ziffern = 31 Zeichen.
# Entropie: 20 * log2(31) = 20 * 4,954 = ~99,1 Bit (Ziel >= 96 Bit).
VERIFY_TOKEN_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
VERIFY_TOKEN_LENGTH = 20
VERIFY_TOKEN_GROUP = 4
VERIFY_TOKEN_MAX_ATTEMPTS = 5
VERIFY_TOKEN_RE = re.compile(
    r'^[%s]{%d}$' % (VERIFY_TOKEN_ALPHABET, VERIFY_TOKEN_LENGTH))


def normalize_verify_token(value):
    """Normalise user input to the stored token form.

    Removes hyphens and whitespace and upper-cases. Returns '' if the
    result is not a well-formed token (wrong length or characters).
    """
    cleaned = re.sub(r'[\s-]+', '', value or '').upper()
    return cleaned if VERIFY_TOKEN_RE.match(cleaned) else ''


def format_verify_token(token):
    """Display form in groups of four: XXXX-XXXX-XXXX-XXXX-XXXX."""
    token = token or ''
    return '-'.join(
        token[i:i + VERIFY_TOKEN_GROUP]
        for i in range(0, len(token), VERIFY_TOKEN_GROUP))


STATE_SELECTION = [
    ('issued', 'Issued (Key erstellt, nicht aktiviert)'),
    ('trial', 'Trial (7 Tage)'),
    ('active', 'Aktiv'),
    ('grace', 'Grace (Rechnung überfällig)'),
    ('expired', 'Expired'),
    ('revoked', 'Revoked (gesperrt)'),
    ('cancelled', 'Cancelled'),
]


class WbLicenseKey(models.Model):
    _name = 'wb.license.key'
    _description = 'WB Lizenzschlüssel'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'
    _rec_name = 'display_name'

    name = fields.Char(
        string='Public Key',
        required=True,
        copy=False,
        index=True,
        tracking=True,
        help="Lizenzschlüssel im Format WB-{PROD}-{UUID8}{CHK}. Read-only nach Erzeugung.",
    )
    display_name = fields.Char(compute='_compute_display_name', store=True)

    activation_hash = fields.Binary(
        string='Activation-Hash (bcrypt)',
        attachment=False,
        help="bcrypt-Hash des Activation-Codes. Klartext wird nirgendwo gespeichert. "
             "Wird nach erfolgreicher Activation auf False gesetzt.",
        groups='wb_subscription.group_wb_subscription_manager',
    )
    activation_hash_method = fields.Char(default='bcrypt', required=True)
    activated_at = fields.Datetime(string='Aktiviert am', tracking=True)
    activated_fingerprint = fields.Char(
        string='Fingerprint (SHA256)',
        help="Wird beim Activate gesetzt — SHA256(domain + db_uuid).",
    )
    activation_expires_at = fields.Datetime(
        string='Activation-Code läuft ab',
        help="Code kann bis zu diesem Datum verwendet werden.",
    )

    # ----------------------- API-Secret für HMAC-signierte Requests -------
    # Fernet-verschlüsselt, NICHT gehasht: der Server muss die Signatur
    # nachrechnen können und braucht dafür den Klartext. Klartext wird
    # ausschließlich beim Erzeugen einmalig angezeigt.
    api_secret_enc = fields.Binary(
        string='API-Secret (verschlüsselt)',
        attachment=False, copy=False,
        groups='wb_subscription.group_wb_subscription_manager',
        help="Fernet-verschlüsseltes Secret für HMAC-signierte Client-Requests.",
    )
    api_secret_hint = fields.Char(
        string='API-Secret (Hinweis)', copy=False, readonly=True,
        help="Letzte 4 Zeichen des Secrets — zum Abgleich ohne Klartext.",
    )
    api_secret_issued_at = fields.Datetime(
        string='API-Secret erzeugt am', copy=False, readonly=True,
    )
    has_api_secret = fields.Boolean(
        string='API-Secret gesetzt',
        compute='_compute_has_api_secret', store=True,
    )

    # ----------------------- Activation-Consents (DSGVO + Vertragsrecht) ---
    eula_accepted_at = fields.Datetime(
        string='EULA bestätigt am', readonly=True, copy=False,
        help="Zeitpunkt, zu dem der Anwender die EULA beim Aktivieren "
             "explizit bestätigt hat.",
    )
    terms_accepted_at = fields.Datetime(
        string='AGB bestätigt am', readonly=True, copy=False,
        help="Zeitpunkt der ausdrücklichen AGB-Bestätigung.",
    )
    privacy_accepted_at = fields.Datetime(
        string='Datenschutzhinweis bestätigt am', readonly=True, copy=False,
        help="Zeitpunkt der ausdrücklichen DSGVO-/Datenschutzhinweis-Bestätigung.",
    )
    refund_waiver_confirmed_at = fields.Datetime(
        string='Verzicht auf Gutschrift bestätigt am',
        readonly=True, copy=False,
        help="Zeitpunkt, zu dem der Anwender bestätigt hat, dass mit der "
             "Aktivierung der Lizenz keine Gutschrift mehr möglich ist.",
    )
    activation_consent_email = fields.Char(
        string='Bestätigt durch (Email)', readonly=True, copy=False,
        help="Email-Adresse des Anwenders der die Consents beim Activate "
             "bestätigt hat — Audit-Beweis.",
    )
    activation_consent_ip = fields.Char(
        string='IP der Bestätigung', readonly=True, copy=False,
    )
    newsletter_optin_requested_at = fields.Datetime(
        string='Newsletter angefragt am', readonly=True, copy=False,
        help="Zeitpunkt, zu dem beim Activate der Newsletter-Haken gesetzt und "
             "die Bestätigungsmail (Double-Opt-In) verschickt wurde.",
    )
    newsletter_optin_at = fields.Datetime(
        string='Newsletter bestätigt am', readonly=True, copy=False,
        help="Nachweis des Double-Opt-In: Zeitpunkt, zu dem der Link in der "
             "Bestätigungsmail bestätigt wurde. Erst dann steht die Adresse in "
             "der Newsletter-Liste des Produkts. Leer = nicht bestätigt.",
    )
    newsletter_optin_email = fields.Char(
        string='Newsletter-Email', readonly=True, copy=False,
    )

    product_id = fields.Many2one(
        'product.product',
        string='Produkt',
        required=True,
        domain=[('wb_is_license_product', '=', True)],
        tracking=True,
    )
    product_code = fields.Char(
        related='product_id.wb_technical_code',
        store=True,
        index=True,
    )
    partner_id = fields.Many2one(
        'res.partner',
        string='Kunde',
        required=True,
        tracking=True,
    )
    allowed_portal_user_ids = fields.Many2many(
        'res.users',
        relation='wb_license_key_portal_user_rel',
        column1='license_id', column2='user_id',
        string='Zusätzliche Portal-Berechtigte',
        help="Sprint 3 / L-C4 — Whitelist für Portal-Downloads. Wenn LEER: "
             "nur der Käufer-Kontakt (partner_id) selbst darf herunterladen. "
             "Wenn GEFÜLLT: nur die hier gelisteten User dürfen — Sub-"
             "Kontakte mit demselben commercial_partner_id sind ohne "
             "expliziten Eintrag KEIN Sicherheits-Bypass mehr.",
    )
    sale_order_id = fields.Many2one(
        'sale.order',
        string='Abo / Order',
        ondelete='set null',
        help="Sale-Order, aus der die Lizenz erzeugt wurde. "
             "In Odoo 19 EE ist die Subscription gleichzeitig die Order "
             "(is_subscription=True). Bei Trials und NFR-Lizenzen NULL.",
    )

    # ----------------------------------------------------- NFR (Not For Resale)
    # Interne / Eval / Dev-Lizenzen ohne Sale-Order. Werden direkt im
    # aktivierten Zustand erzeugt (state='active'), durchlaufen keinen
    # Activation-Code-Flow und sind nicht in Revenue-Reports einbezogen.
    # Standard-Anwendungsfall: WISSEN BERATUNG lizenziert eigene Module
    # für eigene Tenants (z.B. MCP1 auf wissen-beratung.de).
    is_nfr = fields.Boolean(
        string='NFR (Not For Resale)',
        default=False,
        copy=False,
        tracking=True,
        help="Wenn True: interner / Eval / Dev-Key ohne Sale-Order und "
             "ohne Activation-Code. Wird mit state='active' erzeugt und "
             "ist sofort einsatzbereit. Nicht für kommerzielle Distribution.",
    )

    state = fields.Selection(
        STATE_SELECTION,
        required=True,
        default='issued',
        tracking=True,
        index=True,
    )

    valid_from = fields.Date(required=True, default=fields.Date.context_today, tracking=True)
    valid_to = fields.Date(required=True, tracking=True)
    grace_until = fields.Date(
        compute='_compute_grace_until',
        store=True,
        help="Abgeleitet aus dem Mahnstatus des Handelspartners. Nur bei state='grace' relevant.",
    )
    last_renewal_date = fields.Date()

    bound_domain = fields.Char(string='Gebundene Domain', tracking=True)
    bound_db_uuid = fields.Char(string='Gebundene DB-UUID')
    instance_limit = fields.Integer(default=1, required=True)
    max_users = fields.Integer(
        string='Max. Benutzer',
        compute='_compute_max_users',
        store=True,
        readonly=False,
        tracking=True,
        help="Benutzergrenze des Pakets, 0 = unbegrenzt. Wird beim Ausstellen "
             "aus der Produktvariante übernommen (auch beim Wechsel der Variante) "
             "und kann je Lizenz überschrieben werden. Eine spätere Änderung am "
             "Produkt ändert ausgestellte Lizenzen nicht (DECISIONS.md #95). "
             "/api/license/check meldet den Wert als max_users.",
    )
    instance_current = fields.Integer(compute='_compute_instance_current', store=False)
    instance_ids = fields.One2many(
        'wb.license.instance', 'license_id', string='Fremde Instanzen', readonly=True,
        help="Test-Datenbanken, Kopien und Umzuege, die sich mit diesem Key melden.",
    )
    parent_license_id = fields.Many2one(
        'wb.license.key', string='Produktivlizenz', readonly=True,
        ondelete='restrict', index=True,
        help="Gesetzt bei DEV-Lizenzen: die Lizenz der Produktiv-Datenbank. "
             "Eine DEV-Lizenz gilt nur fuer eine neutralisierte Datenbank.",
    )
    converted_to_license_id = fields.Many2one(
        'wb.license.key', string='Umgewandelt in', readonly=True, copy=False,
        ondelete='set null', index=True,
        help="Gesetzt an einer DEV-Lizenz, die per Upgrade zur Produktivlizenz "
             "ihrer DB wurde. Die DEV-Lizenz ist danach storniert und bleibt nur "
             "fuer die Historie (DECISIONS.md #92).",
    )
    converted_at = fields.Datetime(string='Umgewandelt am', readonly=True, copy=False)

    last_seen_at = fields.Datetime()
    last_seen_ip = fields.Char()
    last_seen_user_agent = fields.Char()
    ping_count_total = fields.Integer(default=0)

    event_ids = fields.One2many('wb.license.event', 'license_id', string='Events', readonly=True)
    migration_ids = fields.One2many('wb.license.migration.request', 'license_id', string='Migrationen')
    ticket_ids = fields.One2many('wb.activation.ticket', 'license_id', string='Tickets')

    is_expiring_soon = fields.Boolean(
        compute='_compute_is_expiring_soon',
        search='_search_is_expiring_soon',
        string='Läuft bald ab (≤30d)',
        help="True wenn valid_to in den nächsten 30 Tagen liegt und Lizenz aktiv/grace ist.",
    )

    notified_activation_7d_at = fields.Datetime(
        string='7-Tage-Reminder gesendet',
        copy=False,
        help="Wann der activation_reminder_7d versendet wurde. Reset bei jedem Activate.",
    )
    notified_activation_30d_at = fields.Datetime(
        string='30-Tage-Reminder gesendet',
        copy=False,
    )
    notified_renewal_60d_at = fields.Datetime(
        string='Renewal-60d-Reminder gesendet',
        copy=False,
        help="Reset bei jeder Verlängerung (action_renew).",
    )
    notified_renewal_30d_at = fields.Datetime(
        string='Renewal-30d-Reminder gesendet',
        copy=False,
    )
    notified_grace_started_at = fields.Datetime(
        string='Grace-Started-Mail gesendet',
        copy=False,
    )
    notified_expired_at = fields.Datetime(
        string='Expired-Mail gesendet',
        copy=False,
    )

    certificate_number = fields.Char(
        string='Zertifikat-Nr',
        copy=False,
        readonly=True,
        help="Fortlaufende Nummer LIZ-YYYY-NNNNN. Wird beim ersten PDF-Erzeugen vergeben.",
    )
    verify_token = fields.Char(
        string='Prüf-Token',
        copy=False,
        readonly=True,
        help="Zufälliges Token für QR-Code und Online-Verifikation (20 Zeichen, "
             "~99 Bit). Wird serverseitig erzeugt und ist nicht änderbar.",
    )
    certificate_ids = fields.One2many(
        'ir.attachment',
        compute='_compute_certificate_ids',
        string='Zertifikats-PDFs',
    )
    certificate_count = fields.Integer(compute='_compute_certificate_ids')
    issue_date = fields.Date(
        string='Ausstelldatum',
        default=fields.Date.context_today,
        readonly=True,
    )

    tag_ids = fields.Many2many(
        'wb.license.tag',
        'wb_license_key_tag_rel',
        'license_id',
        'tag_id',
        string='Tags',
    )
    note = fields.Text(string='Notiz (kunden-sichtbar)')
    internal_note = fields.Text(string='Interne Notiz')

    company_id = fields.Many2one(
        'res.company',
        required=True,
        default=lambda self: self.env.company,
        index=True,
    )
    currency_id = fields.Many2one(related='company_id.currency_id', readonly=True)

    # ----------------------------------------------------- Auto-Bind (Sprint)
    # Zero-Touch-Aktivierung: Wenn der Vertrieb beim Verkauf domain/email
    # vorbelegt und 'armiert', kann der Kunde via /api/license/lookup
    # ohne manuelle Key+Code-Eingabe an seine Lizenz kommen.
    pre_assigned_domain = fields.Char(
        string='Vorbelegte Domain',
        help="Domain die WB beim Vertragsabschluss eintraegt — Match-Kriterium "
             "fuer /api/license/lookup. Format: 'https://kunde.odoo.com' oder "
             "'kunde.odoo.com' (egal). Leer = kein Domain-Match moeglich.",
        copy=False,
    )
    pre_assigned_email = fields.Char(
        string='Vorbelegte Email',
        help="Fallback-Match wenn die Domain noch nicht bekannt ist — z.B. "
             "Kunde liefert nur Firmen-Email beim Verkauf. Match gegen den "
             "im /api/license/lookup mitgeschickten contact_email.",
        copy=False,
    )
    auto_bind_armed = fields.Boolean(
        string='Auto-Bind aktiv',
        copy=False,
        tracking=True,
        help="Wenn True: /api/license/lookup darf diese Lizenz an die naechste "
             "passende DB-UUID binden (sofern domain ODER email matchen). "
             "Wird nach Match automatisch zurueckgesetzt. Schutz vor "
             "Domain-Spoofing — nur WB darf armieren, nicht der Kunde.",
    )
    auto_bind_armed_until = fields.Datetime(
        string='Auto-Bind Ablauf',
        copy=False,
        help="Auto-Disarm-Zeitpunkt (default 1 h nach Armieren). Schuetzt "
             "vor stehengelassenen Armierungen falls der Kunde nicht zeitnah "
             "installiert.",
    )
    auto_bind_armed_at = fields.Datetime(
        string='Auto-Bind aktiviert am',
        copy=False, readonly=True,
    )
    auto_bind_armed_by = fields.Many2one(
        'res.users', string='Auto-Bind aktiviert durch',
        copy=False, readonly=True,
    )
    auto_bind_resolved_at = fields.Datetime(
        string='Auto-Bind aufgeloest am',
        copy=False, readonly=True,
        help="Wann ein Lookup-Match die Lizenz tatsaechlich gebunden hat.",
    )

    # Odoo 19 ignoriert _sql_constraints; deshalb models.Constraint
    _name_unique = models.Constraint('UNIQUE(name)', 'Lizenzschlüssel muss eindeutig sein.')
    _verify_token_unique = models.UniqueIndex(
        '(verify_token) WHERE verify_token IS NOT NULL',
        'Prüf-Token muss eindeutig sein.')
    _instance_limit_positive = models.Constraint(
        'CHECK(instance_limit >= 1)', 'instance_limit muss mindestens 1 sein.')
    _max_users_not_negative = models.Constraint(
        'CHECK(max_users >= 0)',
        'Max. Benutzer darf nicht negativ sein (0 = unbegrenzt).',
    )

    @api.depends('product_id')
    def _compute_max_users(self):
        # Absichtlich nur von product_id abhängig, nicht von
        # product_id.wb_max_users: ausgestellte Lizenzen behalten ihr Paket.
        for rec in self:
            rec.max_users = rec.product_id.wb_max_users or 0

    @api.depends('name', 'product_id', 'partner_id')
    def _compute_display_name(self):
        for rec in self:
            parts = [rec.product_id.name or 'Unknown', rec.partner_id.name or '', f"({rec.name})" if rec.name else '']
            rec.display_name = ' — '.join(p for p in parts if p).strip()

    def _compute_is_expiring_soon(self):
        today = fields.Date.today()
        threshold = today + timedelta(days=30)
        for rec in self:
            rec.is_expiring_soon = bool(
                rec.valid_to
                and today <= rec.valid_to <= threshold
                and rec.state in ('active', 'grace')
            )

    def _search_is_expiring_soon(self, operator, value):
        if operator not in ('=', '!=') or not isinstance(value, bool):
            return []
        today = fields.Date.today()
        threshold = today + timedelta(days=30)
        positive_domain = [
            ('valid_to', '>=', today),
            ('valid_to', '<=', threshold),
            ('state', 'in', ['active', 'grace']),
        ]
        if (operator == '=' and value) or (operator == '!=' and not value):
            return positive_domain
        return ['!'] + ['&', '&'] + positive_domain

    @api.depends('partner_id.commercial_partner_id.followup_status', 'state')
    def _compute_grace_until(self):
        """Leitet grace_until aus Odoo account_followup-Daten ab.

        Siehe ARCHITECTURE.md 8.1: wenn letzte Mahnstufe erreicht ist,
        startet die Grace-Period, und grace_until = heute + delay aus
        aktueller followup_line. Die Mahnstufe hängt am Handelspartner,
        siehe _wb_partner_has_overdue.
        """
        for rec in self:
            partner = rec.partner_id.commercial_partner_id
            if not partner or rec.state != 'grace':
                rec.grace_until = False
                continue
            followup_line = getattr(partner, 'followup_line_id', False)
            if followup_line and getattr(followup_line, 'delay', False):
                rec.grace_until = fields.Date.today() + timedelta(days=followup_line.delay)
            else:
                rec.grace_until = fields.Date.today() + timedelta(days=7)

    def _compute_instance_current(self):
        """Zählt distinct bound_db_uuid+domain-Kombinationen aus Events.

        Aktuell einfach: 1 wenn aktiviert, sonst 0. Kann später erweitert
        werden wenn Multi-Instance-Licenses implementiert werden.
        """
        for rec in self:
            rec.instance_current = 1 if rec.activated_at and rec.bound_domain else 0

    @api.constrains('state', 'activated_at')
    def _check_state_activation(self):
        for rec in self:
            if rec.state in ('active', 'grace', 'expired') and not rec.activated_at:
                raise ValidationError(_(
                    "Lizenz %s ist im State '%s', hat aber kein activated_at. "
                    "Aktivierung muss vor State-Wechsel erfolgen."
                ) % (rec.name, rec.state))

    @api.constrains('valid_from', 'valid_to')
    def _check_validity_range(self):
        for rec in self:
            if rec.valid_from and rec.valid_to and rec.valid_to < rec.valid_from:
                raise ValidationError(_(
                    "valid_to (%s) darf nicht vor valid_from (%s) liegen."
                ) % (rec.valid_to, rec.valid_from))

    @api.model_create_multi
    def create(self, vals_list):
        """Generiert Public Key und Activation-Code, wenn nicht explizit angegeben.

        Der Activation-Code wird NUR im RAM gehalten, als bcrypt gehasht
        und dann verworfen. Für die spätere Portal-Anzeige muss er beim
        Caller (sale.order._wb_issue_license_keys) parallel an das
        Ticket übergeben werden (Fernet-encrypted).

        verify_token is always generated here; only superuser code may
        pass one explicitly (see _check_verify_token_write).
        """
        self._check_verify_token_write(vals_list, on_create=True)
        for vals in vals_list:
            if not vals.get('verify_token'):
                vals['verify_token'] = self._generate_verify_token()
            if not vals.get('name'):
                product = self.env['product.product'].browse(vals.get('product_id'))
                code = product.wb_technical_code
                if not code:
                    raise ValidationError(_(
                        "Produkt '%s' hat keinen wb_technical_code gesetzt."
                    ) % product.display_name)
                vals['name'] = self.env['wb.key.generator'].generate_public_key(code)
            if vals.get('state') in ('issued',) and not vals.get('activation_expires_at'):
                product = self.env['product.product'].browse(vals.get('product_id'))
                grace_days = getattr(product, 'wb_activation_grace_days', 90) or 90
                vals['activation_expires_at'] = fields.Datetime.now() + timedelta(days=grace_days)

        records = super().create(vals_list)
        for rec in records:
            self.env['wb.license.event'].log_event(rec, 'key_generated')
            # Falls Lizenz direkt aktiv erzeugt wird (Trial, Tests):
            # Mailing-List-Subscribe greift hier, da der write-State-Hook
            # nicht ausgeloest wird wenn state schon im create-vals ist.
            if rec.state == 'active':
                rec._wb_subscribe_to_mailing_list()
        return records

    def write(self, vals):
        """State-Watcher fuer Mailing-List-Sync.

        Beim Uebergang auf 'active' (egal welcher Pfad: activate_with_code,
        action_renew, action_reactivate, _cron_update_states) wird der Partner
        in die Produkt-Mailingliste subscribed. Bei 'expired'/'revoked'/
        'cancelled' wird er ausgetragen (opt_out=True, DSGVO-Audit-Trail).

        'grace' triggert nichts — Lizenz funktioniert noch, Kunde soll
        Service-Mails weiter bekommen.
        """
        self._check_verify_token_write([vals])
        old_states = {}
        if 'state' in vals:
            old_states = {rec.id: rec.state for rec in self}
        result = super().write(vals)
        if old_states:
            for rec in self:
                old = old_states.get(rec.id)
                new = rec.state
                if old == new:
                    continue
                if new == 'active':
                    rec._wb_subscribe_to_mailing_list()
                elif new in ('expired', 'revoked', 'cancelled'):
                    rec._wb_unsubscribe_from_mailing_list()
        return result

    @api.model
    def _check_verify_token_write(self, vals_list, on_create=False):
        """Only superuser code may set verify_token explicitly.

        readonly=True only affects the UI; create/write via RPC would still
        accept the field. A chosen or reused token would weaken the
        verification link, so it is server-generated only. On create a
        falsy value is tolerated, it is replaced by a generated token.
        """
        if self.env.su:
            return
        for vals in vals_list:
            if 'verify_token' not in vals:
                continue
            if on_create and not vals['verify_token']:
                continue
            raise AccessError(_(
                "Das Prüf-Token wird automatisch vergeben und kann nicht gesetzt werden."))

    @api.model
    def _generate_verify_token(self):
        """Return a new random token not used by any license yet.

        secrets.choice draws from the OS CSPRNG. A collision is practically
        impossible at ~99 bit; the lookup plus the unique index guard anyway.
        """
        # sudo: Eindeutigkeit muss über alle Lizenzen geprüft werden, auch
        # solche, die der aufrufende Nutzer nicht sehen darf. Es wird nur
        # gezählt, nichts ausgegeben.
        Keys = self.sudo().with_context(active_test=False)
        for _attempt in range(VERIFY_TOKEN_MAX_ATTEMPTS):
            token = ''.join(
                secrets.choice(VERIFY_TOKEN_ALPHABET) for _i in range(VERIFY_TOKEN_LENGTH))
            if not Keys.search_count([('verify_token', '=', token)], limit=1):
                return token
        raise UserError(_("Prüf-Token konnte nicht erzeugt werden. Bitte erneut versuchen."))

    def _ensure_verify_token(self):
        """Assign a verify_token to records that have none (legacy data)."""
        for rec in self:
            if not rec.verify_token:
                # sudo: das Feld ist für Nicht-Superuser gesperrt
                # (_check_verify_token_write); gesetzt wird nur ein serverseitig
                # erzeugter Zufallswert, der Aufrufer hat bereits Zugriff auf rec.
                rec.sudo().verify_token = self._generate_verify_token()

    def _get_verify_token_display(self):
        """Token in groups of four for the certificate."""
        self.ensure_one()
        return format_verify_token(self.verify_token)

    def _wb_subscribe_to_mailing_list(self):
        """Subscribed den Lizenznehmer in die Produkt-Mailingliste.

        Idempotent: bestehende Subscription mit opt_out=True wird wieder
        aktiviert, sonst neu angelegt. Best-effort — Mailing-Probleme
        duerfen die Lizenz-Aktivierung nicht blocken.

        Voraussetzungen die still skippen (mit Log-Warning):
        - Produkt hat keine wb_mailing_list_id (z.B. Produkt vor diesem
          Sprint angelegt, Mailing-Modul nicht installiert, ...)
        - Partner hat keine Email
        """
        self.ensure_one()
        mailing_list = self.product_id.wb_mailing_list_id
        if not mailing_list:
            return
        partner = self.partner_id
        if not partner.email:
            _logger.warning(
                "[wb_subscription] Mailing-Subscribe fuer Lizenz-ID %s "
                "skipped — Partner-ID %s hat keine Email.",
                self.id, partner.id)
            return
        try:
            Contact = self.env['mailing.contact'].sudo()
            Subscription = self.env['mailing.subscription'].sudo()
            contact = Contact.search(
                [('email', '=ilike', partner.email)], limit=1
            )
            if not contact:
                contact = Contact.create({
                    'name': partner.name,
                    'email': partner.email,
                    'country_id': partner.country_id.id,
                })
            subscription = Subscription.search([
                ('contact_id', '=', contact.id),
                ('list_id', '=', mailing_list.id),
            ], limit=1)
            if subscription:
                if subscription.opt_out:
                    subscription.opt_out = False
                    _logger.info(
                        "[wb_subscription] Re-subscribe Partner-ID %s in Liste-ID %s "
                        "(war opt_out).", partner.id, mailing_list.id)
            else:
                Subscription.create({
                    'contact_id': contact.id,
                    'list_id': mailing_list.id,
                })
                _logger.info(
                    "[wb_subscription] Subscribe Partner-ID %s in Liste-ID %s "
                    "(Lizenz-ID %s aktiv).",
                    partner.id, mailing_list.id, self.id)
        except Exception as e:
            _logger.exception(
                "[wb_subscription] Mailing-Subscribe fuer Lizenz-ID %s "
                "fehlgeschlagen: %s", self.id, e)

    def _wb_unsubscribe_from_mailing_list(self):
        """Unsubscribed den Lizenznehmer per opt_out=True.

        Behaelt den Subscription-Record (DSGVO-Audit-Trail), setzt nur
        opt_out=True. Skipped wenn der Partner noch eine andere
        active/grace Lizenz fuer dasselbe Produkt hat — z.B. mehrere
        Tenants, die nicht alle gleichzeitig auslaufen.
        """
        self.ensure_one()
        mailing_list = self.product_id.wb_mailing_list_id
        if not mailing_list or not self.partner_id.email:
            return
        # Andere aktive/grace-Lizenz fuer (partner, product)?
        other_active = self.search([
            ('id', '!=', self.id),
            ('partner_id', '=', self.partner_id.id),
            ('product_id', '=', self.product_id.id),
            ('state', 'in', ('active', 'grace')),
        ], limit=1)
        if other_active:
            _logger.info(
                "[wb_subscription] Unsubscribe Partner-ID %s aus Liste-ID %s skipped — "
                "Partner hat noch aktive Lizenz-ID %s fuer dasselbe Produkt.",
                self.partner_id.id, mailing_list.id, other_active.id)
            return
        try:
            Contact = self.env['mailing.contact'].sudo()
            Subscription = self.env['mailing.subscription'].sudo()
            contact = Contact.search(
                [('email', '=ilike', self.partner_id.email)], limit=1
            )
            if not contact:
                return
            subscription = Subscription.search([
                ('contact_id', '=', contact.id),
                ('list_id', '=', mailing_list.id),
            ], limit=1)
            if subscription and not subscription.opt_out:
                subscription.opt_out = True
                _logger.info(
                    "[wb_subscription] Unsubscribe Partner-ID %s aus Liste-ID %s "
                    "(Lizenz-ID %s state=%s).",
                    self.partner_id.id, mailing_list.id,
                    self.id, self.state)
        except Exception as e:
            _logger.exception(
                "[wb_subscription] Mailing-Unsubscribe fuer Lizenz-ID %s "
                "fehlgeschlagen: %s", self.id, e)

    # ----------------------------------------
    # Auto-Bind (Zero-Touch-Aktivierung)
    # ----------------------------------------

    # Armier-Fenster fuer Auto-Bind. Kurz gehalten (Audit 12/2026): ohne
    # Besitznachweis bindet /api/license/lookup an jede db_uuid, die Produkt-
    # code und Domain bzw. E-Mail kennt. Der Besitznachweis (E-Mail-OTP bzw.
    # Domain-Challenge) kommt mit dem naechsten Client-Release.
    AUTO_BIND_DEFAULT_HOURS = 1

    def action_arm_auto_bind(self):
        """Armiert die Lizenz fuer /api/license/lookup-Auto-Bind.

        Default-Frist: 1 h (AUTO_BIND_DEFAULT_HOURS). Wenn der Kunde in dem
        Fenster ein passendes Produkt-Modul installiert, wird die Lizenz vom
        Server selbst an seine db_uuid gebunden — kein manueller
        Activate-Wizard noetig.

        Voraussetzung: pre_assigned_domain ODER pre_assigned_email gesetzt
        (sonst gibt es keinen Match-Kriterium und Lookup matcht sowieso nie).
        """
        self.ensure_one()
        if self.state in ('revoked', 'cancelled', 'expired'):
            raise UserError(_(
                "Lizenz im Status '%s' kann nicht armiert werden."
            ) % self.state)
        if self.activated_at and self.bound_db_uuid:
            raise UserError(_(
                "Lizenz ist bereits an %s gebunden — Auto-Bind nicht moeglich. "
                "Bitte Migration nutzen."
            ) % (self.bound_domain or self.bound_db_uuid))
        if not (self.pre_assigned_domain or self.pre_assigned_email):
            raise UserError(_(
                "Mindestens 'Vorbelegte Domain' oder 'Vorbelegte Email' muss "
                "gesetzt sein, sonst kann der Lookup keine Lizenz matchen."
            ))
        now = fields.Datetime.now()
        self.write({
            'auto_bind_armed': True,
            'auto_bind_armed_until': now + timedelta(hours=self.AUTO_BIND_DEFAULT_HOURS),
            'auto_bind_armed_at': now,
            'auto_bind_armed_by': self.env.user.id,
        })
        self.env['wb.license.event'].log_event(
            self, 'auto_bind_armed',
            details={
                'pre_assigned_domain': self.pre_assigned_domain or '',
                'pre_assigned_email': self.pre_assigned_email or '',
                'until': self.auto_bind_armed_until.isoformat(),
            },
        )
        return True

    def action_disarm_auto_bind(self):
        """Manuelles Disarm — z.B. wenn der Vertrieb merkt, dass die Daten
        falsch eingetragen waren oder der Kunde abspringt."""
        self.ensure_one()
        if not self.auto_bind_armed:
            return False
        self.write({
            'auto_bind_armed': False,
            'auto_bind_armed_until': False,
        })
        self.env['wb.license.event'].log_event(self, 'auto_bind_disarmed')
        return True

    @staticmethod
    def _normalize_domain(value):
        """Schemata/Trailing-Slashes/Case ignorieren beim Vergleich."""
        if not value:
            return ''
        value = value.strip().lower()
        for prefix in ('https://', 'http://'):
            if value.startswith(prefix):
                value = value[len(prefix):]
                break
        if value.endswith('/'):
            value = value[:-1]
        return value

    @api.model
    def _lookup_for_auto_bind(self, product_code, db_uuid, domain, email):
        """Sucht eine armierte Lizenz die zu (product_code, db_uuid, domain,
        email) passt.

        Match-Regeln (siehe Memory ``todo_license_auto_lookup``):
        - product_code exakt
        - auto_bind_armed=True
        - auto_bind_armed_until > now
        - state in ('issued', 'active') — keine revoked/cancelled/expired
        - db_uuid noch nicht gebunden ODER bereits an db_uuid gebunden
        - normalisierte pre_assigned_domain == domain ODER
          pre_assigned_email.lower() == email.lower()

        Liefert leeres Recordset wenn nichts matched.
        """
        if not product_code or not db_uuid:
            return self.browse()
        norm_domain = self._normalize_domain(domain)
        norm_email = (email or '').strip().lower()
        if not norm_domain and not norm_email:
            return self.browse()
        now = fields.Datetime.now()
        candidates = self.sudo().search([
            ('product_code', '=', product_code.upper()),
            ('auto_bind_armed', '=', True),
            ('auto_bind_armed_until', '>', now),
            ('state', 'in', ('issued', 'active')),
            '|',
            ('bound_db_uuid', '=', False),
            ('bound_db_uuid', '=', db_uuid),
        ])
        for cand in candidates:
            if (norm_domain and self._normalize_domain(cand.pre_assigned_domain) == norm_domain):
                return cand
            if (norm_email and (cand.pre_assigned_email or '').strip().lower() == norm_email):
                return cand
        return self.browse()

    def _bind_via_auto_lookup(self, db_uuid, domain, email, ip=None, user_agent=None):
        """Fuehrt das Auto-Bind durch — wird vom /api/license/lookup-Controller
        gerufen wenn ein Match gefunden wurde.

        Setzt bound_db_uuid + bound_domain, aktiviert die Lizenz wenn noch
        issued, disarmed das auto_bind-Flag und loggt ein Event. Der Kunde
        bekommt damit einen aktiven Status ohne dass er den Activate-Code
        eingeben muesste — Vertrauen liegt bei WB, das die Lizenz armiert hat.
        """
        self.ensure_one()
        gen = self.env['wb.key.generator'].sudo()
        fingerprint = gen.compute_fingerprint(domain, db_uuid)
        now = fields.Datetime.now()
        write_vals = {
            'bound_domain': domain,
            'bound_db_uuid': db_uuid,
            'auto_bind_armed': False,
            'auto_bind_armed_until': False,
            'auto_bind_resolved_at': now,
        }
        if not self.activated_at:
            write_vals.update({
                'activated_at': now,
                'activated_fingerprint': fingerprint,
                'activation_hash': False,
                'state': 'active' if self.state == 'issued' else self.state,
            })
        self.write(write_vals)
        self.env['wb.license.event'].log_event(
            self, 'auto_bind_resolved',
            ip_address=ip, user_agent=user_agent,
            domain=domain, db_uuid=db_uuid,
            details={'matched_email': email or ''},
        )
        if self.product_code:
            install = self.env['wb.license.install'].sudo().search([
                ('product_code', '=', self.product_code),
                ('domain', '=', domain),
                ('db_uuid', '=', db_uuid),
            ], limit=1)
            if install:
                install.mark_converted(self)
        return True

    @api.model
    def issue_nfr_license(
        self,
        product_code,
        bound_domain,
        bound_db_uuid=None,
        partner_id=None,
        valid_years=99,
        instance_limit=1,
        internal_note='',
    ):
        """NFR-Lizenz (Not For Resale) ausstellen — interner Workflow.

        Erzeugt einen pre-activated Key (state='active') ohne Sale-Order
        und ohne Activation-Code-Flow. Bindet direkt an domain/db_uuid.
        Defaults auf 99 Jahre Laufzeit (effektiv perpetuell).

        Standard-Anwendungsfall: WB lizenziert eigene Module für eigene
        Tenants (z.B. MCP1 für wissen-beratung.de).

        :param product_code: 4-stelliger Produkt-Code, z.B. 'MCP1'
        :param bound_domain: Domain die den Key nutzen darf
        :param bound_db_uuid: optional, sonst beim ersten Ping gesetzt
        :param partner_id: default = env.company.partner_id (Self-Issue)
        :param valid_years: default 99 (effektiv perpetuell)
        :param instance_limit: default 1
        :param internal_note: Freitext, an interne Notiz angehängt
        :return: wb.license.key Recordset (genau 1)
        """
        Product = self.env['product.product']
        product = Product.search(
            [
                ('wb_technical_code', '=', product_code),
                ('wb_is_license_product', '=', True),
            ],
            limit=1,
        )
        if not product:
            raise UserError(_(
                "Kein License-Produkt mit Code %s gefunden. "
                "Erst über die Produkt-Liste anlegen "
                "(wb_is_license_product=True, wb_technical_code='%s')."
            ) % (product_code, product_code))

        if partner_id is None:
            partner_id = self.env.company.partner_id.id

        today = fields.Date.context_today(self)
        valid_to = today + timedelta(days=int(valid_years) * 365)

        nfr_marker = _("NFR-Lizenz — keine Sale-Order, keine Revenue-Erfassung.")
        merged_note = (internal_note + '\n\n' + nfr_marker).strip() if internal_note else nfr_marker

        key = self.create([{
            'product_id': product.id,
            'partner_id': partner_id,
            'state': 'active',
            'is_nfr': True,
            'bound_domain': bound_domain,
            'bound_db_uuid': bound_db_uuid or False,
            'valid_from': today,
            'valid_to': valid_to,
            'instance_limit': instance_limit,
            'activated_at': fields.Datetime.now(),
            'activation_hash_method': 'nfr',
            'internal_note': merged_note,
        }])
        self.env['wb.license.event'].log_event(
            key, 'nfr_issued',
            details={
                'product_code': product_code,
                'bound_domain': bound_domain,
                'bound_db_uuid': bound_db_uuid or '(unset)',
                'valid_years': valid_years,
            },
        )
        _logger.info(
            "[wb_subscription] NFR-Lizenz ausgestellt: Lizenz-ID %s (%s).",
            key.id, product_code,
        )
        return key

    @api.model
    def _cron_disarm_auto_bind(self):
        """Disarmed alle Lizenzen, deren auto_bind_armed_until in der
        Vergangenheit liegt — Auto-Disarm-Garantie unabhaengig vom
        Lookup-Endpoint (Server-Restart, Endpoint nicht aufgerufen, ...).
        """
        now = fields.Datetime.now()
        stale = self.sudo().search([
            ('auto_bind_armed', '=', True),
            ('auto_bind_armed_until', '<', now),
        ])
        for rec in stale:
            rec.write({
                'auto_bind_armed': False,
                'auto_bind_armed_until': False,
            })
            self.env['wb.license.event'].log_event(
                rec, 'auto_bind_expired',
                details={'expired_at': now.isoformat()},
            )
        return len(stale)

    def action_revoke(self, reason=None):
        """Manuell sperren. Audit-Event wird geloggt + Mails."""
        self.ensure_one()
        self.write({'state': 'revoked'})
        self.env['wb.license.event'].log_event(
            self, 'revoked',
            details={'reason': reason or '(kein Grund angegeben)'},
        )
        self._send_template('wb_subscription.mail_template_license_revoked')
        self._send_telegram("🚫 Lizenz gesperrt (revoked).")
        return True

    def action_reactivate(self):
        """Von revoked oder expired zurück auf active."""
        self.ensure_one()
        if self.state not in ('revoked', 'expired'):
            raise UserError(_(
                "Reactivate nur möglich wenn Lizenz im State 'revoked' oder 'expired' ist."
            ))
        if not self.activated_at:
            raise UserError(_(
                "Lizenz wurde nie aktiviert — bitte Kunde neu aktivieren lassen."
            ))
        self.write({'state': 'active'})
        self.env['wb.license.event'].log_event(self, 'reactivated')
        return True

    def action_renew(self, new_valid_to):
        """Verlängert Laufzeit auf new_valid_to. Loggt renewal-Event + reset notif flags."""
        self.ensure_one()
        if not new_valid_to:
            raise UserError(_("Neues valid_to erforderlich."))
        self.write({
            'valid_to': new_valid_to,
            'last_renewal_date': fields.Date.today(),
            'state': 'active' if self.state in ('grace', 'expired') and self.activated_at else self.state,
        })
        self._on_state_active()
        self.env['wb.license.event'].log_event(
            self, 'renewal',
            details={'new_valid_to': str(new_valid_to)},
        )
        return True

    def activate_with_code(self, activation_code, domain, db_uuid, ip=None,
                           user_agent=None, consents=None):
        """Prüft Activation-Code und aktiviert die Lizenz.

        Wird vom Controller /api/license/activate aufgerufen. Siehe
        ARCHITECTURE.md 6.2 für den kompletten Flow.

        :param consents: Optional dict mit den Activate-Consents:
            ``{'eula': True, 'terms': True, 'privacy': True,
              'refund_waiver': True, 'newsletter': bool, 'email': str}``.
            Wenn ``None`` übergeben (Backwards-Compat / Tests), läuft die
            Aktivierung ohne Consent-Persistenz durch — der Controller ist
            jedoch dafür verantwortlich, dass die Pflicht-Consents da sind,
            bevor er hier reingeht.

        Returns:
            dict mit 'status' und ggf. 'error' (für Controller-Response).
        """
        self.ensure_one()
        gen = self.env['wb.key.generator']

        if self.activated_at:
            self.env['wb.license.event'].log_event(
                self, 'activation_failed',
                ip_address=ip, user_agent=user_agent, domain=domain, db_uuid=db_uuid,
                details={'reason': 'already_activated'},
            )
            # Keine gebundene Domain zurueckgeben: der Code laesst sich nach
            # der Aktivierung nicht mehr pruefen (activation_hash geleert),
            # wer nur den Key kennt, soll die Kundendomain nicht erfahren.
            return {'status': 'error', 'error': 'ALREADY_ACTIVATED'}

        if self.activation_expires_at and self.activation_expires_at < fields.Datetime.now():
            self.env['wb.license.event'].log_event(
                self, 'activation_failed',
                ip_address=ip, user_agent=user_agent,
                details={'reason': 'code_expired'},
            )
            return {'status': 'error', 'error': 'ACTIVATION_EXPIRED'}

        if not gen.verify_activation_code(activation_code, self.activation_hash):
            self.env['wb.license.event'].log_event(
                self, 'activation_failed',
                ip_address=ip, user_agent=user_agent, domain=domain, db_uuid=db_uuid,
                details={'reason': 'wrong_code'},
            )
            return {'status': 'error', 'error': 'WRONG_CODE'}

        fingerprint = gen.compute_fingerprint(domain, db_uuid)
        now = fields.Datetime.now()
        write_vals = {
            'bound_domain': domain,
            'bound_db_uuid': db_uuid,
            'activated_at': now,
            'activated_fingerprint': fingerprint,
            'activation_hash': False,
            'state': 'active' if self.state == 'issued' else self.state,
        }
        if consents:
            write_vals.update(self._consent_write_vals(consents, now, ip))
        self.write(write_vals)

        self.env['wb.license.event'].log_event(
            self, 'activation',
            ip_address=ip, user_agent=user_agent,
            domain=domain, db_uuid=db_uuid,
        )
        if consents:
            self._log_consent_events(consents, ip, user_agent, domain, db_uuid)
            if consents.get('newsletter') and consents.get('email'):
                # Double-Opt-In (#100): eingetragen wird erst nach Klick
                self._wb_newsletter_send_confirmation()

        if self.product_code:
            install = self.env['wb.license.install'].sudo().search([
                ('product_code', '=', self.product_code),
                ('domain', '=', domain),
                ('db_uuid', '=', db_uuid),
            ], limit=1)
            if install:
                install.mark_converted(self)
        return {'status': 'ok'}

    def _consent_write_vals(self, consents, when, ip):
        """Mappt Consent-dict auf wb.license.key Schreibwerte."""
        vals = {
            'activation_consent_email': (consents.get('email') or '').strip() or False,
            'activation_consent_ip': ip or False,
        }
        if consents.get('eula'):
            vals['eula_accepted_at'] = when
        if consents.get('terms'):
            vals['terms_accepted_at'] = when
        if consents.get('privacy'):
            vals['privacy_accepted_at'] = when
        if consents.get('refund_waiver'):
            vals['refund_waiver_confirmed_at'] = when
        if consents.get('newsletter') and consents.get('email'):
            vals['newsletter_optin_requested_at'] = when
            vals['newsletter_optin_email'] = (consents['email'] or '').strip()
        return vals

    @api.model
    def _wb_email_proof(self, email):
        """Event details for an e-mail address: SHA-256 of the normalized
        address, never the address itself.

        Audit events have no deletion period. The hash still proves which
        address consented (compare against the hash of a given address).
        :return: dict for ``details``, empty without a usable address
        """
        normalized = email_normalize(email or '') or ''
        if not normalized:
            return {}
        return {'email_sha256': hashlib.sha256(normalized.encode()).hexdigest()}

    def _log_consent_events(self, consents, ip, user_agent, domain, db_uuid):
        """Schreibt einen Audit-Event-Eintrag pro bestätigtem Consent."""
        Event = self.env['wb.license.event']
        proof = self._wb_email_proof(consents.get('email'))
        mapping = [
            ('eula', 'eula_accepted'),
            ('terms', 'terms_accepted'),
            ('privacy', 'privacy_accepted'),
            ('refund_waiver', 'refund_waiver_confirmed'),
        ]
        for key, event_type in mapping:
            if consents.get(key):
                Event.log_event(
                    self, event_type,
                    ip_address=ip, user_agent=user_agent,
                    domain=domain, db_uuid=db_uuid,
                    details=proof or None,
                )
        if consents.get('newsletter') and consents.get('email'):
            Event.log_event(
                self, 'newsletter_optin_requested',
                ip_address=ip, user_agent=user_agent,
                domain=domain, db_uuid=db_uuid,
                details=proof or None,
            )

    # ---------------------------------------------- Newsletter Double-Opt-In

    def _wb_newsletter_token(self, expires):
        """HMAC over license, normalized address and expiry (database.secret)."""
        self.ensure_one()
        message = '%s|%s|%s' % (
            self.id, email_normalize(self.newsletter_optin_email or '') or '', int(expires))
        return hmac_tool(self.env(su=True), NEWSLETTER_TOKEN_SCOPE, message)

    def _wb_newsletter_confirm_url(self):
        """Signed, time-limited confirmation link for the pending opt-in."""
        self.ensure_one()
        expires = int((fields.Datetime.now() + timedelta(
            days=NEWSLETTER_CONFIRM_DAYS)).timestamp())
        base = self.get_base_url()
        return '%s/wb/newsletter/bestaetigen/%s/%s/%s' % (
            base, self.id, expires, self._wb_newsletter_token(expires))

    def _wb_newsletter_check_token(self, expires, token):
        """True if ``token`` is valid for this license and not expired."""
        self.ensure_one()
        if not self.newsletter_optin_email or not self.newsletter_optin_requested_at:
            return False
        try:
            expires = int(expires)
        except (TypeError, ValueError):
            return False
        if expires < int(fields.Datetime.now().timestamp()):
            return False
        return py_hmac.compare_digest(str(token or ''), self._wb_newsletter_token(expires))

    def _wb_newsletter_send_confirmation(self):
        """Send the double-opt-in mail to the address given at activation.

        Only when the product has a newsletter list; otherwise there is
        nothing to subscribe to (info log, no address in the log).
        """
        self.ensure_one()
        if not self.product_id.wb_newsletter_list_id:
            _logger.info(
                "[wb_subscription] Produkt %s hat keine Newsletter-Liste — "
                "keine Bestätigungsmail für Lizenz-ID %s.",
                self.product_id.display_name, self.id)
            return False
        template = self.env.ref(
            'wb_subscription.mail_template_newsletter_confirm', raise_if_not_found=False)
        if not template:
            _logger.warning("[wb_subscription] Vorlage Newsletter-Bestätigung fehlt.")
            return False
        # Nicht send_mail: das legte zur Adresse einen Kontakt (res.partner)
        # an, obwohl sie noch unbestaetigt ist. Die Mail geht direkt an die
        # eingegebene Adresse.
        # compute_lang: Sprache aus dem Feld lang der Vorlage (Lizenznehmer);
        # die eingegebene Adresse gehoert in der Regel zu ihm.
        tmpl = template.sudo().with_context(wb_confirm_url=self._wb_newsletter_confirm_url())

        def render(feld):
            return tmpl._render_field(feld, self.ids, compute_lang=True)[self.id]

        email_from = (render('email_from') or self.company_id.email_formatted
                      or self.env.company.email_formatted)
        self.env['mail.mail'].sudo().create({
            'subject': render('subject'),
            'body_html': render('body_html'),
            # leer: Odoo nimmt die Standard-Absenderadresse des Mailservers
            'email_from': email_from or False,
            'email_to': self.newsletter_optin_email,
            'model': self._name,
            'res_id': self.id,
            'auto_delete': True,
        })
        _logger.info(
            "[wb_subscription] Newsletter-Bestätigungsmail für Lizenz-ID %s versendet.",
            self.id)
        return True

    def _wb_newsletter_confirm(self, ip=None, user_agent=None):
        """Second step of the double opt-in: subscribe and record the proof.

        Idempotent: an already confirmed opt-in is not recorded again.
        :return: True if the address is (now) confirmed.
        """
        self.ensure_one()
        if self.newsletter_optin_at:
            return True
        if not self._add_to_product_newsletter(
                self.newsletter_optin_email, ip=ip, user_agent=user_agent):
            return False
        # sudo: Nachweisfelder sind readonly, die Bestaetigung kommt von einer
        # oeffentlichen Route ohne Benutzer (Token wurde vorher geprueft).
        self.sudo().write({'newsletter_optin_at': fields.Datetime.now()})
        # Nachweis ohne Klartext: Hash der bestaetigten Adresse
        self.env['wb.license.event'].sudo().log_event(
            self, 'newsletter_optin', ip_address=ip, user_agent=user_agent,
            details=self._wb_email_proof(self.newsletter_optin_email) or None)
        return True

    @api.model
    def _wb_newsletter_optin_retention(self, days):
        """Delete unconfirmed newsletter requests older than ``days`` (#100).

        Clears address and request time on the key and deletes the request
        events (address, IP, user agent). Confirmed opt-ins stay as proof.
        :return: number of cleaned keys
        """
        grenze = fields.Datetime.now() - timedelta(days=days)
        # sudo: Aufbewahrung ist ein Systemvorgang; Audit-Events sind per ORM
        # nur als Superuser aenderbar/loeschbar.
        keys = self.sudo().search([
            ('newsletter_optin_at', '=', False),
            ('newsletter_optin_requested_at', '!=', False),
            ('newsletter_optin_requested_at', '<', grenze),
        ])
        if keys:
            self.env['wb.license.event'].sudo().search([
                ('license_id', 'in', keys.ids),
                ('event_type', '=', 'newsletter_optin_requested'),
            ]).unlink()
            keys.write({'newsletter_optin_email': False,
                        'newsletter_optin_requested_at': False})
        return len(keys)

    def _add_to_product_newsletter(self, email, ip=None, user_agent=None):
        """Add the opt-in address to the product's newsletter list.

        Only ``wb_newsletter_list_id`` counts. Without it nothing is added
        (info log); there is deliberately no fallback to the service list
        (``wb_mailing_list_id``) or to a name prefix search. Expiry or
        revocation of the license never unsubscribes from this list.
        """
        self.ensure_one()
        Event = self.env['wb.license.event']
        MailingContact = self.env.get('mailing.contact')
        if MailingContact is None:
            _logger.info(
                "[wb_subscription] mass_mailing nicht installiert — "
                "Newsletter-Opt-In für Lizenz-ID %s übersprungen.", self.id)
            Event.log_event(
                self, 'newsletter_optin_failed',
                ip_address=ip, user_agent=user_agent,
                # Ohne Adresse: dieses Event faellt unter keine Loeschfrist,
                # und fuer die Fehlersuche reicht der Grund.
                details={'reason': 'mass_mailing_not_installed'},
            )
            return False

        mlist = self.product_id.wb_newsletter_list_id.sudo().filtered('active')
        if not mlist:
            _logger.info(
                "[wb_subscription] Produkt %s hat keine Newsletter-Liste — "
                "Opt-In der Lizenz-ID %s nicht eingetragen.",
                self.product_id.display_name, self.id)
            return False

        normalized = email_normalize(email)
        if not normalized:
            _logger.info(
                "[wb_subscription] Newsletter-Opt-In der Lizenz-ID %s: Adresse "
                "ungültig, nicht eingetragen.", self.id)
            return False

        # Exakter Vergleich ueber email_normalized: '=ilike' behandelte '_'
        # und '%' in der Adresse als Platzhalter und traefe fremde Kontakte.
        contact = MailingContact.sudo().search(
            [('email_normalized', '=', normalized)], limit=1)
        if not contact:
            return MailingContact.sudo().create({
                'email': email.strip(),
                'name': normalized.split('@', 1)[0],
                'list_ids': [(6, 0, [mlist.id])],
            })
        Subscription = self.env['mailing.subscription'].sudo()
        subscription = Subscription.search([
            ('contact_id', '=', contact.id),
            ('list_id', '=', mlist.id),
        ], limit=1)
        if not subscription:
            Subscription.create({'contact_id': contact.id, 'list_id': mlist.id})
        elif subscription.opt_out:
            # Neue, ausdrueckliche Einwilligung bei der Aktivierung
            subscription.opt_out = False
        return contact

    def _compute_certificate_ids(self):
        Attach = self.env['ir.attachment'].sudo()
        for rec in self:
            attachments = Attach.search([
                ('res_model', '=', 'wb.license.key'),
                ('res_id', '=', rec.id),
                ('name', '=like', 'Zertifikat%'),
            ])
            rec.certificate_ids = attachments
            rec.certificate_count = len(attachments)

    def _ensure_certificate_number(self):
        for rec in self:
            if not rec.certificate_number:
                rec.certificate_number = self.env['ir.sequence'].next_by_code(
                    'wb.license.certificate') or f"LIZ-{fields.Date.today().year}-{rec.id:05d}"

    def _get_verify_url(self):
        """Öffentliche Verifikations-URL für QR-Code auf dem Zertifikat.

        Enthält das zufällige Prüf-Token, weder den Lizenzschlüssel noch
        die Zertifikat-Nr. (Audit 12/2026): Zertifikate werden
        weitergegeben, der Key identifiziert die Lizenz bei
        /api/license/check, und fortlaufende Nummern ließen sich
        durchzählen. Ohne Token bleibt der Pfad leer; das Token wird beim
        Anlegen und spätestens in action_generate_certificate_pdf vergeben.
        """
        self.ensure_one()
        base = self.env['ir.config_parameter'].sudo().get_param(
            'web.base.url') or 'https://my.wissen-beratung.de'
        return f"{base.rstrip('/')}/license/verify/{self.verify_token or ''}"

    def action_generate_certificate_pdf(self):
        """Erzeugt Zertifikat-PDF und hängt es als ir.attachment an.

        Bei wiederholtem Aufruf: neue Version mit aktuellem Zeitstempel
        im Dateinamen. Alte bleiben erhalten (Audit-Historie).
        """
        self.ensure_one()
        self._ensure_certificate_number()
        self._ensure_verify_token()
        report = self.env.ref('wb_subscription.action_report_license_certificate')
        pdf_content, _mime = report._render_qweb_pdf(
            report.report_name, res_ids=self.ids,
        )
        filename = f"Zertifikat_{self.certificate_number}_{fields.Datetime.now().strftime('%Y%m%d_%H%M')}.pdf"
        attachment = self.env['ir.attachment'].sudo().create({
            'name': filename,
            'type': 'binary',
            'datas': base64.b64encode(pdf_content),
            'res_model': 'wb.license.key',
            'res_id': self.id,
            'mimetype': 'application/pdf',
        })
        self.env['wb.license.event'].log_event(
            self, 'certificate_generated',
            details={'attachment_id': attachment.id, 'number': self.certificate_number},
        )
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'self',
        }

    @api.depends('api_secret_hint')
    def _compute_has_api_secret(self):
        """Ob ein Secret hinterlegt ist — ohne das Binary-Feld zu lesen.

        Der Hint wird zusammen mit dem Secret gesetzt und mit ihm gelöscht,
        ist also ein verlässlicher Indikator und für alle Nutzer lesbar.
        """
        for rec in self:
            rec.has_api_secret = bool(rec.api_secret_hint)

    def action_generate_api_secret(self):
        """Erzeugt ein neues API-Secret und zeigt es EINMALIG an.

        Rotation ist ausdrücklich erlaubt: das alte Secret wird sofort
        ungültig, der Client muss das neue eingetragen bekommen. Deshalb
        Warn-Text in der Notification statt stiller Rotation.

        Das Secret landet NICHT im Chatter, nicht im Log und nicht per
        Mail — dieselbe Regel wie beim Activation-Code.
        """
        self.ensure_one()
        # Der Button ist nur im View auf Manager beschraenkt, per call_button
        # erreicht ihn jeder mit Leserecht. Schreibrecht (Manager) pruefen,
        # bevor per sudo geschrieben und der Klartext zurueckgegeben wird.
        self.check_access('write')
        gen = self.env['wb.key.generator'].sudo()
        secret = gen.generate_api_secret()
        # Vor dem Schreiben merken — danach ist api_secret_issued_at immer
        # gesetzt und die Unterscheidung Erstausgabe/Rotation dahin.
        is_rotation = bool(self.api_secret_issued_at)
        self.sudo().write({
            'api_secret_enc': gen.encrypt_code(secret),
            'api_secret_hint': secret[-4:],
            'api_secret_issued_at': fields.Datetime.now(),
        })
        self.env['wb.license.event'].sudo().log_event(
            self, 'api_secret_issued',
            details={'rotated': is_rotation},
        )
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("API-Secret erzeugt"),
                'message': _(
                    "%s\n\nJetzt kopieren — es wird nie wieder angezeigt. "
                    "Ein zuvor ausgegebenes Secret ist ab sofort ungültig."
                ) % secret,
                'type': 'warning',
                'sticky': True,
            },
        }

    def action_revoke_api_secret(self):
        """Entfernt das Secret. Signierte Requests dieses Keys scheitern danach."""
        self.ensure_one()
        # wie action_generate_api_secret: Schreibrecht vor dem sudo-Write
        self.check_access('write')
        if not self.api_secret_hint:
            return False
        self.sudo().write({
            'api_secret_enc': False,
            'api_secret_hint': False,
            'api_secret_issued_at': False,
        })
        self.env['wb.license.event'].sudo().log_event(self, 'api_secret_revoked')
        return True

    def _get_api_secret(self):
        """Entschlüsselt das Secret für die Signaturprüfung.

        Nur aus dem Verifikationspfad aufrufen. Rückgabe niemals loggen,
        in Events schreiben oder an den Client zurückgeben.
        """
        self.ensure_one()
        raw = self.sudo().api_secret_enc
        if not raw:
            return None
        try:
            return self.env['wb.key.generator'].sudo().decrypt_code(raw)
        except Exception:
            # Key-Rotation ohne History, korruptes Feld: als "kein Secret"
            # behandeln statt den Request mit einer Exception zu killen.
            _logger.exception(
                "[wb_subscription] API-Secret von Lizenz-ID %s nicht entschlüsselbar",
                self.id)
            return None

    def record_ping(self, ip=None, user_agent=None):
        """Trägt Ping-Metadaten ein. Wird vom Check-Endpoint aufgerufen."""
        self.ensure_one()
        self.write({
            'last_seen_at': fields.Datetime.now(),
            'last_seen_ip': ip,
            'last_seen_user_agent': user_agent,
            'ping_count_total': self.ping_count_total + 1,
        })

    def _matches_binding(self, domain, db_uuid):
        """True wenn (domain, db_uuid) die gebundene Instanz ist.

        Fehlende Domain auf einer Seite zaehlt nicht als Abweichung, damit
        Clients ohne web.base.url (z. B. PHP mit synthetischer Kennung)
        nicht als fremd gelten.
        """
        self.ensure_one()
        if db_uuid != self.bound_db_uuid:
            return False
        if not domain or not self.bound_domain:
            return True
        return self._normalize_domain(domain) == self._normalize_domain(self.bound_domain)

    # Privat (Audit 12/2026): legt per sudo Instanzen an und vergibt Eval,
    # Kulanz und DEV-Lizenzen; nur der Check-Controller ruft das auf.
    @api.private
    def resolve_instance(self, domain, db_uuid, is_neutralized, readonly=False):
        """Prueft beim Check, ob der Ping von der gebundenen Instanz kommt.

        :param readonly: True fuer unsignierte Checks. Dann wird nur der
            gespeicherte Stand gelesen: keine neue Instanz, keine Eval, keine
            Kulanz, keine freie DEV-Lizenz, kein Telegram (Audit 12/2026).
        :return: None fuer die gebundene Instanz (Antwort wie bisher), sonst
            dict ``{'status': ..., 'until': date|None}`` aus
            ``wb.license.instance``. Siehe DECISIONS.md #80-82.
        """
        self.ensure_one()
        if self.state not in ('active', 'grace', 'trial'):
            return None
        if self.parent_license_id and not self.bound_db_uuid:
            # Freie DEV-Lizenz (nach Umzug): gilt nirgends, bis eine
            # neutralisierte Kopie sie uebernimmt (#93).
            return {'status': 'mismatch', 'until': None}
        if not db_uuid or not self.bound_db_uuid:
            # Ohne Bindung oder Kennung laesst sich nichts vergleichen.
            return None
        if self._matches_binding(domain, db_uuid):
            if self.parent_license_id and not is_neutralized:
                return {'status': 'dev_not_neutralized', 'until': None}
            return None
        if self.parent_license_id or self.state == 'trial':
            # DEV-Lizenz in einer anderen DB als ihrer eigenen: gesperrt.
            # Ebenso ein Test (Trial) in einer Kopie: Eval und Kulanz gibt es
            # nur für bezahlte Lizenzen, sonst verlängerte jede Kopie den
            # Test (DECISIONS.md #94).
            return {'status': 'mismatch', 'until': None}
        return self.env['wb.license.instance']._resolve(
            self, domain, db_uuid, is_neutralized, readonly=readonly)

    # ----------------------------------------
    # DEV-Lizenz: Upgrade und Umzug (DECISIONS.md #91-93)
    # ----------------------------------------

    def _wb_reissue_activation_code(self):
        """Issue a fresh activation code when the activation window expired.

        Only for never-activated keys (state 'issued'). Same mechanism as the
        first issuance in sale.order._wb_issue_license_keys: the code exists
        only in RAM, is stored as bcrypt hash on the key and Fernet-encrypted
        on a new portal ticket; the activation mail carries the portal link,
        never the code. Open tickets with the old code are revoked.
        Idempotent: does nothing while the current window is still open.

        :return: True if a new code was issued.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        if self.state != 'issued' or self.activated_at:
            return False
        if self.activation_expires_at and self.activation_expires_at >= now:
            return False
        # sudo: Hash, Ticket und verschluesselter Code sind nur fuer das System
        # bzw. Lizenz-Manager les- und schreibbar; der Aufruf kommt aus dem
        # Zahlungs-Hook, oft im Kontext eines Buchhaltungsbenutzers.
        gen = self.env['wb.key.generator'].sudo()
        Ticket = self.env['wb.activation.ticket'].sudo()
        grace_days = self.product_id.wb_activation_grace_days or 90

        # Erst alles berechnen, dann schreiben (W4): scheitert die
        # Verschluesselung (z. B. Fernet-Schluessel fehlt), bleiben alter Hash
        # und altes Ticket unveraendert.
        activation_code = gen.generate_activation_code()
        activation_hash = gen.hash_activation_code(activation_code)
        encrypted = gen.encrypt_code(activation_code)
        del activation_code

        Ticket.search([
            ('license_id', '=', self.id),
            ('state', 'in', ('pending', 'awaiting_otp', 'code_revealed')),
        ]).write({'state': 'revoked', 'encrypted_code': False,
                  'current_otp_hash': False})
        self.sudo().write({
            'activation_hash': activation_hash,
            'activation_expires_at': now + timedelta(days=grace_days),
            'notified_activation_7d_at': False,
            'notified_activation_30d_at': False,
        })
        Ticket.create({
            'license_id': self.id,
            'email': self.partner_id.email or '',
            'encrypted_code': encrypted,
        })
        self.env['wb.license.event'].log_event(self, 'activation_code_reissued')
        self._send_template('wb_subscription.mail_template_activation_instructions')
        _logger.info(
            "[wb_subscription] Neuer Aktivierungscode fuer Lizenz-ID %s (Fenster bis %s).",
            self.id, self.activation_expires_at)
        return True

    def _dev_order_line(self):
        """Die DEV-Zeile im Abo dieser DEV-Lizenz."""
        self.ensure_one()
        return self.sale_order_id.order_line.filtered(
            lambda l: l.product_id.product_tmpl_id.wb_dev_of_tmpl_id
            == self.product_id.product_tmpl_id and l.product_uom_qty > 0)[:1]

    def action_upgrade_to_production(self):
        """Legt ein Upsell-Angebot DEV -> Produktiv auf das DEV-Abo an.

        Odoos Upsell (sale_subscription) rechnet beide Zeilen anteilig bis zur
        naechsten Abo-Rechnung: +1 Produktivprodukt, -1 DEV-Produkt. Der Kunde
        zahlt so nur die Differenz, das Abo und sein Enddatum bleiben. Nach
        Zahlungseingang wandelt ``_convert_to_production`` die Lizenz um.
        """
        self.ensure_one()
        if not self.parent_license_id or self.converted_to_license_id:
            raise UserError(_("Nur eine nicht umgewandelte DEV-Lizenz kann ein Upgrade bekommen."))
        if self.state not in ('active', 'grace') or not self.bound_db_uuid:
            raise UserError(_("Die DEV-Lizenz muss aktiv und an eine Datenbank gebunden sein."))
        order = self.sale_order_id
        dev_line = self._dev_order_line()
        if not order or not dev_line or 'subscription_state' not in order._fields:
            raise UserError(_("Die DEV-Lizenz hat kein Abo mit DEV-Zeile."))
        # Vor dem Anlegen pruefen: Odoo uebernimmt nur vorab abgerechnete,
        # wiederkehrende Zeilen in den Upsell. Ohne Gutschriftzeile zahlte der
        # Kunde den vollen Produktivpreis statt der Differenz.
        if not dev_line.recurring_invoice or dev_line._is_postpaid_line():
            raise UserError(_(
                "Das Abo %(abo)s liefert keine DEV-Zeile für den Upsell. Das "
                "DEV-Produkt muss wiederkehrend sein und nach Bestellung "
                "abgerechnet werden (nicht nach Lieferung).", abo=order.name))
        upsell = order._create_renew_upsell_order(
            '7_upsell', _("Upgrade der DEV-Lizenz %s auf Produktiv.", self.name))
        upsell_dev = upsell.order_line.filtered(lambda l: l.parent_line_id == dev_line)
        if not upsell_dev:
            # Sicherheitsnetz, falls Odoo die Zeile aus anderem Grund weglaesst
            raise UserError(_(
                "Das Abo %(abo)s liefert keine DEV-Zeile für den Upsell.", abo=order.name))
        upsell_dev.product_uom_qty = -1
        upsell.write({
            'wb_upgrade_license_id': self.id,
            'order_line': [(0, 0, {
                'product_id': self.product_id.id,
                'product_uom_qty': 1,
            })],
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'sale.order',
            'res_id': upsell.id,
            'view_mode': 'form',
        }

    def _convert_to_production(self, order):
        """Macht aus der DEV-Lizenz die Produktivlizenz ihrer DB.

        Neuer Key unter dem Produktivprodukt, gleiche Bindung und gleiches
        Enddatum, verknuepft mit dem Abo. Die DEV-Lizenz wird storniert und
        bekommt den Verweis "Umgewandelt in". Ein Aktivierungscode ist nicht
        noetig, die DB ist bereits gebunden.
        """
        self.ensure_one()
        if self.converted_to_license_id:
            return self.converted_to_license_id
        gen = self.env['wb.key.generator'].sudo()
        now = fields.Datetime.now()
        prod = self.sudo().create([{
            'product_id': self.product_id.id,
            'partner_id': self.partner_id.id,
            'company_id': self.company_id.id,
            'sale_order_id': order.subscription_id.id or order.id,
            'state': 'active',
            'bound_domain': self.bound_domain,
            'bound_db_uuid': self.bound_db_uuid,
            'activated_fingerprint': gen.compute_fingerprint(
                self.bound_domain or '', self.bound_db_uuid),
            # nicht nach valid_to: Upgrade-Zahlung kann nach Periodenende kommen (W1)
            'valid_from': min(filter(None, [fields.Date.context_today(self), self.valid_to])),
            'valid_to': self.valid_to,
            'activated_at': now,
            'activation_hash_method': 'upgrade',
        }])
        self.sudo().write({
            'state': 'cancelled',
            'converted_to_license_id': prod.id,
            'converted_at': now,
        })
        self.env['wb.license.event'].log_event(
            self, 'dev_license_converted',
            domain=self.bound_domain, db_uuid=self.bound_db_uuid,
            details={'production_license': prod.name, 'order': order.name},
        )
        prod._send_telegram(
            "⬆️ DEV-Lizenz (Lizenz-ID {dev}) in diese Lizenz umgewandelt.",
            dev=self.id)
        return prod

    def _release_dev_licenses(self, db_uuid):
        """Gibt DEV-Lizenzen frei, deren DB die neue Produktiv-DB wird.

        Aufgerufen bei genehmigter Migration. Die DEV-Lizenz behaelt ihre
        Restlaufzeit, verliert aber die Bindung; die naechste neutralisierte
        Kopie uebernimmt sie (#93).
        """
        self.ensure_one()
        devs = self.sudo().search([
            ('parent_license_id', '=', self.id),
            ('bound_db_uuid', '=', db_uuid),
            ('state', 'in', ('active', 'grace')),
        ])
        for dev in devs:
            self.env['wb.license.event'].log_event(
                dev, 'dev_license_released',
                domain=dev.bound_domain, db_uuid=dev.bound_db_uuid,
                details={'reason': 'migration'},
            )
        devs.write({'bound_db_uuid': False, 'bound_domain': False})
        self.env['wb.license.instance'].sudo().search([
            ('dev_license_id', 'in', devs.ids),
        ]).write({'dev_license_id': False})
        return devs

    def _log_instance_event(self, event_type, instance, details=None):
        self.ensure_one()
        payload = {'status': instance.status or '', 'neutralized': instance.is_neutralized}
        payload.update(details or {})
        self.env['wb.license.event'].log_event(
            self, event_type,
            domain=instance.domain, db_uuid=instance.db_uuid,
            details=payload,
        )

    # ----------------------------------------
    # Notification-Helfer
    # ----------------------------------------

    def _send_template(self, template_xmlid, attachments=None, force_send=False):
        """Versendet ein mail.template und protokolliert es in wb.notification.log.

        :param template_xmlid: XML-ID, z.B. 'wb_subscription.mail_template_grace_started'
        :param attachments: Liste von ir.attachment-IDs zum Anhängen
        :param force_send: Wenn True wird sofort versendet (sync), sonst Queue
        :return: mail.mail Record oder False bei Fehler
        """
        self.ensure_one()
        template = self.env.ref(template_xmlid, raise_if_not_found=False)
        if not template:
            _logger.warning("[wb_subscription] mail.template %s nicht gefunden — skip", template_xmlid)
            return False

        log = self.env['wb.notification.log'].sudo().create({
            'name': template.name,
            'channel': 'email',
            'state': 'pending',
            'template_xmlid': template_xmlid,
            'recipient': self.partner_id.email or '',
            'subject': '',
            'license_id': self.id,
            'partner_id': self.partner_id.id,
        })
        try:
            email_values = {}
            if attachments:
                email_values['attachment_ids'] = [(6, 0, attachments)]
            mail_id = template.with_context(lang=self.partner_id.lang).send_mail(
                self.id, force_send=force_send, email_values=email_values or None,
            )
            log.write({
                'state': 'sent' if force_send else 'pending',
                'sent_at': fields.Datetime.now() if force_send else False,
                'subject': template.subject or '',
            })
            return self.env['mail.mail'].browse(mail_id)
        except Exception as e:
            _logger.exception("[wb_subscription] Mail-Send für %s fehlgeschlagen: %s",
                              template_xmlid, e)
            log.mark_failed(str(e))
            return False

    def _send_telegram(self, message_template, **format_kwargs):
        """Sendet Telegram-Alert an Tobias und protokolliert.

        Telegram ist ein Dienst ausserhalb der EU: die Nachricht traegt weder
        Namen, E-Mail-Adressen, Domains noch den Lizenzschluessel. Angehaengt
        werden Produktcode, Lizenz-ID und der Link auf den Datensatz; alles
        Weitere zeigt Odoo nach dem Login.

        Setzt voraus dass ir.config_parameter wb_subscription.telegram_token
        und .telegram_chat_id konfiguriert sind. Wenn nicht: silent skip
        (kein Fehler, nur Log-Warning).
        """
        self.ensure_one()
        # Telegram rendert parse_mode=HTML: Werte escapen, die Vorlage selbst
        # bleibt unveraendert.
        message = message_template.format(**{
            name: html.escape(str(value), quote=False)
            for name, value in format_kwargs.items()
        }) + self._wb_telegram_reference()
        notifier = self.env['wb.telegram.notifier']
        log = self.env['wb.notification.log'].sudo().create({
            'name': 'Telegram-Alert',
            'channel': 'telegram',
            'state': 'pending',
            'recipient': 'tobias',
            'license_id': self.id,
            'partner_id': self.partner_id.id,
            'body_preview': message[:500],
        })
        try:
            sent = notifier.send_message(message)
            if sent:
                log.mark_sent()
            else:
                log.mark_failed("Telegram nicht konfiguriert — Skip")
        except Exception as e:
            _logger.exception("[wb_subscription] Telegram-Send fehlgeschlagen: %s", e)
            log.mark_failed(str(e))

    def _wb_telegram_reference(self):
        """Footer for Telegram alerts: product code, license ID, record link."""
        self.ensure_one()
        base_url = (self.env['ir.config_parameter'].sudo().get_param(
            'web.base.url') or '').rstrip('/')
        code = self.product_id.product_tmpl_id.wb_technical_code or '-'
        footer = "\n%s · Lizenz-ID %s" % (html.escape(code, quote=False), self.id)
        if not base_url:
            # Ein relativer Pfad waere in Telegram kein Link.
            _logger.warning(
                "[wb_subscription] web.base.url fehlt, Telegram-Alert ohne Link.")
            return footer
        return footer + "\n%s/odoo/wb.license.key/%s" % (
            html.escape(base_url, quote=False), self.id)

    # ----------------------------------------
    # Action-Hook-Erweiterungen (Mail-Notifications)
    # ----------------------------------------

    def _on_state_active(self):
        """Reset alle 'notified'-Felder, wenn Lizenz wieder aktiv ist."""
        self.write({
            'notified_renewal_60d_at': False,
            'notified_renewal_30d_at': False,
            'notified_grace_started_at': False,
            'notified_expired_at': False,
        })

    def _on_state_grace(self):
        """Mail + Telegram bei Übergang in Grace, wenn noch nicht gesendet."""
        for rec in self:
            if rec.notified_grace_started_at:
                continue
            rec._send_template('wb_subscription.mail_template_grace_started')
            rec._send_telegram("🟡 Lizenz in Grace, Rechnung überfällig.")
            rec.notified_grace_started_at = fields.Datetime.now()

    def _on_state_expired(self):
        for rec in self:
            if rec.notified_expired_at:
                continue
            rec._send_template('wb_subscription.mail_template_license_expired')
            rec._send_telegram("🔴 Lizenz abgelaufen (expired).")
            rec.notified_expired_at = fields.Datetime.now()

    # ----------------------------------------
    # Cron-Methoden
    # ----------------------------------------

    def _wb_running_subscription(self):
        """Return the running Odoo subscription of this key, else empty."""
        self.ensure_one()
        # sudo: Abo und Rechnungen fuer den Zustands-Cron und die Erinnerungen
        # lesen, unabhaengig von Verkaufsrechten
        order = self.sale_order_id.sudo()
        if not order or 'subscription_state' not in order._fields:
            return order.browse()
        if order.subscription_state == '7_upsell':
            order = order.subscription_id
        # Verlaengert/Plan gewechselt (#107): dem Nachfolger folgen, falls die
        # Schluessel (noch) am alten Auftrag haengen
        if order:
            order = order._wb_current_renewal()
        if order.is_subscription and order.subscription_state in ('3_progress', '4_paused'):
            return order
        return order.browse()

    def _wb_abo_zahlfrist(self, subscription):
        """Last day the key stays active after its paid period (#105).

        Earliest due date of an unpaid posted invoice of the subscription for
        a later period, plus the grace days. Without such an invoice (not yet
        invoiced) ``valid_to`` counts as due date.
        """
        self.ensure_one()
        kulanz = self.env['wb.license.event']._retention_days(
            'wb_subscription.abo_kulanz_tage', ABO_KULANZ_TAGE)
        lines = self.env['account.move.line'].sudo().search([
            ('subscription_id', '=', subscription.id),
            ('move_id.move_type', '=', 'out_invoice'),
            ('move_id.state', '=', 'posted'),
            ('deferred_end_date', '>', self.valid_to),
        ])
        # Offen = gebucht, nicht bezahlt/gutgeschrieben, Restbetrag > 0
        offen = lines.move_id.filtered(
            lambda m: m.payment_state not in ('paid', 'in_payment', 'reversed')
            and not m.currency_id.is_zero(m.amount_residual))
        faellig = [m.invoice_date_due or m.invoice_date for m in offen if m.invoice_date_due or m.invoice_date]
        stichtag = min(faellig) if faellig else self.valid_to
        return stichtag + timedelta(days=kulanz)

    def _wb_abo_zahlfrist_laeuft(self, today):
        self.ensure_one()
        sub = self._wb_running_subscription()
        return bool(sub) and today <= self._wb_abo_zahlfrist(sub)

    def _wb_partner_has_overdue(self):
        """True, wenn der Kunde laut Mahnwesen überfällige Rechnungen hat.

        Beide Mahnstatus mit Überfälligkeit zählen: 'with_overdue_invoices'
        (nächste Mahnung noch nicht fällig) und 'in_need_of_action' (Mahnung
        jetzt fällig, der dringendere Fall). Bis 19.0.2.18.4 zählte nur der
        erste, die Lizenz blieb im dringenderen Fall aktiv.

        Gelesen wird am Handelspartner: Das Mahnwesen bucht offene Posten
        auf die Firma, ein Ansprechpartner hat selbst keine. Bis 19.0.2.18.5
        blieb eine Lizenz an einem Ansprechpartner deshalb immer aktiv.
        """
        self.ensure_one()
        status = self.partner_id.commercial_partner_id.followup_status
        return status in ('in_need_of_action', 'with_overdue_invoices')

    @api.model
    def _cron_update_states(self):
        """Täglicher State-Übergang basierend auf Datum + followup_status.

        Lizenzen werden:
        - 'active' → 'grace': wenn der Kunde überfällige Rechnungen hat
          (_wb_partner_has_overdue)
        - 'grace' → 'active': wenn nichts mehr überfällig ist
        - 'grace' → 'expired': wenn grace_until überschritten
        - 'trial' → 'expired': wenn valid_to überschritten

        Abo-Schlüssel (#105): Ist die Periode vorbei, das Abo aber laufend,
        bleibt der Schlüssel 'active', bis die offene Abo-Rechnung der neuen
        Periode mehr als ``wb_subscription.abo_kulanz_tage`` (Standard 14)
        Tage über ihr Zahlungsziel unbezahlt ist. Erst danach gelten die
        Regeln oben. ``valid_to`` bleibt das Ende der bezahlten Periode; der
        Client wertet bei 'active' das Datum nicht aus.
        """
        today = fields.Date.today()
        candidates = self.search([
            ('state', 'in', ['active', 'grace', 'trial']),
        ])
        for rec in candidates:
            old_state = rec.state
            new_state = old_state
            overdue = rec._wb_partner_has_overdue()

            if rec.state == 'trial':
                if rec.valid_to and rec.valid_to < today:
                    new_state = 'expired'
            elif rec.state == 'active':
                if (rec.valid_to and rec.valid_to < today
                        and rec._wb_abo_zahlfrist_laeuft(today)):
                    # Abo laeuft, Rechnung der neuen Periode noch in der
                    # Zahlfrist + Kulanz: bleibt aktiv, keine Mails (#105)
                    continue
                if overdue:
                    new_state = 'grace'
                elif rec.valid_to and rec.valid_to < today:
                    new_state = 'expired'
            elif rec.state == 'grace':
                if not overdue:
                    new_state = 'active'
                elif rec.grace_until and rec.grace_until < today:
                    new_state = 'expired'

            if new_state != old_state:
                rec.state = new_state
                if new_state == 'active':
                    rec._on_state_active()
                elif new_state == 'grace':
                    rec._on_state_grace()
                elif new_state == 'expired':
                    rec._on_state_expired()
                    if old_state == 'trial':
                        self.env['wb.license.event'].log_event(rec, 'trial_expired')

    @api.model
    def _cron_send_activation_reminders(self):
        """Tägliche Reminder für nicht aktivierte Keys (state='issued')."""
        now = fields.Datetime.now()
        candidates = self.search([('state', '=', 'issued')])

        for rec in candidates:
            if not rec.create_date:
                continue
            # Ab Beginn des aktuellen Aktivierungsfensters zaehlen: Nach einem
            # neuen Code (_wb_reissue_activation_code) beginnen die Erinnerungen
            # von vorn, statt sofort "30 Tage offen" zu melden.
            start = rec.create_date
            if rec.activation_expires_at:
                grace_days = rec.product_id.wb_activation_grace_days or 90
                start = max(start, rec.activation_expires_at - timedelta(days=grace_days))
            age = now - start

            if age >= timedelta(days=30) and not rec.notified_activation_30d_at:
                rec._send_template('wb_subscription.mail_template_activation_reminder_30d')
                rec._send_telegram("⚠️ Aktivierung seit 30 Tagen offen.")
                rec.notified_activation_30d_at = now
            elif age >= timedelta(days=7) and not rec.notified_activation_7d_at:
                rec._send_template('wb_subscription.mail_template_activation_reminder_7d')
                rec.notified_activation_7d_at = now

    @api.model
    def _cron_send_trial_reminders(self):
        """Trial-Reminder am Tag 5 (2 Tage vor Ablauf).

        Idempotent über notified_activation_7d_at — wird bei Trials
        zweckentfremdet als Trial-Reminder-Marker (Trials haben keine
        7d-Activation-Logik, also ist das Feld frei).
        """
        today = fields.Date.today()
        trials = self.search([
            ('state', '=', 'trial'),
            ('valid_to', '!=', False),
        ])
        for rec in trials:
            days_left = (rec.valid_to - today).days
            if 1 <= days_left <= 2 and not rec.notified_activation_7d_at:
                rec._send_template('wb_subscription.mail_template_trial_ending_soon')
                rec.notified_activation_7d_at = fields.Datetime.now()
            elif days_left < 1 and rec.state == 'trial':
                rec._send_template('wb_subscription.mail_template_trial_expired')

    @api.model
    def _cron_send_renewal_reminders(self):
        """Renewal-Reminder 60 und 30 Tage vor valid_to."""
        today = fields.Date.today()
        candidates = self.search([
            ('state', 'in', ['active', 'grace']),
        ])
        for rec in candidates:
            if not rec.valid_to:
                continue
            if rec._wb_running_subscription():
                # Laufendes Abo verlaengert sich selbst, keine Erinnerung (#105)
                continue
            days_until = (rec.valid_to - today).days

            if days_until <= 30 and days_until > 0 and not rec.notified_renewal_30d_at:
                rec._send_template('wb_subscription.mail_template_renewal_reminder_30d')
                rec.notified_renewal_30d_at = fields.Datetime.now()
            elif days_until <= 60 and days_until > 30 and not rec.notified_renewal_60d_at:
                rec._send_template('wb_subscription.mail_template_renewal_reminder_60d')
                rec.notified_renewal_60d_at = fields.Datetime.now()
