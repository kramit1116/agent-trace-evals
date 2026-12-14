// No framework: a hash router and a tiny element helper. All text goes through textContent, never innerHTML.
const main = document.getElementById("main");
const KEY = "ate.key";
let loginNote = "";
const getKey = () => { try { return sessionStorage.getItem(KEY) || ""; } catch { return ""; } };
const setKey = (k) => { try { k ? sessionStorage.setItem(KEY, k) : sessionStorage.removeItem(KEY); } catch { /* private mode */ } };

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === false || v == null) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return el;
}

async function api(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { ...(opts.headers || {}), authorization: `Bearer ${getKey()}`, "content-type": "application/json" } });
  if (r.status === 401) { setKey(""); loginNote = "That key was not accepted. Check it and try again."; route(); throw new Error("Key rejected"); }
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || `Request failed (${r.status})`);
  return body;
}

const fmtDur = (ns) => ns >= 1e9 ? `${(ns / 1e9).toFixed(2)} s` : ns >= 1e6 ? `${(ns / 1e6).toFixed(0)} ms` : `${(ns / 1e3).toFixed(0)} µs`;
const fmtUsd = (x) => x == null ? "unknown" : x === 0 ? "$0" : x < 0.01 ? `$${x.toFixed(4)}` : `$${x.toFixed(2)}`;
const fmtTime = (ns) => new Date(ns / 1e6).toISOString().replace("T", " ").slice(0, 19);
const state = (msg, cls = "") => h("div", { class: `state ${cls}`, role: cls === "error" ? "alert" : "status" }, msg);

function login() {
  const input = h("input", { id: "key", type: "password", autocomplete: "off", required: true });
  main.replaceChildren(h("form", { class: "login", onsubmit: (e) => { e.preventDefault(); setKey(input.value.trim()); route(); } },
    h("h1", {}, "Sign in"),
    h("p", { class: "muted" }, "Enter an API key for your project. It stays in this tab only."),
    loginNote ? h("p", { class: "state error", role: "alert" }, loginNote) : null,
    h("label", { for: "key" }, "API key", input), h("button", { type: "submit" }, "Continue")));
  loginNote = "";
  input.focus();
}

// ---------- trace list ----------
async function tracesPage(params) {
  const f = Object.fromEntries(params);
  const offset = Number(f.offset || 0);
  main.replaceChildren(h("h1", {}, "Traces"));
  const field = (name, label, type = "text", opts = []) => {
    const el = opts.length
      ? h("select", { id: name, name }, ...opts.map(([v, t]) => h("option", { value: v, selected: (f[name] || "") === v }, t)))
      : h("input", { id: name, name, type, value: f[name] || "", autocomplete: "off" });
    return h("label", { for: name }, label, el);
  };
  const form = h("form", { class: "filters", onsubmit: (e) => {
    e.preventDefault();
    const q = new URLSearchParams([...new FormData(form)].filter(([, v]) => v));
    location.hash = `#/traces?${q}`;
  } },
    field("status", "Status", "text", [["", "Any"], ["ok", "No errors"], ["error", "Has an error"]]),
    field("model", "Model"), field("name", "Span name"), field("text", "Text in content"),
    field("attr_key", "Attribute key"), field("attr_value", "Attribute value"),
    field("since_hours", "Last (hours)", "number"),
    h("button", { type: "submit" }, "Search"));
  const out = h("div", { "aria-live": "polite" }, state("Loading traces…"));
  main.append(form, out);
  try {
    const q = new URLSearchParams(Object.entries(f).filter(([k, v]) => v && k !== "offset"));
    q.set("offset", offset);
    const { traces, limit } = await api(`/api/traces?${q}`);
    if (!traces.length) { out.replaceChildren(state(offset ? "No more traces." : "No traces match. Widen the time range or clear a filter.")); return; }
    const rows = traces.map((t) => h("tr", {},
      h("td", {}, h("a", { href: `#/traces/${t.trace_id}` }, t.root_name || "(no root span)")),
      h("td", { class: "mono" }, fmtTime(t.start_ns)),
      h("td", { class: "num" }, fmtDur(t.duration_ns)),
      h("td", { class: "num" }, t.spans),
      h("td", { class: "num" }, (t.input_tokens + t.output_tokens).toLocaleString("en-US")),
      h("td", { class: "num" }, fmtUsd(t.cost_usd)),
      h("td", {}, t.errors ? h("span", { class: "tag bad" }, `${t.errors} error${t.errors > 1 ? "s" : ""}`) : h("span", { class: "tag ok" }, "ok"),
        t.orphans ? h("span", { class: "tag warn", title: "Some spans point at a parent that has not arrived" }, " incomplete") : null)));
    out.replaceChildren(
      h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Scrollable table" }, h("table", {},
        h("caption", { class: "sr" }, "Traces, newest first"),
        h("thead", {}, h("tr", {}, ...[["Root span", ""], ["Started (UTC)", ""], ["Duration", "num"], ["Spans", "num"], ["Tokens", "num"], ["Cost", "num"], ["Status", ""]].map(([t, c]) => h("th", { scope: "col", class: c }, t)))),
        h("tbody", {}, rows))),
      h("div", { class: "pager" },
        h("button", { class: "ghost", type: "button", disabled: offset === 0, onclick: () => { const p = new URLSearchParams(location.hash.split("?")[1] || ""); p.set("offset", Math.max(0, offset - limit)); location.hash = `#/traces?${p}`; } }, "Newer"),
        h("button", { class: "ghost", type: "button", disabled: traces.length < limit, onclick: () => { const p = new URLSearchParams(location.hash.split("?")[1] || ""); p.set("offset", offset + limit); location.hash = `#/traces?${p}`; } }, "Older"),
        h("span", { class: "muted" }, `Showing ${offset + 1} to ${offset + traces.length}`)));
  } catch (e) { out.replaceChildren(state(e.message, "error")); }
}

