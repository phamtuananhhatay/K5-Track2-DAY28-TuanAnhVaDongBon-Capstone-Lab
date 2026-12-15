-- Minimal standalone schema and deterministic sample rows for local MCP development/testing.
CREATE SCHEMA IF NOT EXISTS crm;
CREATE SCHEMA IF NOT EXISTS erp;

CREATE TABLE IF NOT EXISTS crm.accounts (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    region TEXT NOT NULL,
    segment TEXT NOT NULL CHECK (segment IN ('sme', 'mid', 'enterprise')),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'pending')),
    credit_vnd BIGINT NOT NULL CHECK (credit_vnd >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS erp.orders (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES crm.accounts(id),
    amount_vnd BIGINT NOT NULL CHECK (amount_vnd >= 0),
    status TEXT NOT NULL CHECK (status IN ('draft', 'confirmed', 'paid')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS erp.credit_requests (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES crm.accounts(id),
    requested_vnd BIGINT NOT NULL CHECK (requested_vnd > 0),
    reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('submitted', 'approved', 'rejected')),
    idempotency_key TEXT UNIQUE NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO crm.accounts (id, display_name, region, segment, status, credit_vnd)
VALUES
    ('C-1001', 'Công ty Thiết bị Văn phòng Minh Anh', 'Hà Nội', 'sme', 'active', 200000000),
    ('C-1002', 'Công ty Thương mại Phương Nam', 'TP.HCM', 'mid', 'active', 1200000000),
    ('C-1003', 'Tập đoàn Văn phòng phẩm Việt Tiến', 'Đà Nẵng', 'enterprise', 'active', 5000000000)
ON CONFLICT (id) DO NOTHING;

INSERT INTO erp.orders (id, account_id, amount_vnd, status)
VALUES
    ('O-5001', 'C-1001', 45000000, 'paid'),
    ('O-5002', 'C-1001', 30000000, 'confirmed'),
    ('O-5003', 'C-1002', 180000000, 'paid')
ON CONFLICT (id) DO NOTHING;
