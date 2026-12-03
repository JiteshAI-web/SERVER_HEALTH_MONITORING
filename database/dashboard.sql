CREATE TABLE IF NOT EXISTS public.agent_server_aliases (
    server_id text PRIMARY KEY,
    display_name text NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 80),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_health_dashboard_latest
    ON public.agent_health_events (channel, server_id, domain, resource, observed_at DESC);
CREATE INDEX IF NOT EXISTS agent_health_dashboard_observer
    ON public.agent_health_events ((observations->>'target_server_id'), observed_at DESC, event_id DESC)
    WHERE channel = 'availability' AND event_type IN ('vm_probe', 'vm_probe_error');
