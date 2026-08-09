/**
 * Pi's model StreamFn backed by the Python-authoritative model broker.
 *
 * This module intentionally imports Pi packages for types only.  The runtime
 * package is ESM while this Electron utility bundle is CommonJS, so the real
 * AssistantMessageEventStream implementation is loaded with native dynamic
 * import at stream creation time.
 */

import type {
  Api,
  AssistantMessage,
  AssistantMessageEventStream,
  Context,
  Message,
  Model,
  SimpleStreamOptions,
  StopReason,
  ToolCall,
  Usage,
} from "@earendil-works/pi-ai";
import type { StreamFn } from "@earendil-works/pi-agent-core";
import {
  decodeFrame,
  encodeFrame,
  JsonObject,
  RuntimeFrame,
} from "./protocol";

type PiAiModule = typeof import("@earendil-works/pi-ai");
type SendFrame = (frame: RuntimeFrame) => void | Promise<void>;
type CancelRequest = (requestId: string) => void | Promise<void>;

export interface PiSessionRunnerOptions {
  sessionId: string;
  operationId?: string;
  turnId?: string;
  /** Opaque Python-authoritative model reference; legacy callers keep provider:id. */
  modelRef?: string;
  sendFrame: SendFrame;
  cancelRequest?: CancelRequest;
}

interface PendingRequest {
  requestId: string;
  operationId: string;
  stream: AssistantMessageEventStream;
  partial: AssistantMessage;
  text: string;
  textStarted: boolean;
  textContentIndex: number | null;
  toolCalls: Map<string, { contentIndex: number; toolCall: ToolCall; argumentText: string; started: boolean; ended: boolean }>;
  seenFrameIds: Set<string>;
  lastSequence: number;
  abortCleanup: (() => void) | undefined;
  settled: boolean;
}

let piAiModulePromise: Promise<PiAiModule> | undefined;

function nativeImport<T>(specifier: string): Promise<T> {
  // TypeScript's CommonJS transform rewrites `import()` to require().  This
  // indirect call preserves native ESM loading for the packaged Pi modules.
  const loader = new Function("moduleName", "return import(moduleName);") as (moduleName: string) => Promise<T>;
  return loader(specifier);
}

function loadPiAi(): Promise<PiAiModule> {
  piAiModulePromise ??= nativeImport<PiAiModule>("@earendil-works/pi-ai");
  return piAiModulePromise;
}

