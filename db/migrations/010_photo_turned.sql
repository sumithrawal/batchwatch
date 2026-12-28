-- 010: "Turn photo" on the purchase page (docs/phone-screen.md). A person can turn the stored photo by a quarter; each turn
-- is one event. The direction is always clockwise, so the event needs no content and deletion has nothing more to blank.
ALTER TABLE purchase_events
    DROP CONSTRAINT purchase_events_action_check,
    ADD CONSTRAINT purchase_events_action_check CHECK (action IN ('uploaded', 'checked', 'corrected', 'turned'));
