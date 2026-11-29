ALTER TABLE orders DROP CONSTRAINT orders_status_check,
    ADD CONSTRAINT orders_status_check CHECK (
        status IN ('queued', 'processing', 'preview_completed', 'placed', 'partially_placed', 'needs_review')
    ),
    ADD COLUMN version bigint NOT NULL DEFAULT 0;

CREATE TABLE fulfillment_parts (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    supplier_id bigint NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'preview_completed', 'submitting', 'placed', 'needs_review')
    ),
    crm_order_id text,
    tracking jsonb,
    error_code text,
    plan jsonb NOT NULL,
    UNIQUE (order_id, supplier_id),
    CHECK (status <> 'placed' OR crm_order_id IS NOT NULL)
);

CREATE TABLE webhook_events (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    store_id text NOT NULL REFERENCES stores(id),
    version bigint NOT NULL,
    payload jsonb NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    sent_at timestamptz,
    last_error text,
    UNIQUE (order_id, version)
);
