"""Audit-Log für alle lizenz-relevanten Events.

Wichtig: Der Audit-Log ist immutable — einmal geschrieben, wird er
nicht mehr geändert. Deshalb kein Write-Zugriff für User, selbst
Manager darf nur lesen und (zur Not) löschen.
"""

import json
import logging

from odoo import _, api, fields, models

from ._redact import redact_secrets

_logger = logging.getLogger(__name__)


EVENT_TYPES = [
    ('key_generated', 'Key generiert'),
    ('key_generated_manual', 'Key manuell erzeugt (Assistent)'),
    ('activation_code_reissued', 'Neuer Aktivierungscode (Fenster abgelaufen)'),
    ('activation', 'Erstaktivierung erfolgreich'),
    ('activation_failed', 'Aktivierung fehlgeschlagen'),
    ('ticket_viewed', 'Ticket-Link geöffnet'),
    ('ticket_ip_mismatch', 'Ticket-IP-Mismatch'),
    ('otp_sent', 'Email-OTP versendet'),
    ('otp_send_failed', 'Email-OTP-Versand fehlgeschlagen'),
    ('otp_verified', 'OTP korrekt eingegeben'),
    ('otp_failed', 'OTP falsch'),
    ('code_revealed', 'Code im Portal angezeigt'),
    ('ping', 'Ping vom Client'),
    ('renewal', 'Jahres-Verlängerung'),
    ('trial_started', 'Trial gestartet'),
    ('trial_converted', 'Trial zu Paid konvertiert'),
    ('trial_expired', 'Trial abgelaufen'),
    ('grace_started', 'Grace-Period gestartet'),
    ('grace_ended', 'Grace-Period beendet'),
    ('migration_requested', 'Migration angefragt'),
    ('migration_approved', 'Migration genehmigt'),
    ('migration_rejected', 'Migration abgelehnt'),
    ('revoked', 'Lizenz gesperrt'),
    ('reactivated', 'Lizenz reaktiviert'),
    ('certificate_generated', 'Zertifikat erzeugt'),
    ('lead_received', 'Lead/Verkaufschance vom Kunden eingegangen'),
    ('eula_accepted', 'EULA beim Activate bestätigt'),
    ('terms_accepted', 'AGB beim Activate bestätigt'),
    ('privacy_accepted', 'Datenschutzhinweis beim Activate bestätigt'),
    ('refund_waiver_confirmed', 'Verzicht auf Gutschrift bestätigt'),
    ('newsletter_optin_requested', 'Newsletter angefragt (Bestätigungsmail versendet)'),
    ('newsletter_optin', 'Newsletter-Anmeldung bestätigt (Double-Opt-In)'),
    ('newsletter_optin_failed', 'Newsletter-Opt-In fehlgeschlagen (Liste fehlt o.ä.)'),
    ('download', 'Modul-Tarball aus Kunden-Portal heruntergeladen'),
    ('auto_bind_armed', 'Auto-Bind armiert (Vertrieb)'),
    ('auto_bind_disarmed', 'Auto-Bind manuell zurueckgesetzt'),
    ('auto_bind_expired', 'Auto-Bind abgelaufen (Cron-Disarm)'),
    ('auto_bind_resolved', 'Auto-Bind via Lookup gebunden'),
    ('auto_bind_lookup_failed', 'Auto-Bind Lookup-Versuch ohne Match'),
    ('nfr_issued', 'NFR-Lizenz ausgestellt'),
    ('api_secret_issued', 'API-Secret erzeugt/rotiert'),
    ('api_secret_revoked', 'API-Secret entzogen'),
    ('signature_failed', 'HMAC-Signatur ungültig oder abgelaufen'),
    ('instance_eval_started', 'Eval für Test-DB gestartet'),
    ('instance_mismatch', 'Fremde, nicht neutralisierte Instanz'),
    ('dev_license_issued', 'DEV-Lizenz ausgestellt'),
    ('dev_license_claimed', 'Freie DEV-Lizenz übernommen'),
    ('dev_license_released', 'DEV-Lizenz freigegeben (Umzug)'),
    ('dev_license_converted', 'DEV-Lizenz in Produktivlizenz umgewandelt'),
]


