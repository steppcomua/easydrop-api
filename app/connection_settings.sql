ALTER TABLE stores ADD COLUMN webhook_url text, ADD COLUMN webhook_secret bytea;
ALTER TABLE crm_accounts ADD COLUMN proxy_url text, ADD COLUMN proxy_username text, ADD COLUMN proxy_password bytea;
