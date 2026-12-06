-- Site-specific monitoring views still depend on both diagnostics tables.
-- Rename them before upstream retirement so dependent view OIDs stay intact.
ALTER TABLE IF EXISTS public.request_timing_details RENAME TO u32_retained_request_timing_details;
ALTER TABLE IF EXISTS public.request_connection_traces RENAME TO u32_retained_request_connection_traces;
