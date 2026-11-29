CREATE TABLE crm_accounts (
    id text PRIMARY KEY,
    name text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE stores (
    id text PRIMARY KEY,
    name text NOT NULL,
    api_key_hash text NOT NULL UNIQUE,
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE store_accounts (
    store_id text NOT NULL REFERENCES stores(id),
    crm_account_id text NOT NULL REFERENCES crm_accounts(id),
    is_default boolean NOT NULL DEFAULT false,
    PRIMARY KEY (store_id, crm_account_id)
);
CREATE UNIQUE INDEX store_one_default_account ON store_accounts (store_id) WHERE is_default;

CREATE TABLE orders (
    id uuid PRIMARY KEY,
    store_id text NOT NULL,
    crm_account_id text NOT NULL,
    external_order_id text NOT NULL,
    idempotency_key text NOT NULL,
    payload_hash text NOT NULL,
    request_id uuid NOT NULL,
    queue_job_id bigint,
    status text NOT NULL CHECK (status IN ('queued', 'preview_completed', 'needs_review')),
    payload jsonb NOT NULL,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (store_id, crm_account_id) REFERENCES store_accounts(store_id, crm_account_id),
    UNIQUE (store_id, external_order_id),
    UNIQUE (store_id, idempotency_key)
);
CREATE INDEX orders_recent ON orders (created_at DESC, id);

CREATE TABLE order_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    kind text NOT NULL,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX order_events_timeline ON order_events (order_id, id);

CREATE TABLE admin_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor text NOT NULL,
    action text NOT NULL,
    entity_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