// ---------- trace view ----------
function flatten(nodes, depth = 0, out = []) {
  for (const n of nodes) { out.push({ n, depth }); flatten(n.children, depth + 1, out); }
  return out;
}

async function tracePage(id) {
  main.replaceChildren(h("h1", {}, "Trace"), state("Loading trace…"));
  let t;
  try { t = await api(`/api/traces/${id}`); } catch (e) { main.replaceChildren(h("h1", {}, "Trace"), state(e.message, "error"), h("p", {}, h("a", { href: "#/traces" }, "Back to traces"))); return; }
  const all = flatten(t.roots);
  const end = t.start_ns + Math.max(t.duration_ns, 1);
  let selected = all[0].n;
  const detail = h("div", { class: "detail", "aria-live": "polite" });
  const treeEl = h("ul", { class: "tree", role: "tree", "aria-label": "Spans" });
  const lanes = h("div", { role: "img", "aria-label": "Timeline of spans on a shared time axis" });
  const kindOf = (n) => n.operation || "other";

  function renderDetail() {
    const n = selected;
    const attrs = Object.entries(n.attributes);
    detail.replaceChildren(...[
      h("h2", {}, n.name),
      h("dl", { class: "summary" },
        ...[["Duration", fmtDur(n.end_ns - n.start_ns)], ["Status", n.status_code === 2 ? `error${n.status_message ? `: ${n.status_message}` : ""}` : "ok"],
            ["Model", n.response_model || n.request_model || "none"], ["Tokens in / out", `${n.input_tokens ?? "-"} / ${n.output_tokens ?? "-"}`],
            ["Cost", fmtUsd(n.cost_usd)], ["Span id", n.span_id]].map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", { class: k === "Span id" ? "mono" : "" }, v)))),
      n.orphan ? h("p", { class: "tag warn" }, "Its parent span has not arrived (late or lost).") : null,
      attrs.length ? h("pre", { tabindex: "0", "aria-label": "Attributes" }, attrs.map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join("\n")) : h("p", { class: "muted" }, "No other attributes."),
      n.events.length ? h("pre", { tabindex: "0", "aria-label": "Events" }, JSON.stringify(n.events, null, 2)) : null,
    ].filter(Boolean));
  }
  function select(n, focus = false) {
    selected = n;
    for (const li of treeEl.querySelectorAll("[role=treeitem]")) {
      const on = li.dataset.span === n.span_id;
      li.setAttribute("aria-selected", on);
      li.tabIndex = on ? 0 : -1;
      if (on && focus) li.focus();
    }
    renderDetail();
  }
  function build(nodes) {
    return nodes.map((n) => {
      const kids = n.children.length ? build(n.children) : null;
      const li = h("li", { role: "treeitem", "data-span": n.span_id, "aria-expanded": kids ? "true" : false, "aria-selected": "false", tabindex: -1, "aria-label": `${n.name}, ${fmtDur(n.end_ns - n.start_ns)}` },
        h("div", { class: "node", onclick: () => select(n) },
          h("span", { class: `kind ${kindOf(n)}`, "aria-hidden": "true" }), h("span", {}, n.name), h("span", { class: "dur" }, fmtDur(n.end_ns - n.start_ns))),
        kids ? h("ul", { role: "group" }, kids) : null);
      return li;
    });
  }
  treeEl.append(...build(t.roots));
  treeEl.addEventListener("keydown", (e) => {
    const items = [...treeEl.querySelectorAll("[role=treeitem]")].filter((li) => !li.parentElement.closest("[aria-expanded=false]"));
    const cur = items.findIndex((li) => li.dataset.span === selected.span_id);
    const go = (i) => { const li = items[Math.max(0, Math.min(items.length - 1, i))]; select(all.find((x) => x.n.span_id === li.dataset.span).n, true); };
    const li = items[cur];
    if (e.key === "ArrowDown") go(cur + 1);
    else if (e.key === "ArrowUp") go(cur - 1);
    else if (e.key === "Home") go(0);
    else if (e.key === "End") go(items.length - 1);
    else if (e.key === "ArrowRight" && li.getAttribute("aria-expanded") === "false") li.setAttribute("aria-expanded", "true");
    else if (e.key === "ArrowLeft" && li.getAttribute("aria-expanded") === "true") li.setAttribute("aria-expanded", "false");
    else return;
    e.preventDefault();
  });
  for (const { n, depth } of all) {
    const left = ((n.start_ns - t.start_ns) / (end - t.start_ns)) * 100;
    const width = Math.max(((n.end_ns - n.start_ns) / (end - t.start_ns)) * 100, 0.4);
    lanes.append(h("div", { class: "lane" }, h("span", { class: "name", style: `padding-left:${Math.min(depth, 6) * 8}px`, title: n.name }, n.name),
      h("div", { class: "track" }, h("div", { class: `bar-span ${kindOf(n)}${n.status_code === 2 ? " err" : ""}`, style: `left:${left}%;width:${Math.min(width, 100 - left)}%` }))));
  }
  main.replaceChildren(
    h("p", {}, h("a", { href: "#/traces" }, "All traces")),
    h("h1", {}, all[0].n.name),
    h("dl", { class: "summary" }, ...[["Duration", fmtDur(t.duration_ns)], ["Spans", t.spans], ["Errors", t.errors],
      ["Tokens in / out", `${t.input_tokens.toLocaleString("en-US")} / ${t.output_tokens.toLocaleString("en-US")}`], ["Cost", fmtUsd(t.cost_usd)], ["Trace id", t.trace_id]]
      .map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", { class: k === "Trace id" ? "mono" : "" }, v)))),
    h("div", { class: "trace" }, h("div", { class: "panel", tabindex: "0", role: "region", "aria-label": "Span tree" }, treeEl), h("div", { class: "panel", tabindex: "0", role: "region", "aria-label": "Timeline and span details" }, lanes, detail)));
  select(selected);
  treeEl.querySelector("[role=treeitem]").tabIndex = 0;
}

// ---------- costs ----------
async function costsPage() {
  main.replaceChildren(h("h1", {}, "Cost by model"), state("Loading…"));
  try {
    const { rows } = await api("/api/costs");
    if (!rows.length) { main.replaceChildren(h("h1", {}, "Cost by model"), state("No model calls recorded yet.")); return; }
    main.replaceChildren(h("h1", {}, "Cost by model"), h("p", { class: "muted" }, "Prices come from the price table of this server. A model without a price shows as unknown, never as zero."),
      h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Scrollable table" }, h("table", {}, h("thead", {}, h("tr", {}, ...["Day", "Model", "Calls", "Input tokens", "Output tokens", "Cost"].map((x, i) => h("th", { scope: "col", class: i > 1 ? "num" : "" }, x)))),
        h("tbody", {}, rows.map((r) => h("tr", {}, h("td", {}, r.day), h("td", {}, r.model || "(none)"), h("td", { class: "num" }, r.calls), h("td", { class: "num" }, r.input_tokens.toLocaleString("en-US")), h("td", { class: "num" }, r.output_tokens.toLocaleString("en-US")), h("td", { class: "num" }, fmtUsd(r.cost_usd))))))));
  } catch (e) { main.replaceChildren(h("h1", {}, "Cost by model"), state(e.message, "error")); }
}

