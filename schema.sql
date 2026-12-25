CREATE TABLE IF NOT EXISTS events (
    code text PRIMARY KEY,
    capacity integer NOT NULL CHECK (capacity > 0),
    remaining integer NOT NULL CHECK (remaining BETWEEN 0 AND capacity)
);

CREATE TABLE IF NOT EXISTS bookings (
    id uuid PRIMARY KEY,
    customer uuid NOT NULL,
    request_id uuid NOT NULL,
    event text NOT NULL REFERENCES events(code),
    quantity integer NOT NULL CHECK (quantity BETWEEN 1 AND 8),
    state text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(customer, request_id)
);

-- Upgrade v1 in place. Existing orders are direct purchases with no deadline.
ALTER TABLE bookings ADD COLUMN IF NOT EXISTS hold_until timestamptz;
ALTER TABLE bookings DROP CONSTRAINT IF EXISTS bookings_state_check;
ALTER TABLE bookings ADD CONSTRAINT bookings_state_check CHECK (
    state IN ('confirmed', 'cancelled', 'sold_out')
    OR (state IN ('held', 'expired') AND hold_until IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS bookings_event_state ON bookings(event, state);
CREATE INDEX IF NOT EXISTS bookings_deadlines ON bookings(event, hold_until) WHERE state='held';
INSERT INTO events VALUES ('workshop', 12, 12) ON CONFLICT DO NOTHING;

-- One row per state change, in the same transaction as the seat update.
-- Sequence order is stable even when two timestamps are equal.
CREATE TABLE IF NOT EXISTS booking_history (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    booking_id uuid NOT NULL REFERENCES bookings(id),
    state text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    available_delta integer CHECK (available_delta BETWEEN -8 AND 8)
);
CREATE INDEX IF NOT EXISTS booking_history_order ON booking_history(booking_id, seq);

-- Earlier installations have no transition log. Record one snapshot at
-- migration time, leaving its delta unknown rather than inventing a purchase.
INSERT INTO booking_history (booking_id, state)
SELECT b.id, b.state FROM bookings b
WHERE NOT EXISTS (SELECT 1 FROM booking_history h WHERE h.booking_id=b.id);

CREATE OR REPLACE FUNCTION record_booking_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    previous_quantity integer := 0;
    reserved_quantity integer := 0;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.state = NEW.state THEN
            RETURN NULL;
        END IF;
        IF OLD.state IN ('held', 'confirmed') THEN
            previous_quantity := OLD.quantity;
        END IF;
    END IF;
    IF NEW.state IN ('held', 'confirmed') THEN
        reserved_quantity := NEW.quantity;
    END IF;
    INSERT INTO booking_history (booking_id, state, available_delta)
    VALUES (NEW.id, NEW.state, previous_quantity - reserved_quantity);
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS booking_change ON bookings;
CREATE TRIGGER booking_change AFTER INSERT OR UPDATE OF state ON bookings
FOR EACH ROW EXECUTE FUNCTION record_booking_change();
