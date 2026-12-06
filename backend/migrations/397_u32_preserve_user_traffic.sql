-- Preserve the selected user's byte-traffic history before the upstream drop.
DO $$
BEGIN
    IF to_regclass('user_traffic_events') IS NOT NULL THEN
        EXECUTE 'CREATE TABLE u32_history_traffic_events AS SELECT * FROM user_traffic_events WHERE user_id = 29';
    END IF;
    IF to_regclass('user_traffic_hourly') IS NOT NULL THEN
        EXECUTE 'CREATE TABLE u32_history_traffic_hourly AS SELECT * FROM user_traffic_hourly WHERE user_id = 29';
    END IF;
END;
$$;
