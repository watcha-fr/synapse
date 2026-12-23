CREATE TABLE IF NOT EXISTS watcha_user_last_seen (
    user_id TEXT NOT NULL PRIMARY KEY,
    last_seen_ts BIGINT NOT NULL
);

INSERT INTO background_updates (ordering, update_name, progress_json) VALUES
    (9410, 'watcha_user_last_seen_fill', '{}');
