import { context, trace, SpanStatusCode, type Span, type Tracer } from "@opentelemetry/api";
import { AsyncLocalStorageContextManager } from "@opentelemetry/context-async-hooks";
import { OTLPTraceExporter } from "@opentelemetry/exporter-trace-otlp-http";
import { resourceFromAttributes } from "@opentelemetry/resources";
import {
  BasicTracerProvider,
  BatchSpanProcessor,
  SimpleSpanProcessor,
  type SpanExporter,
} from "@opentelemetry/sdk-trace-base";

export interface ConfigureOptions {
  /** Base URL of the ingest, for example http://localhost:4318 */
  endpoint?: string;
  key?: string;
  serviceName?: string;
  /** Replaces the network exporter (tests use an in-memory one). */
  exporter?: SpanExporter;
  /** Message content is recorded only when true: prompts often hold personal data. */
  captureContent?: boolean;
}

let provider: BasicTracerProvider | undefined;
let capture = false;
let contextManagerSet = false;

export function configure(opts: ConfigureOptions): BasicTracerProvider {
  let processor;
  if (opts.exporter) {
    processor = new SimpleSpanProcessor(opts.exporter);
  } else {
    if (!opts.endpoint || !opts.key) throw new Error("endpoint and key are required");
    processor = new BatchSpanProcessor(
      new OTLPTraceExporter({
        url: opts.endpoint.replace(/\/+$/, "") + "/v1/traces",
        headers: { authorization: `Bearer ${opts.key}` },
      }),
    );
  }
  if (!contextManagerSet) {
    context.setGlobalContextManager(new AsyncLocalStorageContextManager().enable());
    contextManagerSet = true;
  }
  provider = new BasicTracerProvider({
    resource: resourceFromAttributes({ "service.name": opts.serviceName ?? "agent" }),
    spanProcessors: [processor],
  });
  capture = opts.captureContent ?? false;
  return provider;
}

function tracer(): Tracer {
  if (!provider) throw new Error("call configure() first");
  return provider.getTracer("agent-trace-evals");
}

export async function flush(): Promise<void> {
  await provider?.forceFlush();
}

function fail(span: Span, e: unknown): void {
  const err = e instanceof Error ? e : new Error(String(e));
  span.setStatus({ code: SpanStatusCode.ERROR, message: `${err.name}: ${err.message}`.slice(0, 200) });
  span.recordException(err);
}

async function inSpan<T>(name: string, attributes: Record<string, string | number>, fn: (span: Span) => T | Promise<T>): Promise<T> {
  return tracer().startActiveSpan(name, { attributes }, async (span) => {
    try {
      return await fn(span);
    } catch (e) {
      fail(span, e);
      throw e;
    } finally {
      span.end();
    }
  });
}

/** Wrap a function as an `invoke_agent` span. Errors mark the span and are rethrown. */
export function traceAgent<A extends unknown[], R>(name: string, fn: (...a: A) => R | Promise<R>): (...a: A) => Promise<R> {
  return (...a) =>
    inSpan(`invoke_agent ${name}`, { "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": name }, () => fn(...a));
}

/** Wrap a function as an `execute_tool` span. */
export function traceTool<A extends unknown[], R>(name: string, fn: (...a: A) => R | Promise<R>): (...a: A) => Promise<R> {
  return (...a) =>
    inSpan(`execute_tool ${name}`, { "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name }, () => fn(...a));
}

export interface ModelCallRecord {
  inputTokens?: number;
  outputTokens?: number;
  responseModel?: string;
  inputMessages?: unknown[];
  outputMessages?: unknown[];
}

/** One model call as a `chat` span. Call `record` inside `fn` once the response is known. */
export function modelCall<R>(model: string, provider_: string, fn: (record: (r: ModelCallRecord) => void) => R | Promise<R>): Promise<R> {
  return inSpan(
    `chat ${model}`,
    { "gen_ai.operation.name": "chat", "gen_ai.provider.name": provider_, "gen_ai.request.model": model },
    (span) =>
      fn((r) => {
        if (r.inputTokens !== undefined) span.setAttribute("gen_ai.usage.input_tokens", r.inputTokens);
        if (r.outputTokens !== undefined) span.setAttribute("gen_ai.usage.output_tokens", r.outputTokens);
        if (r.responseModel) span.setAttribute("gen_ai.response.model", r.responseModel);
        if (capture && r.inputMessages) span.setAttribute("gen_ai.input.messages", JSON.stringify(r.inputMessages));
        if (capture && r.outputMessages) span.setAttribute("gen_ai.output.messages", JSON.stringify(r.outputMessages));
      }),
  );
}

export interface DatasetItem {
  id: string;
  input: unknown;
}

/** Run `fn` on each item (one trace per item) and return {id: output}. A crash leaves that item without an output. */
export async function runDataset(items: DatasetItem[], fn: (input: unknown) => unknown | Promise<unknown>): Promise<Record<string, unknown>> {
  const out: Record<string, unknown> = {};
  for (const item of items) {
    try {
      out[item.id] = await inSpan(
        "invoke_agent run_dataset_item",
        { "gen_ai.operation.name": "invoke_agent", "ate.item.id": item.id },
        () => fn(item.input),
      );
    } catch {
      // already recorded on the span; the evaluator scores a missing output as 0
    }
  }
  return out;
}
