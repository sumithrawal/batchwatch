-- Delete on request (docs/privacy.md). A deleted purchase leaves an empty row (its id is still referenced), a tombstone
-- here, and matches marked 'purchase_deleted'. Everything that says what was bought is blanked, in the logs too.

CREATE TABLE purchase_deletions (
    purchase_id  bigint      PRIMARY KEY REFERENCES purchases (id),
    deleted_by   text        NOT NULL CHECK (btrim(deleted_by) <> ''),
    deleted_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- WHY a fixed list: free text could name the medicine again, in a row that can never be changed.
    reason       text        NOT NULL CHECK (reason IN ('asked_to_delete', 'added_by_mistake', 'duplicate', 'no_longer_needed'))
);

CREATE FUNCTION purchase_deletions_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'purchase_deletions is append-only (% blocked)', TG_OP USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE TRIGGER purchase_deletions_no_update_delete BEFORE UPDATE OR DELETE ON purchase_deletions
    FOR EACH ROW EXECUTE FUNCTION purchase_deletions_append_only();
CREATE TRIGGER purchase_deletions_no_truncate BEFORE TRUNCATE ON purchase_deletions
    FOR EACH STATEMENT EXECUTE FUNCTION purchase_deletions_append_only();

-- The empty row. The photo's hash goes too: it would identify the photo, and block adding it again.
ALTER TABLE purchases
    ADD COLUMN deleted boolean NOT NULL DEFAULT false,
    ALTER COLUMN photo_sha256 DROP NOT NULL,
    ALTER COLUMN input_type DROP NOT NULL,
    ALTER COLUMN read_path DROP NOT NULL,
    ADD CONSTRAINT purchases_live CHECK (deleted OR num_nulls(photo_sha256, input_type, read_path) = 0),
    ADD CONSTRAINT purchases_deleted_is_empty CHECK (NOT deleted OR (
        num_nonnulls(photo_sha256, input_type, product_raw, product_norm, brand_raw, batch_raw, batch_norm, mfg_raw, mfg_date,
                     exp_raw, exp_date, mrp, qty, pharmacy_name, pharmacy_licence, invoice_no, purchase_date, read_path, qr_url,
                     qr_payload, template_id, latency_ms, stored_image) = 0
        AND field_confidence = '{}'::jsonb AND preprocess_steps = '[]'::jsonb AND cost_inr = 0));

-- WHY alert_id goes too: the listed medicine tells which medicine was bought.
ALTER TABLE matches
    ALTER COLUMN alert_id DROP NOT NULL,
    DROP CONSTRAINT matches_status_check,
    ADD CONSTRAINT matches_status_check CHECK (status IN ('pending', 'confirmed', 'rejected', 'purchase_deleted')),
    ADD CONSTRAINT matches_deleted_is_empty CHECK (
        (status = 'purchase_deleted') = (alert_id IS NULL) AND (status <> 'purchase_deleted' OR reasons = '{}'::jsonb));

-- A matcher run that read the purchase just before it was deleted must not propose it again. The row lock waits for a
-- deletion in progress; returning NULL skips the row, as ON CONFLICT DO NOTHING does.
CREATE FUNCTION matches_skip_deleted() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE gone boolean;
BEGIN
    SELECT deleted INTO gone FROM purchases WHERE id = NEW.purchase_id FOR KEY SHARE;
    IF gone THEN RETURN NULL; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER matches_no_deleted_purchase BEFORE INSERT ON matches
    FOR EACH ROW EXECUTE FUNCTION matches_skip_deleted();

-- The two logs stay append-only with one exception: once the tombstone exists, content can be replaced by these exact
-- blanks. Who did what, and when, can never change.
CREATE OR REPLACE FUNCTION match_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF to_jsonb(NEW) - ARRAY['reason', 'evidence_snapshot'] = to_jsonb(OLD) - ARRAY['reason', 'evidence_snapshot']
           AND NEW.evidence_snapshot = '{}'::jsonb
           AND NEW.reason IS NOT DISTINCT FROM
               (CASE WHEN OLD.reason IS NOT NULL THEN 'removed with the purchase' END)
           AND EXISTS (SELECT 1 FROM purchase_deletions d JOIN matches m ON m.purchase_id = d.purchase_id
                       WHERE m.id = OLD.match_id) THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'match_events is append-only (% blocked); add a new event instead', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE OR REPLACE FUNCTION purchase_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF to_jsonb(NEW) - 'changes' = to_jsonb(OLD) - 'changes' AND NEW.changes = '{"removed": true}'::jsonb
           AND EXISTS (SELECT 1 FROM purchase_deletions d WHERE d.purchase_id = OLD.purchase_id) THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'purchase_events is append-only (% blocked); add a new event instead', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;
