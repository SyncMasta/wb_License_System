-- Testkopien (odoo neutralize): keine Telegram-Meldungen aus der Kopie an den
-- Produktiv-Chat. Ohne Token/Chat-ID gilt der Notifier als nicht konfiguriert.
DELETE FROM ir_config_parameter
 WHERE key IN ('wb_subscription.telegram_token', 'wb_subscription.telegram_chat_id');
