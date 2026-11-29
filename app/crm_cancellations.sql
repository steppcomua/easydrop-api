ALTER TABLE orders DROP CONSTRAINT orders_status_check,
    ADD CONSTRAINT orders_status_check CHECK (status IN (
        'queued', 'processing', 'preview_completed', 'placed', 'partially_placed', 'needs_review',
        'partially_cancelled', 'cancelled'
    ));

ALTER TABLE fulfillment_parts DROP CONSTRAINT fulfillment_parts_status_check,
    ADD CONSTRAINT fulfillment_parts_status_check CHECK (status IN (
        'pending', 'preview_completed', 'submitting', 'placed', 'needs_review', 'partially_cancelled', 'cancelled'
    ));

ALTER TABLE crm_order_rows DROP CONSTRAINT crm_order_rows_crm_status_check,
    ADD CONSTRAINT crm_order_rows_crm_status_check CHECK (
        crm_status IN ('new', 'accepted', 'returned', 'declined', 'cancelled')
    ),
    ADD COLUMN missing_since timestamptz;
