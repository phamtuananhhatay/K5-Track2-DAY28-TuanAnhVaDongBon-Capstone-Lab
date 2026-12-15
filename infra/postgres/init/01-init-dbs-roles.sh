#!/bin/bash
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'cdc') THEN
        CREATE ROLE cdc WITH LOGIN REPLICATION PASSWORD '${CDC_PASSWORD}';
    ELSE
        ALTER ROLE cdc WITH LOGIN REPLICATION PASSWORD '${CDC_PASSWORD}';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ingest') THEN
        CREATE ROLE ingest WITH LOGIN PASSWORD '${INGEST_DB_PASSWORD}';
    ELSE
        ALTER ROLE ingest WITH LOGIN PASSWORD '${INGEST_DB_PASSWORD}';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_app') THEN
        CREATE ROLE agent_app WITH LOGIN PASSWORD '${APP_DB_PASSWORD}';
    ELSE
        ALTER ROLE agent_app WITH LOGIN PASSWORD '${APP_DB_PASSWORD}';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'airflow') THEN
        CREATE ROLE airflow WITH LOGIN PASSWORD '${AIRFLOW_DB_PASSWORD}';
    ELSE
        ALTER ROLE airflow WITH LOGIN PASSWORD '${AIRFLOW_DB_PASSWORD}';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'litellm') THEN
        CREATE ROLE litellm WITH LOGIN PASSWORD '${LITELLM_DB_PASSWORD}';
    ELSE
        ALTER ROLE litellm WITH LOGIN PASSWORD '${LITELLM_DB_PASSWORD}';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'langfuse') THEN
        CREATE ROLE langfuse WITH LOGIN PASSWORD '${LANGFUSE_DB_PASSWORD}';
    ELSE
        ALTER ROLE langfuse WITH LOGIN PASSWORD '${LANGFUSE_DB_PASSWORD}';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_state') THEN
        CREATE ROLE agent_state WITH LOGIN PASSWORD '${AGENT_DB_PASSWORD}';
    ELSE
        ALTER ROLE agent_state WITH LOGIN PASSWORD '${AGENT_DB_PASSWORD}';
    END IF;
END
\$\$;
EOSQL

create_db_if_missing() {
    local db_name="$1"
    local db_owner="$2"
    local exists
    exists=$(psql -tAc "SELECT 1 FROM pg_database WHERE datname='${db_name}'" --username "$POSTGRES_USER" --dbname "$POSTGRES_DB")
    if [ "$exists" != "1" ]; then
        psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
            -c "CREATE DATABASE \"${db_name}\" OWNER \"${db_owner}\";"
    fi
}

create_db_if_missing "capstone" "$POSTGRES_USER"
create_db_if_missing "airflow" "airflow"
create_db_if_missing "litellm" "litellm"
create_db_if_missing "langfuse" "langfuse"
create_db_if_missing "agent" "agent_state"

echo "[init] Created 5 databases and 7 least-privilege roles."
