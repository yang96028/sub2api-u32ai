BEGIN;
-- Fixture IDs collide with the site's legacy user and routing-group IDs.
-- The passwords below are copied only from the disposable bootstrap admin.
INSERT INTO users (id, email, password_hash)
SELECT seed.id, seed.email, admin.password_hash
FROM (VALUES (29, 'collision@smoke.invalid'), (30, 'control@smoke.invalid')) AS seed(id, email)
CROSS JOIN (SELECT password_hash FROM users WHERE email = 'admin@smoke.invalid') AS admin;
INSERT INTO groups (id, name, platform) VALUES (29, 'smoke-collision', 'openai');
INSERT INTO accounts (id, name, platform, type, status) VALUES
    (9001, 'smoke-disabled', 'openai', 'apikey', 'disabled');
INSERT INTO api_keys (id, user_id, key, name, group_id) VALUES
    (9001, 29, 'sk-smoke-collision-not-a-secret', 'smoke', 29),
    (9002, 30, 'sk-smoke-control-not-a-secret', 'smoke', 29);
INSERT INTO usage_logs (id, user_id, api_key_id, account_id, group_id, request_id, model, input_tokens)
VALUES (9001, 29, 9001, 9001, 29, 'smoke-collision', 'gpt-6.2-sol', 11),
       (9002, 30, 9002, 9001, 29, 'smoke-control', 'gpt-6.2-sol', 13);
COMMIT;