class WbLicenseEvent(models.Model):
    _name = 'wb.license.event'
    _description = 'Lizenz-Event (Audit-Log)'
    _order = 'timestamp desc, id desc'
    _rec_name = 'event_type'

    license_id = fields.Many2one(
        'wb.license.key',
        string='Lizenz',
        ondelete='cascade',
        index=True,
    )
    event_type = fields.Selection(EVENT_TYPES, required=True, index=True)
    timestamp = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    ip_address = fields.Char()
    user_agent = fields.Char()
    domain = fields.Char()
    db_uuid = fields.Char()
    details = fields.Text(
        help="Zusätzliche Event-Details als JSON-Text.",
    )
    created_by_id = fields.Many2one('res.users', string='Ausgelöst durch')

    # ----------------------------------------
    # Aufbewahrung (DSGVO Art. 5 Abs. 1 lit. e)
    # ----------------------------------------

    # Fristen aus docs/guides/security.md. Ueber ir.config_parameter
    # uebersteuerbar, damit sie ohne Code-Aenderung nachgezogen werden koennen.
    RETENTION_PII_DAYS_DEFAULT = 90
    RETENTION_PING_DAYS_DEFAULT = 400
    RETENTION_NEWSLETTER_OPTIN_DAYS_DEFAULT = 30
    RETENTION_NOTIFICATION_LOG_DAYS_DEFAULT = 400

    @api.model
    def _retention_days(self, param, default):
        raw = self.env['ir.config_parameter'].sudo().get_param(param)
        # get_param liefert bei fehlendem Parameter False, nicht None. int(False)
        # ist 0 und wirft nicht — ohne diese Abfrage waere der Default nie
        # gegriffen und die Retention still abgeschaltet gewesen.
        if raw in (False, None, ''):
            return default
        try:
            wert = int(raw)
        except (TypeError, ValueError):
            return default
        # 0 oder negativ schaltet die jeweilige Stufe ab, statt alles sofort
        # zu loeschen — ein Tippfehler in der Konfiguration darf kein
        # Massenloeschen ausloesen.
        return wert if wert > 0 else 0

    @api.model
    def _cron_apply_retention(self):
        """Drei Stufen, bewusst getrennt.

        1. Nach 90 Tagen werden IP und User-Agent genullt. Das Event selbst
           bleibt: es traegt den Nachweis, dass etwas passiert ist, und den
           braucht man auch nach Jahren noch (Aktivierung, Sperrung, NFR).
        2. Unbestaetigte Newsletter-Anfragen (Double-Opt-In, #100) werden nach
           30 Tagen geloescht (Adresse und Zeitpunkt am Schluessel, Events).
        3. Nach 400 Tagen werden reine ``ping``-Events geloescht. Sie sind die
           Masse (rund vier pro Mandant und Tag) und haben nach Ablauf keinen
           Aussagewert mehr. Alle anderen Event-Typen bleiben erhalten.
        4. Nach 400 Tagen werden Eintraege im Versandprotokoll
           ``wb.notification.log`` geloescht (Empfaenger, Betreff, Vorschau,
           Fehlertext). Danach ist nicht mehr belegbar, dass eine Mitteilung
           verschickt wurde. Reicht das nicht, Frist per Parameter erhoehen.

        Laeuft komplett in try/except: ein Cron, der wirft, wird von Odoo nach
        fuenf Fehlversuchen deaktiviert — dann waechst die Tabelle still
        weiter, und genau das soll dieser Cron ja verhindern.
        """
        # Vor rohem SQL zwingend flushen: der ORM haelt Schreibvorgaenge
        # zurueck, und eine direkte Query sieht sie sonst nicht. Ohne das
        # trifft der erste Lauf nach frischen Events ins Leere.
        self.env.flush_all()

        pii_tage = self._retention_days(
            'wb_subscription.retention_event_pii_days',
            self.RETENTION_PII_DAYS_DEFAULT)
        ping_tage = self._retention_days(
            'wb_subscription.retention_event_ping_days',
            self.RETENTION_PING_DAYS_DEFAULT)

        if pii_tage:
            try:
                self.env.cr.execute(
                    "UPDATE wb_license_event "
                    "SET ip_address = NULL, user_agent = NULL "
                    "WHERE timestamp < (NOW() - (%s * INTERVAL '1 day')) "
                    "AND (ip_address IS NOT NULL OR user_agent IS NOT NULL)",
                    (pii_tage,),
                )
                _logger.info(
                    "[wb_subscription] Event-Retention: %d Eintraege "
                    "anonymisiert (aelter als %d Tage)",
                    self.env.cr.rowcount, pii_tage,
                )
            except Exception as exc:
                _logger.exception(
                    "[wb_subscription] Event-Anonymisierung fehlgeschlagen, "
                    "naechster Lauf versucht es erneut: %s", exc)

        optin_tage = self._retention_days(
            'wb_subscription.retention_newsletter_optin_days',
            self.RETENTION_NEWSLETTER_OPTIN_DAYS_DEFAULT)
        if optin_tage:
            try:
                with self.env.cr.savepoint():
                    anzahl = self.env['wb.license.key']._wb_newsletter_optin_retention(optin_tage)
                _logger.info(
                    "[wb_subscription] Retention: %d unbestaetigte Newsletter-"
                    "Anfragen geloescht (aelter als %d Tage)", anzahl, optin_tage)
            except Exception as exc:
                _logger.exception(
                    "[wb_subscription] Loeschen unbestaetigter Newsletter-Anfragen "
                    "fehlgeschlagen, naechster Lauf versucht es erneut: %s", exc)

        if ping_tage:
            try:
                self.env.cr.execute(
                    "DELETE FROM wb_license_event "
                    "WHERE event_type = 'ping' "
                    "AND timestamp < (NOW() - (%s * INTERVAL '1 day'))",
                    (ping_tage,),
                )
                _logger.info(
                    "[wb_subscription] Event-Retention: %d Ping-Events "
                    "geloescht (aelter als %d Tage)",
                    self.env.cr.rowcount, ping_tage,
                )
            except Exception as exc:
                _logger.exception(
                    "[wb_subscription] Ping-Loeschung fehlgeschlagen, "
                    "naechster Lauf versucht es erneut: %s", exc)

        protokoll_tage = self._retention_days(
            'wb_subscription.retention_notification_log_days',
            self.RETENTION_NOTIFICATION_LOG_DAYS_DEFAULT)
        if protokoll_tage:
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        "DELETE FROM wb_notification_log "
                        "WHERE create_date < (NOW() - (%s * INTERVAL '1 day'))",
                        (protokoll_tage,),
                    )
                    anzahl = self.env.cr.rowcount
                self.env['wb.notification.log'].invalidate_model()
                _logger.info(
                    "[wb_subscription] Retention: %d Versandprotokoll-Eintraege "
                    "geloescht (aelter als %d Tage)", anzahl, protokoll_tage)
            except Exception as exc:
                _logger.exception(
                    "[wb_subscription] Loeschen des Versandprotokolls "
                    "fehlgeschlagen, naechster Lauf versucht es erneut: %s", exc)

    @api.private
    @api.model
    def log_event(self, license, event_type, **kwargs):
        """Komfort-Methode um Events zu loggen.

        Klartext-Codes oder andere Secrets dürfen hier NICHT landen —
        das Audit-Log ist eher öffentlich als geheim.

        Args:
            license: wb.license.key Record oder False (für orphaned Events)
            event_type: einer der EVENT_TYPES
            **kwargs: ip_address, user_agent, domain, db_uuid, details (dict)
        """
        details = kwargs.pop('details', None)
        if details and not isinstance(details, str):
            details = json.dumps(details, default=str, ensure_ascii=False)
        # Sprint 2 / B-M1: details können versehentlich Secret-Patterns
        # enthalten (z.B. wenn ein activation_code in einem Fehler-Payload
        # landet). Vor dem Persist redacten — Audit-Log ist immutable.
        details = redact_secrets(details)
        vals = {
            'license_id': license.id if license else False,
            'event_type': event_type,
            'ip_address': kwargs.get('ip_address'),
            'user_agent': kwargs.get('user_agent'),
            'domain': kwargs.get('domain'),
            'db_uuid': kwargs.get('db_uuid'),
            'details': details,
            'created_by_id': self.env.uid if self.env.uid else False,
        }
        return self.sudo().create(vals)

    def write(self, vals):
        """Verbiete Änderungen an bereits angelegten Events (außer für technical_flag)."""
        if self.env.su:
            return super().write(vals)
        raise models.AccessError(_(
            "Events im Audit-Log können nicht geändert werden."
        ))
