import assert from "node:assert/strict";
import { test } from "node:test";
import { InMemorySpanExporter } from "@opentelemetry/sdk-trace-base";
import { configure, modelCall, runDataset, traceAgent, traceTool } from "../src/index.js";

const exporter = new InMemorySpanExporter();
configure({ exporter, serviceName: "t" });
const spans = () => Object.fromEntries(exporter.getFinishedSpans().map((s) => [s.name, s]));

test("agent, tool and model call form a tree with GenAI attributes", async () => {
  exporter.reset();
  const lookup = traceTool("lookup", (x: number) => x * 2);
  const agent = traceAgent("auditor", async (x: number) => {
    await modelCall("claude-sonnet-5-5", "anthropic", (rec) =>
      rec({ inputTokens: 10, outputTokens: 3, inputMessages: [{ role: "user", content: "secret" }] }),
    );
    return lookup(x);
  });
  assert.equal(await agent(4), 8);
  const s = spans();
  assert.deepEqual(Object.keys(s).sort(), ["chat claude-sonnet-5-5", "execute_tool lookup", "invoke_agent auditor"]);
  const root = s["invoke_agent auditor"];
  assert.equal(root.attributes["gen_ai.operation.name"], "invoke_agent");
  assert.equal(root.parentSpanContext, undefined);
  const chat = s["chat claude-sonnet-5-5"];
  assert.equal(chat.parentSpanContext?.spanId, root.spanContext().spanId);
  assert.equal(chat.attributes["gen_ai.usage.input_tokens"], 10);
  assert.equal(chat.attributes["gen_ai.provider.name"], "anthropic");
  assert.equal(chat.attributes["gen_ai.input.messages"], undefined); // content is opt-in
  assert.equal(s["execute_tool lookup"].attributes["gen_ai.tool.name"], "lookup");
});

test("errors mark the span and propagate", async () => {
  exporter.reset();
  const boom = traceTool("boom", () => {
    throw new TypeError("bad");
  });
  await assert.rejects(() => boom(), /bad/);
  const s = exporter.getFinishedSpans()[0];
  assert.equal(s.status.code, 2);
  assert.match(s.status.message ?? "", /TypeError: bad/);
  assert.equal(s.events[0].name, "exception");
});

test("runDataset links items and survives a crash", async () => {
  exporter.reset();
  const out = await runDataset(
    [{ id: "1", input: "a" }, { id: "2", input: "bad" }, { id: "3", input: "c" }],
    (x) => {
      if (x === "bad") throw new Error("x");
      return String(x).toUpperCase();
    },
  );
  assert.deepEqual(out, { "1": "A", "3": "C" });
  const sp = exporter.getFinishedSpans();
  assert.deepEqual(sp.map((x) => x.attributes["ate.item.id"]), ["1", "2", "3"]);
  assert.equal(sp[1].status.code, 2);
});

test("configure needs endpoint and key", () => {
  assert.throws(() => configure({}), /endpoint and key/);
});
