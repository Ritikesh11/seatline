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
