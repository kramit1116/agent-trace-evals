// Browser tests: start the real API on seeded data, then drive it with Chromium at three widths and run axe on every page.
import assert from "node:assert/strict";
import { spawn, execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdirSync, readFileSync } from "node:fs";
import { after, before, describe, test } from "node:test";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const axeSource = readFileSync(require.resolve("axe-core/axe.min.js"), "utf8");

const PORT = 18080, KEY = "ui-test-key-0123456789", BASE = `http://127.0.0.1:${PORT}`;
const env = {
  ...process.env, ATE_ROLE: "api", API_KEYS: `demo:${KEY}`, CLICKHOUSE_DATABASE: "ate_e2e",
  CLICKHOUSE_URL: process.env.CLICKHOUSE_URL || "http://localhost:8123",
  CLICKHOUSE_PASSWORD: process.env.CLICKHOUSE_PASSWORD || "dev-only-password",
  POSTGRES_DSN: process.env.POSTGRES_DSN || "postgresql://ate:ate@localhost/ate_e2e",
};
const backend = new URL("../backend/", import.meta.url).pathname;
const SHOTS = process.env.SHOTS; // directory for screenshots, optional
let server, browser;

async function api(path, body) {
  const r = await fetch(BASE + path, { method: body ? "POST" : "GET", headers: { authorization: `Bearer ${KEY}`, "content-type": "application/json" }, body: body && JSON.stringify(body) });
  if (!r.ok) throw new Error(`${path}: ${r.status} ${await r.text()}`);
  return r.json();
}

before(async () => {
  execFileSync("uv", ["run", "python", "-c", "import psycopg,os;c=psycopg.connect(os.environ['POSTGRES_DSN'].rsplit('/',1)[0]+'/postgres',autocommit=True)\ntry: c.execute('create database ate_e2e')\nexcept Exception: pass"], { cwd: backend, env });
  execFileSync("uv", ["run", "python", "-c", "import psycopg,os;c=psycopg.connect(os.environ['POSTGRES_DSN'],autocommit=True);c.execute('drop schema public cascade;create schema public')"], { cwd: backend, env });
  execFileSync("uv", ["run", "python", "-c", "import os,clickhouse_connect as c;x=c.get_client(host='localhost',password=os.environ['CLICKHOUSE_PASSWORD']);x.command('drop database if exists ate_e2e')"], { cwd: backend, env });
  server = spawn("uv", ["run", "uvicorn", "ate.main:api_app", "--port", String(PORT), "--log-level", "warning"], { cwd: backend, env, stdio: "inherit" });
  for (let i = 0; i < 100; i++) { try { if ((await fetch(BASE + "/healthz")).ok) break; } catch { /* not up yet */ } await new Promise((r) => setTimeout(r, 300)); }
  execFileSync("uv", ["run", "python", "-m", "ate.seed"], { cwd: backend, env });
  // a dataset and two runs: the candidate loses 12 of 60 passes
  const items = Array.from({ length: 60 }, (_, i) => ({ id: `inv-${i}`, input: `invoice ${i}`, reference: { total: i } }));
  const { dataset } = await api("/api/datasets", { name: "invoices", items });
  const score = (ok, why) => Object.fromEntries(items.map((it, i) => [it.id, { value: ok(i) ? 1 : 0, passed: ok(i), explanation: ok(i) ? "" : why }]));
  await api("/api/runs", { dataset, label: "baseline", versions: { field_f1: "1" }, scores: { field_f1: score(() => true, "") } });
  await api("/api/runs", { dataset, label: "worse reader", versions: { field_f1: "1" }, scores: { field_f1: score((i) => i >= 12, "date field missing") } });
  const tasks = Array.from({ length: 3 }, (_, i) => ({ item_key: `t${i}`, payload: { rubric: "The answer names the vendor.", input: `invoice ${i}`, output: `Vendor ACME ${i}` }, judge_pass: i !== 1 }));
  await fetch(`${BASE}/api/labels/tasks?judge_name=vendor&judge_version=1`, { method: "POST", headers: { authorization: `Bearer ${KEY}`, "content-type": "application/json" }, body: JSON.stringify(tasks) });
  browser = await chromium.launch();
});
after(async () => { await browser?.close(); server?.kill("SIGTERM"); });

const WIDTHS = [[390, 844], [820, 1180], [1440, 900]];

async function open(width, height, hash) {
  const ctx = await browser.newContext({ viewport: { width, height }, deviceScaleFactor: SHOTS ? 2 : 1 });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  await page.goto(BASE + "/");
  await page.evaluate((k) => sessionStorage.setItem("ate.key", k), KEY);
  await page.goto(BASE + "/#" + hash);
  return { page, ctx, errors };
}

