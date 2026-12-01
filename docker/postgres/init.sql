-- Runs once, on first initialisation of the data directory.
-- POSTGRES_DB (shortlink) already exists; the tests use shortlink_test.
CREATE DATABASE shortlink_test;

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

\connect shortlink_test
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
