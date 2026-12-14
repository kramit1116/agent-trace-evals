import { configure, flush, modelCall, traceAgent, traceTool } from "../typescript/dist/index.js";

configure({ endpoint: process.argv[2], key: process.argv[3], serviceName: "contract" });
const lookup = traceTool("lookup", (x) => x * 2);
const agent = traceAgent("auditor", async (x) => {
  await modelCall("claude-sonnet-5-5", "anthropic", (rec) => rec({ inputTokens: 10, outputTokens: 3 }));
  return lookup(x);
});
await agent(4);
await flush();
