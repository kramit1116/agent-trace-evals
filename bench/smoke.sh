#!/usr/bin/env bash
# Sends one OTLP/JSON span to a running stack and reads it back from ClickHouse.
set -euo pipefail
KEY="${INGEST_KEY:-demo-ingest-key-change-me}"
TID=$(openssl rand -hex 16); SID=$(openssl rand -hex 8)
curl -fsS -X POST http://localhost:4318/v1/traces -H "authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d "{\"resourceSpans\":[{\"resource\":{\"attributes\":[{\"key\":\"service.name\",\"value\":{\"stringValue\":\"smoke\"}}]},\"scopeSpans\":[{\"spans\":[{\"traceId\":\"$TID\",\"spanId\":\"$SID\",\"name\":\"chat\",\"kind\":3,\"startTimeUnixNano\":\"1700000000000000000\",\"endTimeUnixNano\":\"1700000001000000000\"}]}]}]}"
sleep 2
N=$(docker compose exec -T clickhouse clickhouse-client --password dev-only-password -q "select count() from spans where trace_id='$TID'")
[ "$N" = "1" ] && echo "smoke ok" || { echo "span not stored: $N"; exit 1; }
curl -fsS http://localhost:8080/api/traces -H "authorization: Bearer ${API_KEY:-demo-api-key-change-me}" | python3 -c "import json,sys; t=json.load(sys.stdin)['traces']; assert len(t)>=20, len(t); print('api lists', len(t), 'traces')"
curl -fsS http://localhost:8080/ | grep -q "Agent trace evals" && echo "ui served"
