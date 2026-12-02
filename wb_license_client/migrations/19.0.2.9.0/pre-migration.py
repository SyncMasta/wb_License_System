"""Doppelte Cache-Einträge je (Produkt-Code, Firma) entfernen.

Bis 19.0.2.8.0 stand die Eindeutigkeit in ``_sql_constraints``, das Odoo 19 nicht
mehr anlegt. Bevor ``models.Constraint`` sie jetzt anlegt, bleibt je Paar nur der
neueste Eintrag (höchste ID). ``wb.license.info`` ist ein Cache des Lizenzservers,
der nächste Ping füllt ihn wieder.
"""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute("""
        DELETE FROM wb_license_info alt
         USING wb_license_info neu
         WHERE alt.product_code = neu.product_code
           AND alt.company_id = neu.company_id
           AND alt.id < neu.id
    """)
    if cr.rowcount:
        _logger.warning(
            "[wb_license_client] %s doppelte Lizenz-Cache-Einträge entfernt.", cr.rowcount)