// ---------- runs and comparison ----------
async function runsPage() {
  main.replaceChildren(h("h1", {}, "Runs"), state("Loading…"));
  try {
    const { runs } = await api("/api/runs");
    if (!runs.length) { main.replaceChildren(h("h1", {}, "Runs"), state("No runs yet. Upload one with the SDK or the API.")); return; }
    const base = h("select", { id: "base" }, ...runs.map((r) => h("option", { value: r.id }, `#${r.id} ${r.label || r.dataset}`)));
    const cand = h("select", { id: "cand" }, ...runs.map((r, i) => h("option", { value: r.id, selected: i === 0 }, `#${r.id} ${r.label || r.dataset}`)));
    if (runs[1]) base.value = runs[1].id;
    main.replaceChildren(h("h1", {}, "Runs"),
      h("form", { class: "filters", onsubmit: (e) => { e.preventDefault(); location.hash = `#/compare?base=${base.value}&cand=${cand.value}`; } },
        h("label", { for: "base" }, "Baseline", base), h("label", { for: "cand" }, "Candidate", cand), h("button", { type: "submit" }, "Compare")),
      h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Scrollable table" }, h("table", {}, h("thead", {}, h("tr", {}, ...["Run", "Label", "Dataset", "Items", "Created"].map((x) => h("th", { scope: "col" }, x)))),
        h("tbody", {}, runs.map((r) => h("tr", {}, h("td", {}, `#${r.id}`), h("td", {}, r.label || ""), h("td", { class: "mono" }, r.dataset), h("td", { class: "num" }, r.items), h("td", { class: "mono" }, r.created_at.slice(0, 19).replace("T", " "))))))));
  } catch (e) { main.replaceChildren(h("h1", {}, "Runs"), state(e.message, "error")); }
}