async function axe(page) {
  await page.evaluate(axeSource);
  const r = await page.evaluate(async () => await window.axe.run(document, { runOnly: ["wcag2a", "wcag2aa", "wcag21aa"] }));
  return r.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).slice(0, 3).join(" | ")}`);
}
async function shot(page, name, w) {
  if (!SHOTS) return;
  mkdirSync(SHOTS, { recursive: true });
  await page.screenshot({ path: `${SHOTS}/${name}-${w}.png`, fullPage: false });
}

describe("pages at 390, 820 and 1440 px", () => {
  for (const [w, h] of WIDTHS) {
    test(`login, traces, trace view, cost, runs, compare, labels @${w}`, async () => {
      // the login screen first, with no key
      const ctx = await browser.newContext({ viewport: { width: w, height: h } });
      const p = await ctx.newPage();
      await p.goto(BASE + "/");
      await p.getByRole("heading", { name: "Sign in" }).waitFor();
      assert.deepEqual(await axe(p), []);
      await p.getByLabel("API key").fill("wrong-key");
      await p.getByRole("button", { name: "Continue" }).click();
      await p.getByRole("alert").waitFor(); // a rejected key is reported and returns to the login form
      await ctx.close();

      const { page, ctx: c2, errors } = await open(w, h, "/traces");
      await page.getByRole("link", { name: "invoke_agent auditor" }).first().waitFor();
      assert.ok((await page.locator("tbody tr").count()) >= 20, "seeded traces are listed");
      assert.deepEqual(await axe(page), []);
      await shot(page, "traces", w);
      // filter to traces with a failing tool
      await page.getByLabel("Status").selectOption("error");
      await page.getByRole("button", { name: "Search" }).click();
      await page.waitForFunction(() => document.querySelectorAll("tbody tr").length > 0 && document.querySelectorAll("tbody tr").length < 10);
      assert.ok((await page.locator(".tag.bad").count()) > 0);
      // an empty result has its own state
      await page.getByLabel("Text in content").fill("zzzz-nothing");
      await page.getByRole("button", { name: "Search" }).click();
      await page.getByText("No traces match").waitFor();
      assert.deepEqual(await axe(page), []);

      await page.goto(BASE + "/#/traces");
      await page.getByRole("link", { name: "invoke_agent auditor" }).first().click();
      await page.getByRole("tree", { name: "Spans" }).waitFor();
      assert.deepEqual(await axe(page), []);
      await shot(page, "trace", w);
      // keyboard navigation in the tree
      const items = page.getByRole("treeitem");
      await items.first().focus();
      await page.keyboard.press("ArrowDown");
      const sel = await page.locator("[role=treeitem][aria-selected=true] > .node").first().innerText();
      assert.match(sel, /chat/);
      await page.keyboard.press("End");
      assert.notEqual(await page.locator("[role=treeitem][aria-selected=true] > .node").first().innerText(), sel);
      assert.ok((await page.locator(".bar-span").count()) >= 3, "timeline bars are drawn");

      for (const [hash, heading] of [["/costs", "Cost by model"], ["/runs", "Runs"], ["/labels", "Label judge answers"]]) {
        await page.goto(BASE + "/#" + hash);
        await page.getByRole("heading", { name: heading }).waitFor();
        await page.waitForTimeout(300);
        assert.deepEqual(await axe(page), [], hash);
        await shot(page, hash.slice(1), w);
      }
      await page.goto(BASE + "/#/compare?base=1&cand=2");
      await page.getByText("Gate: FAIL").waitFor();
      assert.ok((await page.getByText("date field missing").count()) > 0);
      assert.deepEqual(await axe(page), []);
      await shot(page, "compare", w);
      assert.deepEqual(errors, []);
      await c2.close();
    });
  }
});

test("labelling never shows the judge's verdict and finishes", async () => {
  const { page, ctx } = await open(1440, 900, "/labels?judge=vendor&version=1");
  for (let i = 0; i < 3; i++) {
    await page.getByText(`Item ${i + 1} of 3`).waitFor(); // wait for the next item, not the old button
    assert.equal(await page.getByText(/judge said|judge passed/i).count(), 0);
    await page.getByRole("button", { name: "Meets the rubric" }).click();
  }
  await page.getByText("All 3 items are labelled").waitFor();
  const a = await api("/api/judges/agreement?judge_name=vendor&judge_version=1");
  assert.equal(a.n, 3);
  await ctx.close();
});

test("an unknown trace shows an error with a way back", async () => {
  const { page, ctx } = await open(820, 900, "/traces/" + "0".repeat(32));
  await page.getByRole("alert").waitFor();
  await page.getByRole("link", { name: "Back to traces" }).click();
  await page.getByRole("heading", { name: "Traces" }).waitFor();
  await ctx.close();
});
