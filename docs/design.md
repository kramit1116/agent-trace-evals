# Design

Status: written before any code (2026-12-14). The build updates it when a decision changes, and section 11
records what failed.

## 1. The problem

A team that ships an AI agent changes prompts, models and tools every week. Two questions come up each time:

1. **What did the agent actually do?** Which model calls, which tool calls, in what order, how long, how many
   tokens, what it cost, and where it went wrong.
2. **Is the new version worse?** Not "did one example change", but "is the drop real or is it noise from a
   few hundred examples and a non-deterministic model".

This project is a self-hosted platform for both. Agents send OpenTelemetry spans. The platform stores them,
shows them as a tree on a timeline, turns chosen traces into versioned evaluation datasets, scores agent
versions on those datasets, and gives CI a gate that fails a release only when the data supports a drop.

Fixed assumptions:

- Self-hosted by one team. Projects separate data, but this is not a multi-tenant SaaS.
- Scale target: one machine, tens of millions of spans, a few thousand spans per second at peak. Not
  a large company's whole fleet.
- No API keys are available while building. Everything must work without one. Model-judged checks can use
  a local model or a hosted model when the operator supplies a key, and are off by default.
- Prior art exists (Langfuse, Arize Phoenix, Braintrust, LangSmith). This is a portfolio build to show the
  engineering underneath such a tool, not a claim that it beats them. The README says so.

## 2. The rules that shape everything

1. **Acknowledge a span only after it is stored.** The receiver answers 200 only when the batch holding that
   request has been committed. Anything not acknowledged is the sender's to retry, and the OpenTelemetry
   exporters already retry on 429/502/503/504. This turns "data loss when a worker is killed" into a
   property we can test: acknowledged spans lost must be zero.
2. **Writes are idempotent; reads tolerate disorder.** A span is identified by `(project, trace_id,
   span_id)`. Sending it twice, late, or before its parent must give the same result as sending it once,
   in order.
3. **A gate fails only on evidence.** The release gate compares the candidate with a baseline on the same
   dataset version, item by item, and fails only when a confidence bound excludes "no worse than the
   allowed margin". Too few items gives "inconclusive", not a pass dressed up as certainty.
4. **Secrets and personal data are removed before they are written,** not hidden at display time.

## 3. Architecture

```
 agent + SDK (py / ts)                         CI job
   | OTLP/HTTP (protobuf or JSON)                | ate gate (CLI / GitHub Action)
   v                                             v
 receiver --> bounded queue --> batch writer --> ClickHouse (spans, scores)
   |   429/503 + Retry-After when full              ^
   |                                                |
   +--> Postgres (projects, keys, datasets,  <-- API (FastAPI) <-- web UI (Next.js)
        runs, judges, labels, gate results)         |
                                                    +--> eval runner --> code checks
                                                                    --> judge (local / hosted / recorded)
```

- **Receiver and writer** run in one Python process (`ingest`). Several can run behind a load balancer.
- **API** serves the UI, the CLI and the eval runner. It never writes spans.
- **Eval runner** is a worker that claims eval jobs from Postgres (`FOR UPDATE SKIP LOCKED`, as in
  invoice-audit-agent) and writes scores.
- **Postgres** holds everything relational and small. **ClickHouse** holds spans and per-item scores, if the
  measurement in milestone 3 supports it (section 5).
- One `docker compose up` starts Postgres, ClickHouse, ingest, API, runner and web, and seeds a demo project
  with recorded invoice-audit-agent traces.

## 4. Ingest

**Protocol.** OTLP over HTTP at `/v1/traces`, both `application/x-protobuf` and `application/json`, gzip
accepted. Both official SDKs can export over HTTP. gRPC is rejected for the first version: it adds a second
server stack and the HTTP path already covers every SDK and the OpenTelemetry Collector.

**Authentication.** A per-project ingest key in the `Authorization` header. Keys are random 32 bytes, stored
as SHA-256 (a slow hash is not needed for random keys) and can be revoked.

**Flow of one request.**

1. Check the key, the content type and the size limit (decompressed size too, against gzip bombs).
2. Decode. Reject malformed payloads with 400 and the OTLP partial-success field for spans that fail
   validation (bad ids, end before start, absurd timestamps), so good spans in the same request are kept.
