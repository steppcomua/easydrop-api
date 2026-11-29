ALTER TABLE crm_accounts
    ADD COLUMN crm_username text,
    ADD COLUMN crm_password bytea,
    ADD CONSTRAINT crm_credentials_pair CHECK ((crm_username IS NULL) = (crm_password IS NULL));
