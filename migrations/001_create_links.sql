CREATE TABLE links (
    id          BIGSERIAL PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    long_url    TEXT NOT NULL,
    is_custom   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NULL
);

CREATE INDEX links_expires_at_idx ON links (expires_at) WHERE expires_at IS NOT NULL;
