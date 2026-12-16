#!/bin/bash
set -euo pipefail

CONNECT_URL="${CONNECT_URL:-http://connect:8083}"
CONNECTOR_NAME="${CONNECTOR_NAME:-vin-day28-pg}"

echo "[register-cdc] Waiting for Debezium Connect at ${CONNECT_URL}..."
for i in $(seq 1 60); do
    if curl -fsS "${CONNECT_URL}/connectors" >/dev/null 2>&1; then
        echo "[register-cdc] Connect is ready."
        break
    fi
    if [ "$i" -eq 60 ]; then
        echo "[register-cdc] ERROR: Connect did not become ready in time." >&2
        exit 1
    fi
    sleep 2
done

PAYLOAD=$(cat <<EOF
{
  "connector.class": "io.debezium.connector.postgresql.PostgresConnector",
  "tasks.max": "1",
  "database.hostname": "${PG_HOST:-postgres}",
  "database.port": "${PG_PORT:-5432}",
  "database.user": "cdc",
  "database.password": "${CDC_PASSWORD}",
  "database.dbname": "capstone",
  "topic.prefix": "vin",
  "plugin.name": "pgoutput",
  "publication.name": "day28_publication",
  "publication.autocreate.mode": "disabled",
  "slot.name": "vin_day28_slot",
  "table.include.list": "crm.accounts,erp.orders,erp.credit_requests",
  "snapshot.mode": "initial",
  "tombstones.on.delete": "true",
  "decimal.handling.mode": "string",
  "time.precision.mode": "adaptive_time_microseconds",
  "key.converter": "org.apache.kafka.connect.json.JsonConverter",
  "key.converter.schemas.enable": "false",
  "value.converter": "org.apache.kafka.connect.json.JsonConverter",
  "value.converter.schemas.enable": "false"
}
EOF
)

echo "[register-cdc] Registering connector ${CONNECTOR_NAME} (idempotent PUT)..."
RESP_FILE=$(mktemp)
HTTP_CODE=$(curl -sS -o "${RESP_FILE}" -w "%{http_code}" -X PUT \
    -H "Content-Type: application/json" \
    --data "${PAYLOAD}" \
    "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/config")
if [ "${HTTP_CODE}" -lt 200 ] || [ "${HTTP_CODE}" -ge 300 ]; then
    echo "[register-cdc] ERROR HTTP ${HTTP_CODE}: $(cat "${RESP_FILE}")" >&2
    rm -f "${RESP_FILE}"
    exit 1
fi
rm -f "${RESP_FILE}"

echo "[register-cdc] Verifying connector state..."
for i in $(seq 1 30); do
    STATUS=$(curl -fsS "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/status" || true)
    if echo "${STATUS}" | grep -q '"state":"RUNNING"' && echo "${STATUS}" | grep -q '"tasks":\[{"id":0,"state":"RUNNING"'; then
        echo "[register-cdc] Connector ${CONNECTOR_NAME} is RUNNING."
        exit 0
    fi
    sleep 2
done

echo "[register-cdc] Final status: ${STATUS:-unknown}" >&2
exit 1
