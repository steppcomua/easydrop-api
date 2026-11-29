CREATE TABLE crm_order_rows (
    crm_account_id text NOT NULL REFERENCES crm_accounts(id),
    crm_order_id text NOT NULL,
    part_id uuid NOT NULL REFERENCES fulfillment_parts(id) ON DELETE CASCADE,
    model_name text,
    size text,
    quantity integer NOT NULL DEFAULT 1 CHECK (quantity > 0),
    crm_status text CHECK (crm_status IN ('new', 'accepted', 'returned', 'declined')),
    delivery_status text,
    delivery_status_raw text,
    tracking_number text CHECK (tracking_number ~ '^[0-9]{14}$'),
    last_seen_at timestamptz,
    PRIMARY KEY (crm_account_id, crm_order_id)
);

CREATE INDEX crm_order_rows_part ON crm_order_rows (part_id, crm_order_id);

INSERT INTO crm_order_rows (crm_account_id, crm_order_id, part_id, tracking_number)
SELECT o.crm_account_id, p.crm_order_id, p.id,
       CASE WHEN p.tracking->>'tracking_number' ~ '^[0-9]{14}$' THEN p.tracking->>'tracking_number' END
FROM fulfillment_parts p JOIN orders o ON o.id = p.order_id
WHERE p.crm_order_id IS NOT NULL;

ALTER TABLE fulfillment_parts DROP COLUMN crm_order_id, DROP COLUMN tracking;

CREATE TABLE crm_sync_checkpoints (
    crm_account_id text PRIMARY KEY REFERENCES crm_accounts(id) ON DELETE CASCADE,
    tracking_marker text,
    first_pages_hash text NOT NULL,
    last_full_scan_at timestamptz
);