async function comparePage(params) {
  main.replaceChildren(h("h1", {}, "Run comparison"), state("Comparing…"));
  try {
    const r = await api(`/api/compare?base=${params.get("base")}&cand=${params.get("cand")}`);
    const fixed = (x) => (x === null || !Number.isFinite(x) ? "n/a" : (x >= 0 ? "+" : "") + x.toFixed(3));
    main.replaceChildren(h("p", {}, h("a", { href: "#/runs" }, "All runs")), h("h1", {}, "Run comparison"),
      h("div", { class: "card" }, h("div", { class: `verdict ${r.decision}` }, `Gate: ${r.decision.toUpperCase()}`),
        h("p", { class: "muted" }, `Dataset ${r.dataset}. Allowed drop ${r.margin}, significance ${r.alpha}, item-by-item comparison of run #${r.base} against #${r.cand}.`),
        ...r.warnings.map((w) => h("p", { class: "tag warn" }, w))),
      h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Scrollable table" }, h("table", {}, h("thead", {}, h("tr", {}, ...["Metric", "Verdict", "Items", "Baseline", "Candidate", "Difference", "Interval", "p (Holm)"].map((x, i) => h("th", { scope: "col", class: i > 1 && i !== 6 ? "num" : "" }, x)))),
        h("tbody", {}, r.metrics.map((m) => h("tr", {}, h("td", {}, m.metric), h("td", {}, h("span", { class: `tag ${m.decision === "pass" ? "ok" : m.decision === "fail" ? "bad" : "warn"}` }, m.decision)),
          h("td", { class: "num" }, m.n), h("td", { class: "num" }, m.baseline_mean.toFixed(3)), h("td", { class: "num" }, m.candidate_mean.toFixed(3)), h("td", { class: "num" }, fixed(m.mean_diff)),
          h("td", { class: "mono" }, `[${fixed(m.lower)}, ${fixed(m.upper)}]`), h("td", { class: "num" }, m.p_adjusted.toFixed(4))))))),
      h("h2", {}, `Items that got worse (${r.worse_items.length})`),
      r.worse_items.length ? h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Scrollable table" }, h("table", {}, h("thead", {}, h("tr", {}, ...["Item", "Metric", "Baseline", "Candidate", "Why (candidate)"].map((x) => h("th", { scope: "col" }, x)))),
        h("tbody", {}, r.worse_items.slice(0, 100).map((w) => h("tr", {}, h("td", { class: "mono" }, w.item), h("td", {}, w.metric), h("td", { class: "num" }, w.baseline.toFixed(2)), h("td", { class: "num" }, w.candidate.toFixed(2)), h("td", {}, w.candidate_detail.explanation || "")))))) : state("No item scored lower."));
  } catch (e) { main.replaceChildren(h("h1", {}, "Run comparison"), state(e.message, "error"), h("p", {}, h("a", { href: "#/runs" }, "All runs"))); }
}

