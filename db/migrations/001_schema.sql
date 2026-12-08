CREATE TABLE nodes (
    id   TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('WAREHOUSE', 'STORE')),
    lat  DOUBLE PRECISION NOT NULL,
    lon  DOUBLE PRECISION NOT NULL
);

CREATE TABLE skus (
    sku         TEXT PRIMARY KEY,
    price_minor BIGINT NOT NULL CHECK (price_minor >= 0)
);

CREATE TABLE stock (
    node_id      TEXT NOT NULL REFERENCES nodes (id),
    sku          TEXT NOT NULL REFERENCES skus (sku),
    on_hand      INTEGER NOT NULL CHECK (on_hand >= 0),
    reserved     INTEGER NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    sold         INTEGER NOT NULL DEFAULT 0 CHECK (sold >= 0),
    safety_stock INTEGER NOT NULL DEFAULT 0 CHECK (safety_stock >= 0),
    PRIMARY KEY (node_id, sku),
    CONSTRAINT stock_no_oversell CHECK (reserved + sold <= GREATEST(on_hand - safety_stock, 0))
);

CREATE TABLE reservations (
    id         UUID PRIMARY KEY,
    cart_id    TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('HELD', 'CHECKING_OUT', 'CONSUMED', 'RELEASED')),
    plan       JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX reservations_held_by_expiry ON reservations (expires_at) WHERE status = 'HELD';

CREATE TABLE reservation_lines (
    reservation_id UUID NOT NULL REFERENCES reservations (id),
    node_id        TEXT NOT NULL,
    sku            TEXT NOT NULL,
    qty            INTEGER NOT NULL CHECK (qty > 0),
    PRIMARY KEY (reservation_id, node_id, sku),
    FOREIGN KEY (node_id, sku) REFERENCES stock (node_id, sku)
);

CREATE TABLE orders (
    id             UUID PRIMARY KEY,
    reservation_id UUID NOT NULL UNIQUE REFERENCES reservations (id),
    status         TEXT NOT NULL CHECK (status IN (
                       'PAYMENT_PENDING', 'PAYMENT_UNKNOWN', 'PAID',
                       'CONFIRMED', 'PAYMENT_DECLINED', 'FAILED')),
    amount_minor   BIGINT NOT NULL,
    version        INTEGER NOT NULL DEFAULT 0,
    lease_owner    TEXT,
    lease_until    TIMESTAMPTZ,
    unknown_since  TIMESTAMPTZ,
    next_check_at  TIMESTAMPTZ,
    check_attempts INTEGER NOT NULL DEFAULT 0,
    failure_reason TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX orders_active_by_lease ON orders (lease_until)
    WHERE status IN ('PAYMENT_PENDING', 'PAID');
CREATE INDEX orders_unknown_by_check ON orders (next_check_at)
    WHERE status = 'PAYMENT_UNKNOWN';

CREATE TABLE idempotency_keys (
    key           TEXT PRIMARY KEY,
    scope         TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('IN_PROGRESS', 'DONE')),
    owner         TEXT NOT NULL,
    locked_until  TIMESTAMPTZ NOT NULL,
    order_id      UUID REFERENCES orders (id),
    response_code INTEGER,
    response_body TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idempotency_keys_by_order ON idempotency_keys (order_id) WHERE order_id IS NOT NULL;
