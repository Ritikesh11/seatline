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
    state text NOT NULL CHECK (state IN ('confirmed', 'cancelled', 'sold_out')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(customer, request_id)
);

CREATE INDEX IF NOT EXISTS bookings_event_state ON bookings(event, state);
INSERT INTO events VALUES ('workshop', 12, 12) ON CONFLICT DO NOTHING;
