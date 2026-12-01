CREATE TABLE IF NOT EXISTS public.agent_health_events (
    event_id uuid PRIMARY KEY,
    observed_at timestamptz NOT NULL,
    server_id text NOT NULL,
    server_name text NOT NULL,
    server_group text NOT NULL,
    domain text NOT NULL,
    resource text,
    channel text NOT NULL,
    event_type text NOT NULL,
    severity text,
    observations jsonb NOT NULL,
    result jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_health_server_time
    ON public.agent_health_events (server_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS agent_health_domain_time
    ON public.agent_health_events (domain, observed_at DESC);
