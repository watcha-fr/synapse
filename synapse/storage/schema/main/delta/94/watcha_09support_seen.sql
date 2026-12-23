CREATE TABLE IF NOT EXISTS watcha_support_seen (
    ticket_id BIGINT NOT NULL PRIMARY KEY,
    article_id BIGINT NOT NULL
);
