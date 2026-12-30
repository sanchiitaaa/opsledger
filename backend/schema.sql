PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    tier TEXT NOT NULL CHECK (tier IN ('Standard', 'Plus', 'Enterprise'))
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    item_name TEXT NOT NULL,
    category TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    status TEXT NOT NULL CHECK (status IN ('Delivered', 'Shipped', 'Cancelled', 'Refunded')),
    payment_method TEXT NOT NULL CHECK (payment_method IN ('Prepaid', 'COD')),
    region TEXT NOT NULL,
    is_defective INTEGER NOT NULL DEFAULT 0 CHECK (is_defective IN (0, 1)),
    is_hygiene INTEGER NOT NULL DEFAULT 0 CHECK (is_hygiene IN (0, 1)),
    is_opened INTEGER NOT NULL DEFAULT 0 CHECK (is_opened IN (0, 1)),
    has_original_packaging INTEGER NOT NULL DEFAULT 1 CHECK (has_original_packaging IN (0, 1)),
    delivered_date TEXT,
    customer_notes TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (customer_id) REFERENCES customers(id)
);

CREATE TABLE IF NOT EXISTS shipments (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    carrier TEXT NOT NULL,
    tracking_number TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('InTransit', 'Delivered', 'Cancelled')),
    FOREIGN KEY (order_id) REFERENCES orders(id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS refund_operations (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('return_refund', 'cancel_and_refund')),
    idempotency_key TEXT NOT NULL UNIQUE,
    amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
    fee_paise INTEGER NOT NULL CHECK (fee_paise >= 0),
    state TEXT NOT NULL CHECK (state IN (
        'AwaitingApproval',
        'Executing',
        'ShipmentCancelled',
        'Completed',
        'Escalated',
        'Failed',
        'Cancelled',
        'Expired'
    )),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id),
    FOREIGN KEY (order_id) REFERENCES orders(id)
);

CREATE TABLE IF NOT EXISTS refunds (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    operation_id TEXT,
    idempotency_key TEXT NOT NULL UNIQUE,
    amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
    restocking_fee_paise INTEGER NOT NULL CHECK (restocking_fee_paise >= 0),
    status TEXT NOT NULL CHECK (status IN ('Processed', 'PendingReview', 'Failed')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(id),
    FOREIGN KEY (operation_id) REFERENCES refund_operations(id)
);

CREATE TABLE IF NOT EXISTS gateway_transactions (
    idempotency_key TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS escalations (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    order_id TEXT,
    reason TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id),
    FOREIGN KEY (order_id) REFERENCES orders(id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_refunds_active_order
    ON refunds(order_id)
    WHERE status IN ('Processed', 'PendingReview');

CREATE UNIQUE INDEX IF NOT EXISTS idx_operations_active_order
    ON refund_operations(order_id)
    WHERE state IN ('Executing', 'ShipmentCancelled', 'Escalated', 'Completed');
