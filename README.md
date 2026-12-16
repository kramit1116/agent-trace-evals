# agent-trace-evals

[![CI](https://github.com/kramit1116/agent-trace-evals/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/kramit1116/agent-trace-evals/actions/workflows/ci.yml)

A self-hosted store for what an AI agent did, with evaluations and a release gate that blocks a version only
when it is worse by more than a chosen margin and the data supports it.

Status: the pieces below run and are tested; the open items (notably the judge agreement) are listed under Limitations.
All traces and datasets in the demo are synthetic or recorded from a synthetic project.

![Trace view: span tree, timeline, details](docs/screenshots/trace-1440.png)

## What is in it

- **Ingest** (`backend/src/ate/app.py`): an OTLP/HTTP endpoint (protobuf, JSON or gzip) using the OpenTelemetry
  GenAI attribute names. Per-project keys, validation with partial success, redaction, a bounded queue with
  503 and `Retry-After`, batched writes, acknowledgement only after the commit, idempotent spans, late and
  out-of-order spans.
- **Storage**: ClickHouse for spans, Postgres for projects, keys, datasets, runs and labels. The split was decided
  by measurement (see Results and `docs/design.md` section 5).
- **Evaluations** (`evaluators.py`, `judge.py`, `runner.py`): code checks and judge checks behind one interface,
  versioned immutable datasets, Wilson and bootstrap intervals, a judge checked against human labels.
- **Release gate** (`gate.py`, `ate gate`, `action/`): paired comparison of two runs, Holm correction, exit code
  0 / 1 / 2 (pass / fail / refused).
- **UI** (`backend/src/ate/web`): trace list and search, span tree with timeline, cost, runs, comparison,
  labelling. Plain ES modules, no build step.
- **SDKs** (`sdk/python`, `sdk/typescript`): thin layers over the official OpenTelemetry SDKs.

## Quickstart

```
docker compose up --build        # Postgres, ClickHouse, ingest :4318, API and UI :8080, demo seed
open http://localhost:8080       # API key: demo-api-key-change-me
```

The build session could not build images. CI can: run 49314601346 on `claude/ci` (commit `b5ad903`) built them, ran
`docker compose up`, the smoke script (`bench/smoke.sh`), the dogfood upload and the gate Action (an identical run
passes, a worse one fails). It has not been run by a person on a laptop. Without Docker, see "Run the tests" below.

Send your own spans:

```python
import agent_trace_evals as ate
ate.configure("http://localhost:4318", "demo-ingest-key-change-me", service_name="my-agent")

@ate.trace_agent("auditor")
def run(x):
    with ate.model_call("claude-sonnet-5-5", "anthropic") as call:
        call.record(input_tokens=120, output_tokens=40)
```

Message content is NOT recorded unless `configure(..., capture_content=True)`.

Gate a candidate run:

```
ate gate baseline.json candidate.json --margin 0.02 --alpha 0.05
ate gate 12 15 --server http://localhost:8080 --key $ATE_API_KEY      # runs stored on the server
```

## Architecture

```
agent + SDK --OTLP--> ingest --queue--> batch writer --> ClickHouse (spans)
                          |                                  ^
                          +-- keys ---> Postgres <-- API <---+--- web UI
                                        (datasets, runs,      ^
                                         labels, keys)        +-- ate gate / GitHub Action
```

## Results

Every number comes from a file in `results/`, produced by a script in `bench/` (4 vCPU cloud VM, one run each,
synthetic data; the client, the servers and the databases share the machine).

| What | Result | File |
|---|---|---|
| Data loss when ingest is killed | 20 SIGKILLs under load, 68,400 spans acknowledged, 0 lost | `results/kill-2026-12-14.json` |
| Ingest throughput | 11,489 spans/s with 8 clients, 200-span batches, 0 refused; ack latency p95 157 ms (the client shares the machine and is probably a limit) | `results/load-2026-12-14.json` |
| Query latency (API, about 345,000 spans) | trace list p50 / p95 87 / 135 ms; one 200-span trace 12 / 15 ms; cost view 30 / 38 ms | `results/load-2026-12-14.json` |
| Postgres vs ClickHouse, 10M spans | ClickHouse: 6.5x smaller, about 8 to 10x faster aggregations (p50); Postgres: 21x and 45x faster trace-by-id and attribute search (p50) | `results/storage-*-10000000-*.json`, design section 5 |
| Gate false-alarm rate (A/A, alpha 5%, margin 0) | 5.0% / 4.5% / 2.0% at 100 / 300 / 1000 items | `results/gate-power-2026-12-14.json` |
| Gate power (margin 0) | catches a 5-point drop 20% / 44% / 91% of the time at 100 / 300 / 1000 items; 10 points 49% / 90% / 100% | same file |
| Judge against ground truth (Claude Haiku 5.5, 160 synthetic items) | agrees on 160 of 160 (kappa 1.0, Wilson interval for agreement 0.977 to 1.0); cost 0.0066 USD | `results/judge-ground-truth.json` |
| Gate on recorded invoice-audit-agent results | fails the local 2B model and the rules reader against the Claude baseline, passes identical runs | `results/dogfood-gate-2026-12-14.txt` |

The judge row is a weak test and says little about subjective quality: the rubric is "do the reported error
codes equal the expected ones", whose true answer is a set comparison on recorded synthetic invoice audits
(`bench/judge_ground_truth.py`). It shows the judge can apply an explicit rubric to structured data, with 137 model
calls for 160 items because some prompts were identical. There are no human labels behind it.

Read the power row as a limit: with 100 items the gate cannot reliably see a drop smaller than about 10 points,
and it says "inconclusive" rather than guessing below 30 items.

## Run the tests

```
cd backend && uv sync && uv run pytest            # databases-dependent tests skip without CLICKHOUSE_URL / POSTGRES_DSN
CLICKHOUSE_URL=http://localhost:8123 CLICKHOUSE_PASSWORD=... POSTGRES_DSN=postgresql://.../ate_test uv run pytest
cd sdk/typescript && npm ci && npm run build && npm test
cd e2e && npm ci && npm test                       # Playwright + axe at 390, 820 and 1440 px
```

## Limitations

- Judge agreement with human labels is pending: the labelling screen and the maths are tested, but a person has
  to label a judge set first. The only agreement number is against ground truth on a rubric with an exact answer
  (see Results), which is easy by design. A judge answer that cannot be parsed stops the run instead of counting as a failed item.
- The dogfood uses recorded per-invoice results of invoice-audit-agent, not recorded traces of it.
- Attribute and text search over spans is a scan in ClickHouse: 2.5 s p50 at 10 million spans.
- The storage comparison ran on Postgres 16 and Postgres did not enforce uniqueness, which favours it.
- The gate power figures use margin 0, so binary metrics go through the exact McNemar test; the CLI and the Action
  default to margin 0.02 (bootstrap), which was not measured. The TypeScript SDK needs an npm `overrides` entry
  because the OpenTelemetry packages disagree on the `@opentelemetry/api` range.
- One ingest process; no authentication beyond keys; no multi-tenant isolation tests beyond project scoping.

MIT licence.