function id(prefix: string): string {
  const cryptoApi = globalThis.crypto as Crypto | undefined;
  if (cryptoApi?.randomUUID) return `${prefix}-${cryptoApi.randomUUID()}`;
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

function now(): string {
  return new Date().toISOString();
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function textValue(value: unknown): string {
  return typeof value === "string" ? value : value == null ? "" : String(value);
}

function safeErrorMessage(value: unknown): string {
  const text = textValue(value);
  if (
    !text
    || text.length > 240
    || /api[_-]?key|authorization|bearer\s|sk-[a-z0-9]|[A-Za-z]:[\\/]|\\\\|\/(?:Users|home|var|tmp|etc|private|opt|mnt|workspace)(?:[\\/]|$)|https?:\/\/\S+|\?[^\s]+=/i.test(text)
  ) {
    return "model request failed";
  }
  return text;
}

function jsonValue(value: unknown): unknown {
  if (value == null || typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return value;
  }
  if (Array.isArray(value)) return value.map((item) => jsonValue(item));
  const record = asRecord(value);
  if (!record) return undefined;
  const result: Record<string, unknown> = {};
  for (const [key, nested] of Object.entries(record)) {
    if (/^(api[_-]?key|authorization|bearer|credential|password|provider[_-]?secret|runtime[_-]?token|secret|token)$/i.test(key.replace(/-/g, "_"))) continue;
    const normalized = jsonValue(nested);
    if (normalized !== undefined) result[key] = normalized;
  }
  return result;
}

function protocolMessages(messages: Message[]): JsonObject[] {
  return messages.map((message) => {
    const value = asRecord(message) || {};
    const result: Record<string, unknown> = {};
    for (const [key, nested] of Object.entries(value)) {
      if (key === "timestamp" || key === "api" || key === "provider" || key === "model") continue;
      const safe = jsonValue(nested);
      if (safe !== undefined) result[key] = safe;
    }
    return result as JsonObject;
  });
}

function protocolTools(context: Context): JsonObject[] {
  return (context.tools || []).map((tool) => ({
    name: tool.name,
    description: tool.description,
    parameters: (jsonValue(tool.parameters) || {}) as JsonObject,
  }));
}

function zeroUsage(): Usage {
  return {
    input: 0,
    output: 0,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: 0,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
}

function assistantMessage(model: Model<Api>): AssistantMessage {
  return {
    role: "assistant",
    content: [],
    api: model.api,
    provider: model.provider,
    model: model.id,
    usage: zeroUsage(),
    stopReason: "pending",
    timestamp: Date.now(),
  };
}

function usageFromBroker(value: unknown): Usage {
  const usage = asRecord(value) || {};
  const number = (...keys: string[]): number => {
    for (const key of keys) {
      const candidate = usage[key];
      if (typeof candidate === "number" && Number.isFinite(candidate)) return Math.max(0, Math.floor(candidate));
    }
    return 0;
  };
  const input = number("prompt_tokens", "input_tokens");
  const output = number("completion_tokens", "output_tokens");
  const cacheRead = number("cache_read_tokens", "cacheRead");
  const cacheWrite = number("cache_write_tokens", "cacheWrite");
  const totalTokens = number("total_tokens", "totalTokens") || input + output;
  const reasoning = number("reasoning_tokens", "reasoning");
  return {
    input,
    output,
    cacheRead,
    cacheWrite,
    ...(reasoning > 0 ? { reasoning } : {}),
    totalTokens,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
}

function stopReason(value: unknown): StopReason {
  const normalized = textValue(value).toLowerCase();
  if (normalized === "length" || normalized === "max_tokens") return "length";
  if (normalized === "tool_use" || normalized === "tooluse" || normalized === "tool_call" || normalized === "tool_calls") return "toolUse";
  return "stop";
}

function assistantContent(value: unknown): AssistantMessage["content"] {
  if (typeof value === "string") return value ? [{ type: "text", text: value }] : [];
  if (!Array.isArray(value)) return [];
  return value.flatMap((item): AssistantMessage["content"] => {
    const record = asRecord(item);
    if (!record) return [];
    if (record.type === "text") return [{ type: "text", text: textValue(record.text) }];
    if (record.type === "toolCall") {
      return [{
        type: "toolCall",
        id: textValue(record.id),
        name: textValue(record.name),
        arguments: (asRecord(record.arguments) || {}) as Record<string, unknown>,
      }];
    }
    return [];
  });
}

function appendText(partial: AssistantMessage, text: string): void {
  const content = partial.content as Array<{ type: string; text?: string }>;
  const last = content[content.length - 1];
  if (last?.type === "text") last.text = `${last.text || ""}${text}`;
  else content.push({ type: "text", text });
}

function parseArguments(value: string): Record<string, unknown> {
  if (!value) return {};
  try {
    const parsed: unknown = JSON.parse(value);
    return asRecord(parsed) || {};
  } catch (_error) {
    return {};
  }
}

function mergeToolArguments(state: PendingRequest["toolCalls"] extends Map<string, infer T> ? T : never, fragment: string): void {
  state.argumentText += fragment;
  const direct = parseArguments(state.argumentText);
  if (Object.keys(direct).length > 0) {
    state.toolCall.arguments = direct;
    return;
  }
  const commaFragment = fragment.startsWith(",") ? parseArguments(`{${fragment.slice(1)}`) : {};
  if (Object.keys(commaFragment).length > 0) {
    state.toolCall.arguments = { ...state.toolCall.arguments, ...commaFragment };
  }
}

export class PiSessionRunner {
  private readonly sessionId: string;
  private readonly operationId: string;
  private readonly turnId: string;
  private readonly modelRef?: string;
  private readonly sendFrame: SendFrame;
  private readonly cancelRequest?: CancelRequest;
  private readonly pending = new Map<string, PendingRequest>();
  private sequence = 0;

  public readonly streamFn: StreamFn;

  constructor(options: PiSessionRunnerOptions) {
    if (!options.sessionId || !options.sendFrame) throw new Error("Pi session runner configuration is incomplete");
    this.sessionId = options.sessionId;
    this.operationId = options.operationId || id("pi-operation");
    this.turnId = options.turnId || id("pi-turn");
    this.modelRef = options.modelRef || undefined;
    this.sendFrame = options.sendFrame;
    this.cancelRequest = options.cancelRequest;
    this.streamFn = (model, context, streamOptions) => this.openStream(model, context, streamOptions);
  }

  /** Decode and route one strict Python-to-Pi frame. */
  handleRawFrame(raw: Uint8Array | ArrayBuffer | Buffer): boolean {
    try {
      return this.handleFrame(decodeFrame(raw instanceof ArrayBuffer ? new Uint8Array(raw) : raw));
    } catch (_error) {
      return false;
    }
  }

  /** Route one already-decoded strict Python-to-Pi frame. */
  handleFrame(frame: RuntimeFrame): boolean {
    if (!this.isModelResponse(frame.type)) return false;
    const payload = asRecord(frame.payload) || {};
    const nested = asRecord(payload[frame.type === "model.delta" ? "delta" : frame.type === "model.completion" ? "completion" : "error"]);
    if (!nested) return false;
    const requestId = textValue(nested.request_id);
    const pending = this.pending.get(requestId);
    if (
      !pending
      || frame.correlation_id !== requestId
      || nested.session_id !== this.sessionId
      || nested.operation_id !== pending.operationId
    ) return false;
    if (pending.seenFrameIds.has(frame.frame_id) || frame.sequence <= pending.lastSequence) return true;
    pending.seenFrameIds.add(frame.frame_id);
    pending.lastSequence = frame.sequence;
    if (frame.type === "model.delta") {
      this.handleDelta(pending, nested);
      return true;
    }
    if (frame.type === "model.completion") {
      this.handleCompletion(pending, nested);
      return true;
    }
    this.handleError(pending, nested);
    return true;
  }

  private isModelResponse(type: RuntimeFrame["type"]): type is "model.delta" | "model.completion" | "model.error" {
    return type === "model.delta" || type === "model.completion" || type === "model.error";
  }

  private async openStream(
    model: Model<Api>,
    context: Context,
    options?: SimpleStreamOptions,
  ): Promise<AssistantMessageEventStream> {
    const { createAssistantMessageEventStream } = await loadPiAi();
    const stream = createAssistantMessageEventStream();
    const requestId = id("pi-model-request");
    const operationId = this.operationId;
    const partial = assistantMessage(model);
    const pending: PendingRequest = {
      requestId,
      operationId,
      stream,
      partial,
      text: "",
      textStarted: false,
      textContentIndex: null,
      toolCalls: new Map(),
      seenFrameIds: new Set(),
      lastSequence: -1,
      abortCleanup: undefined,
      settled: false,
    };
    this.pending.set(requestId, pending);
    stream.push({ type: "start", partial });

    const abort = (): void => {
      void this.cancelPending(pending);
    };
    if (options?.signal) {
      if (options.signal.aborted) {
        await this.cancelPending(pending);
        return stream;
      }
      else {
        options.signal.addEventListener("abort", abort, { once: true });
        pending.abortCleanup = () => options.signal?.removeEventListener("abort", abort);
      }
    }

    if (pending.settled) return stream;
    const request = {
      contract_kind: "request",
      request_id: requestId,
      operation_id: operationId,
      session_id: this.sessionId,
      turn_id: this.turnId,
      model_ref: this.modelRef || `${model.provider}:${model.id}`,
      messages: protocolMessages(context.messages),
      tools: protocolTools(context),
      idempotency_key: requestId,
      sequence: this.sequence++,
      attempt: 1,
      requested_at: now(),
    } as JsonObject;
    const frame: RuntimeFrame = {
      schema_version: "agent.pi.runtime.v1",
      frame_id: id("pi-model-sample"),
      correlation_id: requestId,
      session_id: this.sessionId,
      operation_id: operationId,
      sequence: request.sequence as number,
      type: "model.sample",
      sent_at: now(),
      payload: { request },
    };
    try {
      const encoded = encodeFrame(frame);
      await this.sendFrame(decodeFrame(encoded));
    } catch (_error) {
      this.finishError(pending, "MODEL_RUNTIME_TRANSPORT_ERROR", "runtime transport failed", false);
    }
    return stream;
  }

  private async cancelPending(pending: PendingRequest): Promise<void> {
    if (pending.settled) return;
    try {
      await this.cancelRequest?.(pending.requestId);
    } catch (_error) {
      // The final Pi result remains an aborted response even if transport
      // cancellation is unavailable during a worker disconnect.
    }
    this.finishError(pending, "MODEL_REQUEST_ABORTED", "model request was cancelled", false, true);
  }

  private handleDelta(pending: PendingRequest, delta: Record<string, unknown>): void {
    const kind = textValue(delta.kind);
    const partial = pending.partial;
    const usage = delta.usage;
    if (usage) partial.usage = usageFromBroker(usage);
    if (kind === "text") {
      const text = textValue(delta.text);
      if (!pending.textStarted) {
        pending.textStarted = true;
        pending.textContentIndex = this.ensureTextBlock(partial);
        pending.stream.push({ type: "text_start", contentIndex: pending.textContentIndex, partial });
      }
      pending.text += text;
      appendText(partial, text);
      pending.stream.push({
        type: "text_delta",
        contentIndex: pending.textContentIndex ?? 0,
        delta: text,
        partial,
      });
      return;
    }
    if (kind === "usage") return;
    const toolId = textValue(delta.tool_call_id);
    if (!toolId) return;
    let state = pending.toolCalls.get(toolId);
    if (!state) {
      const toolCall: ToolCall = {
        type: "toolCall",
        id: toolId,
        name: textValue(delta.canonical_tool_name) || "tool",
        arguments: {},
      };
      state = {
        contentIndex: partial.content.length,
        toolCall,
        argumentText: "",
        started: false,
        ended: false,
      };
      pending.toolCalls.set(toolId, state);
      partial.content.push(toolCall);
    }
    const argumentsText = textValue(delta.arguments_text);
    if (argumentsText) mergeToolArguments(state, argumentsText);
    if (kind === "tool_call_start" && !state.started) {
      state.started = true;
      pending.stream.push({ type: "toolcall_start", contentIndex: state.contentIndex, partial });
    } else if (kind === "tool_call_delta") {
      pending.stream.push({ type: "toolcall_delta", contentIndex: state.contentIndex, delta: argumentsText, partial });
    } else if (kind === "tool_call_end" && !state.ended) {
      state.ended = true;
      pending.stream.push({ type: "toolcall_end", contentIndex: state.contentIndex, toolCall: state.toolCall, partial });
    }
  }

  private ensureTextBlock(partial: AssistantMessage): number {
    const existing = partial.content.findIndex((item) => item.type === "text");
    if (existing >= 0) return existing;
    const index = partial.content.length;
    partial.content.push({ type: "text", text: "" });
    return index;
  }

  private handleCompletion(pending: PendingRequest, completion: Record<string, unknown>): void {
    if (pending.settled) return;
    const usage = completion.usage;
    if (usage) pending.partial.usage = usageFromBroker(usage);
    const finalMessage = asRecord(completion.assistant_message);
    if (finalMessage) {
      const content = assistantContent(finalMessage.content);
      if (content.length > 0) pending.partial.content = content;
    }
    if (pending.textStarted) {
      pending.stream.push({
        type: "text_end",
        contentIndex: pending.textContentIndex ?? 0,
        content: pending.text,
        partial: pending.partial,
      });
    }
    pending.partial.stopReason = stopReason(completion.stop_reason);
    pending.partial.timestamp = Date.now();
    pending.settled = true;
    pending.abortCleanup?.();
    this.pending.delete(pending.requestId);
    const reason = pending.partial.stopReason === "length" || pending.partial.stopReason === "toolUse"
      ? pending.partial.stopReason
      : "stop";
    pending.stream.push({ type: "done", reason, message: pending.partial });
    pending.stream.end();
  }

  private handleError(pending: PendingRequest, error: Record<string, unknown>): void {
    if (pending.settled) return;
    this.finishError(
      pending,
      textValue(error.code) || "MODEL_REQUEST_ERROR",
      safeErrorMessage(error.message),
      Boolean(error.retryable),
      textValue(error.code) === "MODEL_REQUEST_ABORTED",
    );
  }

  private finishError(
    pending: PendingRequest,
    _code: string,
    message: string,
    _retryable: boolean,
    aborted = false,
  ): void {
    if (pending.settled) return;
    pending.settled = true;
    pending.abortCleanup?.();
    this.pending.delete(pending.requestId);
    if (pending.textStarted) {
      pending.stream.push({
        type: "text_end",
        contentIndex: pending.textContentIndex ?? 0,
        content: pending.text,
        partial: pending.partial,
      });
    }
    pending.partial.stopReason = aborted ? "aborted" : "error";
    pending.partial.errorMessage = safeErrorMessage(message);
    pending.partial.timestamp = Date.now();
    pending.stream.push({
      type: "error",
      reason: pending.partial.stopReason,
      error: pending.partial,
    });
    pending.stream.end();
  }
}

export function createPiSessionRunner(options: PiSessionRunnerOptions): PiSessionRunner {
  return new PiSessionRunner(options);
}

export const createSessionRunner = createPiSessionRunner;

export function createPiStreamFn(options: PiSessionRunnerOptions): StreamFn {
  return createPiSessionRunner(options).streamFn;
}
