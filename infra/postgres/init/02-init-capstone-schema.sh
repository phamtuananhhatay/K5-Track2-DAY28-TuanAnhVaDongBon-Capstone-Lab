#!/bin/bash
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "capstone" <<-EOSQL
CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS crm;
CREATE SCHEMA IF NOT EXISTS erp;
CREATE SCHEMA IF NOT EXISTS serving;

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
    account_id TEXT NOT NULL REFERENCES crm.accounts(id) ON DELETE CASCADE,
    amount_vnd BIGINT NOT NULL CHECK (amount_vnd >= 0),
    status TEXT NOT NULL CHECK (status IN ('draft', 'confirmed', 'paid')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS erp.credit_requests (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES crm.accounts(id) ON DELETE CASCADE,
    requested_vnd BIGINT NOT NULL CHECK (requested_vnd > 0),
    reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('submitted', 'approved', 'rejected')),
    idempotency_key TEXT NOT NULL UNIQUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS serving.account_features (
    account_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    region TEXT NOT NULL,
    segment TEXT NOT NULL,
    status TEXT NOT NULL,
    credit_vnd BIGINT NOT NULL,
    confirmed_order_count INTEGER NOT NULL,
    confirmed_total_vnd BIGINT NOT NULL,
    open_credit_requests INTEGER NOT NULL,
    gold_version BIGINT NOT NULL,
    published_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_orders_account_id ON erp.orders(account_id);
CREATE INDEX IF NOT EXISTS idx_credit_requests_account_id ON erp.credit_requests(account_id);

-- Ensure full row payload on DELETE events for Debezium CDC
ALTER TABLE crm.accounts REPLICA IDENTITY FULL;
ALTER TABLE erp.orders REPLICA IDENTITY FULL;
ALTER TABLE erp.credit_requests REPLICA IDENTITY FULL;

DO \$\$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'day28_publication') THEN
        CREATE PUBLICATION day28_publication FOR TABLE
            crm.accounts,
            erp.orders,
            erp.credit_requests;
    END IF;
END
\$\$;

-- Least-privilege grants
GRANT CONNECT ON DATABASE capstone TO cdc, ingest, agent_app;

-- cdc: REPLICATION + read source tables only
GRANT USAGE ON SCHEMA crm, erp TO cdc;
GRANT SELECT ON crm.accounts, erp.orders, erp.credit_requests TO cdc;

-- ingest: write serving.* only
GRANT USAGE, CREATE ON SCHEMA serving TO ingest;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE serving.account_features TO ingest;

-- agent_app: read CRM/ERP/serving, ONLY INSERT on erp.credit_requests
GRANT USAGE ON SCHEMA crm, erp, serving TO agent_app;
GRANT SELECT ON crm.accounts, erp.orders, erp.credit_requests, serving.account_features TO agent_app;
GRANT INSERT ON erp.credit_requests TO agent_app;
EOSQL

echo "[init] Initialized capstone schema, pgvector, publication day28_publication, and role grants."
