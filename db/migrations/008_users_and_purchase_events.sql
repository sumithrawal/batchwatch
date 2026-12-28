-- 008: accounts, sessions and login failures for the phone screen, and an append-only log of what
-- people did to a purchase (uploaded, checked, corrected). Adds tables only. Design: docs/phone-screen.md.

CREATE TABLE users (
    id             bigserial   PRIMARY KEY,
    -- The name is what match_events.actor and purchase_events.actor record, as typed at creation.
    name           text        NOT NULL CHECK (name = btrim(name) AND length(name) BETWEEN 1 AND 100),
    -- WHY scrypt with its parameters inside the string: they can be raised later without a migration.
    password_hash  text        NOT NULL CHECK (password_hash LIKE 'scrypt$%'),
    -- WHY disabled, not deleted: the audit trail names this person.
    disabled_at    timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now()
);
-- WHY lower(name): "Asha" and "asha" must not be two people in an audit trail.
CREATE UNIQUE INDEX users_name ON users (lower(name));

CREATE TABLE sessions (
    -- WHY only a hash: someone who reads the database cannot sign in with what they find.
    token_sha256   text        PRIMARY KEY CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    user_id        bigint      NOT NULL REFERENCES users (id),
    -- WHY two kinds: a browser cookie never works on the JSON API and an API token never works as a cookie.
    kind           text        NOT NULL CHECK (kind IN ('browser', 'api')),
    created_at     timestamptz NOT NULL DEFAULT now(),
    expires_at     timestamptz NOT NULL
);
CREATE INDEX sessions_user ON sessions (user_id);

-- WHY a table and not memory: a restart must not reset the lockout.
CREATE TABLE login_failures (
    id             bigserial   PRIMARY KEY,
    name_key       text        NOT NULL,       -- lower-cased name as typed; it need not be a real account
    at             timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX login_failures_name ON login_failures (name_key, at);

CREATE TABLE purchase_events (
    id             bigserial   PRIMARY KEY,
    purchase_id    bigint      NOT NULL REFERENCES purchases (id),
    actor          text        NOT NULL CHECK (btrim(actor) <> ''),
    -- uploaded = the photo was read; checked = a person saved the fields unchanged; corrected = changed them
    action         text        NOT NULL CHECK (action IN ('uploaded', 'checked', 'corrected')),
    -- {"batch": {"old": "EXL24O17", "new": "EXL24017"}}: the reading before a correction is never lost.
    changes        jsonb       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(changes) = 'object'),
    at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT purchase_events_changes CHECK ((action = 'corrected') = (changes <> '{}'::jsonb))
);
CREATE INDEX purchase_events_purchase ON purchase_events (purchase_id, at);

-- Append-only, as match_events (006): the app connects as the owner, so GRANTs alone would not stop it.
CREATE FUNCTION purchase_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'purchase_events is append-only (% blocked); add a new event instead', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE TRIGGER purchase_events_no_update_delete BEFORE UPDATE OR DELETE ON purchase_events
    FOR EACH ROW EXECUTE FUNCTION purchase_events_append_only();
CREATE TRIGGER purchase_events_no_truncate BEFORE TRUNCATE ON purchase_events
    FOR EACH STATEMENT EXECUTE FUNCTION purchase_events_append_only();
