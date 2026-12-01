-- From Stage 3 the id comes from the Redis counter, not a sequence, so the app
-- can pick it before it picks the code. Dropping the default first removes the
-- sequence dependency that would block DROP SEQUENCE.
ALTER TABLE links ALTER COLUMN id DROP DEFAULT;
DROP SEQUENCE IF EXISTS links_id_seq;
