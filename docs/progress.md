# Progress

## Done

- Design written: `docs/design.md` (2026-12-14).
- Milestone 2 core (ingest, in memory only): OTLP protobuf/JSON/gzip decode, per-project keys, validation with
  partial success, GenAI mapping (`semconv.py`), redaction, bounded queue, batch writer that acknowledges after
  commit, 503 + Retry-After, health and metrics. 18 tests in `backend/tests/test_ingest.py`.
- Gate statistics (`backend/src/ate/stats.py`): Wilson, bootstrap, exact McNemar, Holm, paired gate with a
  30-item minimum. Checked against scipy; A/A false-alarm test passes.

- ClickHouse sink (`clickhouse_sink.py`, ReplacingMergeTree, dedup token per batch) tested against a real server
  (`CLICKHOUSE_URL=... pytest tests/test_clickhouse.py`); official OTel Python exporter end to end
  (`tests/test_e2e_exporter.py`); `compose.yaml` and `backend/Dockerfile` written.
- Kill test (`bench/kill_test.py`): 20 SIGKILLs under 8 workers, 68,400 acknowledged spans, 0 lost
  (`results/kill-2026-12-14.json`). Single run on a 4-cpu cloud VM; ClickHouse in Docker.

## Next

- Milestone 1 leftovers: Docker image build and `docker compose up` NOT verified (the session's builder cannot reach
  PyPI or ghcr.io; the ingest ran natively against ClickHouse in Docker). Verify once on claude/ci. Add Postgres, web service,
  `.github/workflows/ci.yml` (on push to main and claude/ci only; actions pinned to SHAs, which could not be looked
  up in this session because the GitHub scope does not cover them; use only git/pip/npm, as invoice-audit-agent does).
- Then milestones 3 to 10 in the order of section 13 of the design. Kill test needs the real ClickHouse sink.
- Verify the pinned semconv version (`semconv.py`, currently 1.37.0 unchecked) against the official repo.

## Known problems

- Human labels for the judge set must come from the owner; report judge agreement as pending until then.
- Bootstrap gate is anticonservative with very few items; hence `min_items=30` returns "inconclusive". Power table
  (design section 8) is not yet produced.
- Trace summaries and the "missing parent" view are not built yet (no query side).
