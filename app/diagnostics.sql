CREATE TABLE integration_logs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    source text NOT NULL CHECK (source IN ('api', 'admin', 'worker')),
    level text NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    kind text NOT NULL,
    request_id uuid,
    order_id uuid REFERENCES orders(id) ON DELETE SET NULL,
    store_id text,
    crm_account_id text,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX integration_logs_time ON integration_logs (created_at DESC);
CREATE INDEX integration_logs_order ON integration_logs (order_id, created_at DESC);

CREATE VIEW diagnostic_events AS
    SELECT 'http:' || l.id AS event_id, l.created_at, l.source, l.level, l.kind,
           l.request_id, l.order_id, l.store_id, l.crm_account_id, o.external_order_id,
           o.queue_job_id, l.detail
      FROM integration_logs l LEFT JOIN orders o ON o.id = l.order_id
    UNION ALL
    SELECT 'order:' || e.id, e.created_at, CASE WHEN e.kind = 'order_accepted' THEN 'api' ELSE 'worker' END,
           CASE WHEN e.kind = 'needs_review' THEN 'warning' ELSE 'info' END,
           e.kind, o.request_id, o.id, o.store_id, o.crm_account_id, o.external_order_id,
           o.queue_job_id, e.detail
      FROM order_events e JOIN orders o ON o.id = e.order_id
    UNION ALL
    SELECT 'queue:' || e.id, e.at, 'queue', CASE WHEN e.type = 'failed' THEN 'error' ELSE 'warning' END,
           'job_' || e.type, o.request_id, o.id, o.store_id, o.crm_account_id, o.external_order_id,
           e.job_id, jsonb_build_object('queue', j.queue_name, 'task', j.task_name, 'queue_status', j.status)
      FROM procrastinate_events e JOIN procrastinate_jobs j ON j.id = e.job_id
      LEFT JOIN orders o ON o.queue_job_id = e.job_id
     WHERE e.type IN ('failed', 'deferred_for_retry', 'aborted') AND e.at IS NOT NULL
    UNION ALL
    SELECT 'audit:' || a.id, a.created_at, 'admin', 'info', a.action,
           NULL::uuid, NULL::uuid, NULL::text, NULL::text, NULL::text, NULL::bigint,
           jsonb_build_object('entity_id', a.entity_id)
      FROM admin_audit a;
