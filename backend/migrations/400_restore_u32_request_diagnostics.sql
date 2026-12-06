-- Keep the site-specific views and make the prior binary rollback-compatible.
ALTER TABLE IF EXISTS public.u32_retained_request_timing_details RENAME TO request_timing_details;
ALTER TABLE IF EXISTS public.u32_retained_request_connection_traces RENAME TO request_connection_traces;