3. Normalise: flatten resource, scope and span attributes, map GenAI attributes to typed columns
   (section 4.1), apply the project's redaction rules (section 6).
4. Put the rows on a bounded in-memory queue together with a future, and wait.
5. The writer takes rows until it has N rows or T milliseconds have passed, inserts them in one batch with
   a deduplication token, and resolves every waiting future. Then the receiver answers 200.
6. If the queue is full, answer 503 with `Retry-After` at once. That is the backpressure: memory stays
   bounded and the sender slows down instead of the process falling over.

Killing the process at any moment loses only requests that were never acknowledged, and those are retried
by the sender. The kill test in milestone 8 checks this with a load generator that records every
acknowledged span id and compares the list with what is stored.

**Idempotent spans.** The spans table uses `ReplacingMergeTree` ordered by `(project_id, trace_id,
span_id)`. ClickHouse removes duplicates only when it merges parts, so every query that counts or sums
deduplicates itself (`argMax` by ingest time, or `FINAL` on small trace-scoped reads). Batch-level
`insert_deduplication_token` also stops a retried identical batch from being written twice. A test sends
every batch twice and in a shuffled order and checks the counts and sums are unchanged.

**Late and out-of-order spans.** Nothing assumes the parent arrives first. The tree is built at read time
from `parent_span_id`. A span whose parent never arrived is shown under a "missing parent" node, and the
trace view says how many spans are orphaned. Trace summaries (root name, duration, total tokens, cost,
error) come from a materialized view that aggregates by trace, so a late span updates them. The eval runner
treats a trace as settled when no span has arrived for it for 60 seconds (configurable).

### 4.1 GenAI semantic conventions

The OpenTelemetry GenAI conventions are still marked Development and have renamed fields between
releases (for example prompt and completion content moved from span events to `gen_ai.input.messages`
and `gen_ai.output.messages`). The ingest maps a pinned semconv version plus the older names it knows to
typed columns: `gen_ai.operation.name`, `gen_ai.provider.name` (and the older `gen_ai.system`),
`gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`,
`gen_ai.usage.output_tokens`, `gen_ai.tool.name`, `gen_ai.agent.name`. Unknown attributes are kept in a map
column. The pinned version and the mapping table are in one file with tests, so following a rename is a
one-file change. The exact version is checked against the official repository at build time.

**Cost** is computed at read time: tokens times a price table in the repo, with the model, the price, the
source URL and the date for each row. A model with no price shows "no price", never zero.

## 5. Storage: ClickHouse for spans, Postgres for the rest, decided by measurement

Spans are append-heavy, wide, and read in two ways: one whole trace by id, and scans that filter and
aggregate over millions of rows (cost by model per day, p95 latency by span name, search by attribute).
That second pattern suits a column store. Datasets, runs, keys and labels are small, relational and need
transactions, which suits Postgres.

That is a hypothesis, and running two databases has a real cost. So milestone 3 measures it:

- the same span schema in Postgres 17 (daily partitions, `jsonb` attributes with a GIN index, B-tree on
  trace id) and in ClickHouse;
- 1 million and 10 million generated spans with realistic shapes (trace depth, attribute sizes, token
  counts taken from the recorded invoice-audit-agent traces);
- measured: sustained insert rate, bytes on disk per span, p50/p95 for five queries the UI and evals
  actually run (trace by id, attribute search, cost by model per day, p95 latency by span name, run
  comparison join).

The result and the hardware go to `results/storage-<date>.json` and a table in this file. If Postgres is
good enough at this scale, the design switches to Postgres only and says so. The decision follows the
numbers either way.

### Result (milestone 3, measured 2026-12-14)

