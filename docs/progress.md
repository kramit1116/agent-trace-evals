# Progress

## Done (milestones from docs/design.md section 13)

- M1 (mostly): compose with Postgres, ClickHouse, ingest, api, seed; `ci.yml` (backend, sdks, browser, compose
  smoke; push to main and claude/ci only). Docker build, `docker compose up` and CI have since run green on `claude/ci`
  (runs 49314601346, 49360145226).
- M2: ingest (OTLP protobuf/JSON/gzip, keys from env or Postgres with a TTL cache, validation, redaction, queue,
  batch writer, ack after commit, 503). Fixed: OTLP/JSON ids are hex.
- M3: storage comparison, `bench/storage_compare.py`, results in `results/storage-*.json`, table and decision in
  design section 5.
- M4: query API (`query.py`, `api.py`) over ClickHouse; web UI (`backend/src/ate/web`) with trace list and
  search, tree + timeline, cost, runs, comparison, labelling. Playwright + axe at 390/820/1440 (`e2e/`), screenshots in
  `docs/screenshots/`.
- M5 (partly): Python and TypeScript SDKs (`sdk/`), contract test `backend/tests/test_sdk_contract.py`.
- M6: evaluators (`evaluators.py`), immutable dataset versions (Postgres trigger + content hash), runs with
  intervals (`runner.py`), `store.py`.
- M7 (partly): judge with recorded/OpenAI-compatible provider, agreement maths, labelling API and screen.
- M8 (partly): `gate.py`, `ate gate` CLI, run comparison screen, A/A and power in
  `results/gate-power-2026-12-14.json` (false alarm 5.0/4.5/2.0 percent at n=100/300/1000, alpha 5 percent).
- M9 (partly): kill test and storage results exist; ingest load and query latency over HTTP now measured (`results/load-2026-12-14.json`).

Tests: `CLICKHOUSE_URL=http://localhost:8123 CLICKHOUSE_PASSWORD=... POSTGRES_DSN=postgresql://.../ate_test uv run pytest`
in `backend/` (104 tests; CI: 103 passed, 1 skipped). `cd e2e && npm test` for the browser tests (needs both databases).

## Next (in this order)

1. PARTLY DONE: `bench/dogfood_runs.py` gates recorded per-invoice results of invoice-audit-agent (claude vs local, rules; `results/dogfood-gate-2026-12-14.txt`, `fixtures/invoice-audit/`). STILL OPEN: real traces fixture and a seed loader, a run in CI through the Action. Original text: record invoice-audit-agent traces (rules reader on its synthetic dev invoices, digital ones need no
   OCR) into an OTLP JSON fixture; dataset of invoices with references; a baseline run and a deliberately worse run
   (rules reader without the date and GSTIN patterns); show `ate gate` failing it; save raw output under `results/`.
   Loader for the fixture in `ate/seed.py`. Labelled recorded and synthetic.
2. DONE: `ate gate --server`, retention (`retention.py`, tested), composite Action in `action/`. OPEN: SDK `run_dataset` upload helper to POST /api/runs; a CI job that uses `./action` against a server started in the job (expect failure on the worse run).
3. Judge set of about 150 items + owner task "label the judge set" in STATE.md of the control repo; DONE for ground truth
   (`results/judge-ground-truth.json`); agreement with human labels stays "pending" until the owner labels. Ground-truth labels reported separately.
4. DONE (`results/load-2026-12-14.json`, README written). Was: M9 ingest load test (spans/s, p95 ack latency over HTTP) and query latency on the API; `results/load-*`, `query-*`.
5. M10: retention job (drop ClickHouse partitions older than project retention_days, test), redaction docs, README
   with diagram and results table pointing at `results/`, design section 14, push `claude/ci` once and fix CI. DONE.
6. Verify semconv version DONE (1.45.0, tests/test_semconv.py).
7. DONE: interview notes (30 questions) in control repo `interview-notes/agent-trace-evals.md`.

## Status at end of build stage

CI passed on `claude/ci` (all four jobs, compose and the gate Action included). SDK `upload_run` and
`bench/upload_dogfood.py` done. Open for later stages: judge set and human labels (owner), a real-trace fixture.

## Known problems

- Judge agreement with humans is pending (needs the owner's labels).
- Attribute and text search in ClickHouse is a scan: 2.5 s p50 at 10M spans (design section 5).
- Storage comparison ran on Postgres 16, single run each, synthetic data.
- Bootstrap gate is anticonservative for very few items; below 30 items the gate says inconclusive.
- CI ran green twice on claude/ci (49314601346, 49360145226); push there again only at stage ends.
- TypeScript SDK pins `@opentelemetry/api` 1.10.0 through an npm override because `sdk-trace-base` 2.12 declares
  a peer range below it; it works in the contract test.

## Fix stage (2026-12-14)

Review findings 1-7 and 9 fixed with tests (nested and word-matched redaction, CLI exit 2 on errors, random dedup tokens, streamed body limit, judge errors raise). Finding 8 (no judge agreement) is left for the measure stage: run a judge on a ground-truth set through `jobs/` (anthropic kind, within the 3 USD cap) and save the agreement under `results/`; the human labels need the owner (see STATE.md).

## Measure stage (2026-12-14)

- Judge vs ground truth through the control repo's `anthropic` job (second try; the first failed with a 400 from a
  `temperature` field): `results/judge-ground-truth.json`, recording in `results/judge-recording.json`.
  160 items, 160 agree. API spend: 0.0066 USD (25,282 in / 8,223 out tokens at 0.10 / 0.50 USD per MTok). Total for this
  project so far: 0.0066 USD of the 3 USD cap.
- `redact.py`: finding 11 fixed (`password`, `secret`, `authorization`, `cookie`, `api_key` match as substrings, `token` as a word ending).