// ---------- labelling ----------
async function labelsPage(params) {
  const judge = params.get("judge") || "", ver = params.get("version") || "";
  main.replaceChildren(h("h1", {}, "Label judge answers"));
  if (!judge) {
    const j = h("input", { id: "j", required: true }), v = h("input", { id: "v", required: true });
    main.append(h("p", { class: "muted" }, "You see the item and the answer, and say whether it meets the rubric. The judge's own verdict is hidden until you have answered."),
      h("form", { class: "filters", onsubmit: (e) => { e.preventDefault(); location.hash = `#/labels?judge=${encodeURIComponent(j.value)}&version=${encodeURIComponent(v.value)}`; } },
        h("label", { for: "j" }, "Judge name", j), h("label", { for: "v" }, "Judge version", v), h("button", { type: "submit" }, "Start")));
    return;
  }
  const box = h("div", { "aria-live": "polite" }, state("Loading next item…"));
  main.append(box);
  async function next() {
    try {
      const t = await api(`/api/labels/next?judge_name=${encodeURIComponent(judge)}&judge_version=${encodeURIComponent(ver)}`);
      if (!t.item_key) { box.replaceChildren(state(t.total ? `All ${t.total} items are labelled. Thank you.` : "No items to label for this judge.")); return; }
      const p = t.payload;
      const answer = async (pass) => { await api("/api/labels", { method: "POST", body: JSON.stringify({ judge, judge_version: ver, item_key: t.item_key, human_pass: pass, labeler: "ui" }) }); next(); };
      box.replaceChildren(h("p", { class: "muted" }, `Item ${t.done + 1} of ${t.total}`),
        h("div", { class: "card" }, h("h2", {}, "Rubric"), h("p", {}, p.rubric || ""), h("h2", {}, "Input"), h("pre", { tabindex: "0" }, typeof p.input === "string" ? p.input : JSON.stringify(p.input, null, 2)),
          p.reference != null ? h("div", {}, h("h2", {}, "Reference"), h("pre", { tabindex: "0" }, typeof p.reference === "string" ? p.reference : JSON.stringify(p.reference, null, 2))) : null,
          h("h2", {}, "Answer to check"), h("pre", { tabindex: "0" }, typeof p.output === "string" ? p.output : JSON.stringify(p.output, null, 2)),
          h("div", { class: "choice" }, h("button", { type: "button", onclick: () => answer(true) }, "Meets the rubric"), h("button", { type: "button", class: "ghost", onclick: () => answer(false) }, "Does not meet it"))));
    } catch (e) { box.replaceChildren(state(e.message, "error")); }
  }
  next();
}

// ---------- router ----------
function route() {
  const [path, qs] = (location.hash.slice(1) || "/traces").split("?");
  const params = new URLSearchParams(qs || "");
  const section = path.split("/")[1] || "traces";
  for (const a of document.querySelectorAll("nav a")) a.toggleAttribute("aria-current", false), a.dataset.nav === section && a.setAttribute("aria-current", "page");
  document.getElementById("signout").hidden = !getKey();
  document.title = `${section[0].toUpperCase()}${section.slice(1)} - agent-trace-evals`;
  if (!getKey()) return login();
  const parts = path.split("/");
  if (section === "traces" && parts[2]) return tracePage(parts[2]);
  if (section === "traces") return tracesPage(params);
  if (section === "costs") return costsPage();
  if (section === "runs") return runsPage();
  if (section === "compare") return comparePage(params);
  if (section === "labels") return labelsPage(params);
  main.replaceChildren(h("h1", {}, "Not found"), h("p", {}, h("a", { href: "#/traces" }, "Go to traces")));
}
document.getElementById("signout").addEventListener("click", () => { setKey(""); route(); });
addEventListener("hashchange", () => { route(); main.focus(); });
route();
