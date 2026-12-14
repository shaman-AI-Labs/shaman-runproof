-- Optional: applied only when the pgvector extension is available on the server.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS rp_guard_rule_vectors (
    rule_id   bigint PRIMARY KEY REFERENCES rp_guard_rules(rule_id),
    embedding vector(64) NOT NULL
);