Same 5,000-row batches into both; 4 vCPU cloud VM, Postgres 16 (not 17: the session's version) with
shared_buffers 2 GB, ClickHouse 26.11 in Docker, one run each, synthetic spans (`bench/storage_compare.py`,
raw files `results/storage-*.json`). Postgres does not enforce uniqueness here, which favours it.

| 10 million spans | Postgres | ClickHouse |
|---|---|---|
| insert, spans/s | 64,700 | 88,600 |
| bytes per span on disk | 966 | 148 |
| trace by id, p50 / p95 ms | 0.8 / 1.7 | 17.6 / 27.2 |
| attribute search, p50 / p95 ms | 55 / 139 | 2,483 / 3,303 |
| cost by model per day, p50 ms | 5,608 | 590 |
| p95 latency by span name, p50 ms | 6,812 | 791 |
| run comparison join, p50 ms | 2,951 | 296 |

At 1 million spans the picture is the same, with smaller gaps (`results/storage-*-1000000-*.json`).

Decision: keep both. ClickHouse is 7 to 10 times faster on the aggregations and 6.5 times smaller, which is
what cost and latency views need. Postgres is 20 to 40 times faster on a single trace and on attribute search,
because of its B-tree and GIN indexes. Both are fast enough for a trace page. The weak spot is attribute and text
search in ClickHouse: a scan, 2.5 s at 10 million spans. The UI always bounds the time range, which limits it;
a skip index or a materialised attribute table is the next step if that is too slow. Postgres only would be
acceptable below roughly 1 million spans, where every query here stays under 1 s.

Rejected: Jaeger or Tempo as the store (no SQL for evals and cost), Elasticsearch/OpenSearch (heavy, weak
for aggregations by comparison), TimescaleDB (a fair middle option, but it is still row storage with
compression bolted on; can be added to the comparison if time allows).

## 6. Retention and redaction

**Retention.** Each project has a retention period in days. ClickHouse uses a `TTL` on the day partition, so
old data goes by dropping whole parts. Spans that a dataset item points to are copied into the dataset
(input, output, the relevant attributes) at creation time, so datasets survive the retention of their
source traces. A nightly job removes old rows in Postgres. Tests use a short TTL and check the rows go.

**Redaction**, applied in the receiver before anything is queued:

- drop attributes whose key matches a project rule (defaults: `authorization`, `cookie`, `password`,
  `api_key`, `secret`);
- replace values matching patterns (defaults: API keys such as `sk-...`, bearer tokens, email addresses,
  card-like numbers checked with Luhn, Indian PAN and GSTIN optionally) with a typed placeholder;
- a project switch to keep no message content at all, only its length and a hash.

A test sends spans with planted secrets and then scans every ClickHouse column and the logs for them.

## 7. Evaluations

**Datasets.** A dataset version is an immutable list of items. Each item has an input, an optional
reference answer, metadata, and the trace and span it came from. Versions are content-addressed (hash of
the sorted items). Items are added from the trace search ("add these 40 traces") or by file upload. Editing
makes a new version; old runs stay attached to the version they used.

**One interface for every check.**

```python
class Evaluator(Protocol):
    name: str
    version: str          # changes when the logic or prompt changes
    kind: Literal["code", "judge"]
    def score(self, item: Item, output: Output, trace: Trace | None) -> Score: ...

# Score: value in [0, 1], passed: bool | None, explanation: str, cost and latency for judges
```

Code checks shipped: exact match, JSON schema valid, field-level precision/recall/F1 against the reference
(fits invoice extraction), numeric tolerance, regex, tool-call sequence, latency and cost budgets.

Judge checks: a rubric prompt and a schema-constrained answer (pass/fail plus a reason). Providers: an
OpenAI-compatible local server (llama.cpp), a hosted API when a key is given, and a recorded provider that
replays stored answers by request hash so CI and tests run without any model. Judge answers are cached by
(evaluator version, item, output).

**Confidence intervals.** Per evaluator: Wilson interval for pass rates, bootstrap (10,000 resamples,
percentile, fixed seed and stored) for means. Tests compare these against scipy on known cases.

**Checking the judge against people.** The UI has a labelling screen: show item, output and rubric, the
person answers pass/fail without seeing the judge's answer. Agreement is reported as true positive rate,
true negative rate and Cohen's kappa with a bootstrap interval, per judge version. The gate can refuse to
use a judge whose agreement on its labelled set is below a set level.

Honest limit: the cloud builds cannot produce human labels. The build ships the screen, the maths and a
set of about 150 items to label, and adds "label the judge set" to the lead's list in STATE.md. Until the
owner labels them, the README reports judge agreement as pending. Labels derived from ground truth (the
synthetic invoices have known correct fields) are reported separately and called what they are.

## 8. Release gate

```
ate gate --dataset invoices@v3 --baseline run_123 --candidate run_456 \
         --metric field_f1 --margin 0.02 --alpha 0.05
```

- Both runs must use the same dataset version and evaluator versions, or the gate refuses.
- **Paired comparison.** Each item is scored for both versions, so the gate works on per-item differences.
  For pass/fail metrics: exact McNemar test on the discordant pairs. For continuous metrics: paired
  bootstrap interval of the mean difference.
- **Decision.** Fail when the one-sided upper bound of (candidate - baseline) is below `-margin`: the data
  says it is worse by more than the allowed amount. Pass when the lower bound is above `-margin`.
  Otherwise "inconclusive", which by default passes with a warning and the number of items that would be
  needed; a flag makes it fail instead.
- **Several metrics** are corrected with Holm's method.
- **Repeated samples.** For non-deterministic agents the runner can run each item k times; the item's
  score is the mean of its samples, so the pairing still holds.

Proof that it works, both in the repo and rerunnable:

1. **False alarms.** An A/A simulation: compare a run with a re-run of the same version, many times on
   resampled data. The fraction that fails must be at or below alpha within its sampling error.
2. **Catches a real drop.** A deliberately worse invoice-audit-agent: its rules reader with the date and
   GSTIN patterns removed (runs without a model). The gate must fail it on the recorded dataset; the
   README shows the CLI output.
3. **Power.** Simulated drops of 1, 2, 5 and 10 points at 100, 300 and 1000 items: how often the gate
   catches each. Reported as a table, so a reader sees what the gate can and cannot detect.

**GitHub Action.** A composite action in this repo that installs the CLI, runs the gate, writes the result
table to the job summary and sets the exit code. It reads a server URL and an API token from the caller's
secrets. Our own CI runs it against a server started in the job, with actions pinned to commit SHAs.

## 9. UI

Next.js and TypeScript, server-rendered pages calling the API.

- **Traces**: search by time, status, model, span name, attribute key/value, and text in inputs/outputs
  (when content is kept). Columns: start, root name, duration, tokens, cost, errors.
- **Trace view**: tree on the left, timeline on the right with bars on a shared time axis, the selected
  span's attributes, messages and events. Orphans are marked. Collapsible for traces with thousands of
  spans; the tree is virtualised.
- **Datasets** and **runs**: items, scores, intervals, filter to failures.
- **Run comparison**: per-metric difference with its interval, the gate decision, and the items that got
  worse first, each linking to both traces.
- **Labelling** screen (section 7).

Design rules from RULES.md apply: one type scale, a small palette with roles (one accent, one colour each
for error, warning and success), proper empty/loading/error states, keyboard navigation in the tree,
WCAG AA, tested at 390, 820 and 1440 px with Playwright and axe.

Rejected: a single-page app with a separate design system (more code for the same screens), Grafana
dashboards as the UI (cannot do datasets, labelling or comparisons).

## 10. SDKs and dogfooding

Both SDKs are thin layers over the official OpenTelemetry SDKs, so anything they record can also go to any
other OTLP backend.

- **Python `agent-trace-evals`**: `configure(endpoint, key)`, a `@trace_agent` / `@trace_tool` decorator,
  helpers that set GenAI attributes on a model call, and `run_dataset(dataset, fn)` that runs an agent
  version over a dataset and uploads outputs as a run.
- **TypeScript `@agent-trace-evals/sdk`**: the same functions where they make sense.
- A contract test runs both SDKs against a test receiver and checks they produce the same span shapes.

**Dogfood on invoice-audit-agent.** That project already exports OTLP over HTTP and sets GenAI attributes on
its model spans. The build records its traces from the evaluation run on its synthetic invoices (rules
reader, and the recorded model answers where they exist) into an OTLP JSON fixture, which the demo seed
loads. They are labelled in the UI and README as recorded and synthetic. Nothing from DL-GenAI-Project is
used.

## 11. Measurements

| What | How | Where |
|---|---|---|
| Spans per second | load generator with pre-encoded OTLP batches, rising rate until 503s appear; sustained rate with p95 ack under 250 ms | `results/load-<date>.json` |
| p95 ingest latency | client-side, from send to acknowledgement, at 50% and 80% of the sustained rate | same |
| p95 query latency | the five storage queries and the UI's trace list and trace view, at 1M and 10M spans | `results/query-<date>.json` |
| Data loss on kill | SIGKILL the ingest process 20 times at random moments under load; acknowledged span ids versus stored | `results/kill-<date>.json` |
| Storage comparison | section 5 | `results/storage-<date>.json` |
| Gate false alarm rate and power | section 8 | `results/gate-<date>.json` |

Every file records the date, the machine, the commit and the command. The README quotes only these files.

## 12. Risks

| Risk | What we do |
|---|---|
| Python decoding is the throughput limit | measure first; run several ingest processes; protobuf decode with the C++ upb backend. Report the number we get, not a target |
| ClickHouse needs memory and makes CI slow | small memory settings in compose; CI uses one ClickHouse service and stays under 10 minutes |
| Deduplication in ClickHouse is eventual | every aggregate query deduplicates; a test runs with merges disabled |
| GenAI conventions keep changing | pinned version plus old-name mapping in one tested file |
| The storage comparison favours Postgres | then use Postgres only and write that down |
| Gate statistics misused (peeking, many metrics) | paired tests, Holm correction, "inconclusive" state, the A/A test in CI |
| No human labels during the build | ship the tooling, ask the owner, report as pending |
| A local judge model is weak | the judge-versus-labels agreement shows it; the gate can refuse a weak judge |
| UI scope grows | the five screens in section 9 only |

## 13. Milestones

Each milestone ends with its check passing from a fresh clone.

| # | Milestone | Check |
|---|---|---|
| 1 | Skeleton: compose with Postgres, ClickHouse, ingest, API, web; health endpoints, structured logs, metrics; lint, types and CI | fresh clone `docker compose up` gives healthy services; CI green with pinned actions and read-only permissions |
| 2 | Ingest: OTLP protobuf and JSON, keys, validation with partial success, GenAI mapping, redaction, queue, batch writer, ack after commit, 503 with Retry-After | tests for duplicates, shuffled order, late spans, orphan spans, oversized and gzip-bomb bodies, bad keys, planted secrets; the official Python OTel exporter sends to it end to end |
| 3 | Storage comparison, Postgres only versus ClickHouse | `results/storage-*.json` exists, section 5 has the table and the decision |
| 4 | Query API and UI: trace list and search, trace tree with timeline, cost | Playwright tests on seeded traces at 390/820/1440 px with axe, keyboard tree navigation |
| 5 | SDKs and dogfood fixture from invoice-audit-agent | both SDK contract tests pass; the fixture loads and renders |
| 6 | Datasets, evaluators, runs, confidence intervals | intervals match scipy on known cases; dataset versions are immutable (test); a run over the fixture dataset produces scores |
| 7 | Judge checks and human labels | judge with the recorded provider in tests; agreement maths tested; labelling screen e2e test; owner task added to STATE.md |
| 8 | Release gate CLI and GitHub Action, run comparison screen | A/A false-alarm rate at or below alpha within error; the worse invoice-audit-agent fails the gate; the Action runs in this repo's CI |
| 9 | Load, latency and kill measurements | `results/load-*`, `query-*`, `kill-*` exist; zero acknowledged spans lost, or the loss explained |
| 10 | Retention, README with screenshots and diagram, everything under "Done means" | retention test passes; README numbers each point to a file in `results/` |

## 14. What failed or changed

- The UI is plain ES modules and CSS served by the API, not Next.js: no node service, no build step in the
  image (package downloads inside `docker build` are blocked in the build session), one process fewer.
- OTLP/JSON ids: the first ingest read them as base64 (protobuf's JSON mapping); the official JS exporter sends
  hex, as the OTLP spec says. Found by the TypeScript SDK contract test; fixed in `decode.py`.
- Postgres 16, not 17, in the measurement (what the session has).
- CI ran for the first time on 2026-12-14 (`claude/ci`) and passed at once: backend, SDKs, browser tests and the
  compose job, which builds the images, starts the stack, sends a span and runs the release gate through the
  Action against recorded invoice-audit-agent runs (identical run passes, the rules reader fails).
- The semconv pin was 1.37.0 and unchecked; the installed package now has schema 1.45.0 and a test checks every
  mapped attribute name against it (`backend/tests/test_semconv.py`).
- Not done: a judge set with human labels. It needs model answers (no key in the build) and a person to label, so
  judge agreement stays pending in the README.
