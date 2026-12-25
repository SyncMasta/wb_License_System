"""20.0.2.18.5: Altdaten der Binary-Felder nach dem Upgrade auf Odoo 20 prüfen.

Odoo 19 schrieb bcrypt-Hashes und Fernet-Tokens als Rohbytes in die Spalten,
Odoo 20 liest sie ebenso. Dekodiert ein Upgrade-Skript die Spalten als
base64, sind Aktivierungscodes, OTPs und API-Secrets unbrauchbar, und
Lizenzen fallen still auf "ohne Secret" zurück. Dieser Schritt zählt Werte
ohne das erwartete Präfix und meldet sie als Fehler. Geloggt werden nur
Anzahlen, nie Werte. Ändert nichts, Rückweg nicht nötig.
"""

import logging

_logger = logging.getLogger(__name__)

# Feste Tabellen- und Spaltennamen, keine Eingaben von außen.
CHECKS = (
    ('wb_license_key', 'activation_hash', b'$2'),
    ('wb_license_key', 'api_secret_enc', b'gAAAA'),
    ('wb_activation_ticket', 'encrypted_code', b'gAAAA'),
    ('wb_activation_ticket', 'current_otp_hash', b'$2'),
)


def migrate(cr, version):
    if not version:
        return
    for table, column, prefix in CHECKS:
        cr.execute(
            f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL"
            f" AND substring({column} from 1 for %s) <> %s",
            (len(prefix), prefix),
        )
        bad = cr.fetchone()[0]
        if bad:
            _logger.error(
                "[wb_subscription] Upgrade 20.0: %s Wert(e) in %s.%s ohne erwartetes "
                "Format. Upgrade-Skript hat die Spalte vermutlich umkodiert.",
                bad, table, column)
        else:
            _logger.info("[wb_subscription] Upgrade 20.0: %s.%s geprüft, in Ordnung.", table, column)
