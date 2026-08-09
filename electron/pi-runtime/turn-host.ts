/**
 * Real Pi Agent host for one Python-authorized Build turn.
 *
 * The host owns only Pi's in-process loop and transport correlation.  It has
 * no filesystem, child-process, provider, or policy imports.  Tool execution
 * is an RPC to Python's durable Canonical Tool Gateway.
 */

import type {
  Agent,
  AgentEvent,
  AgentTool,
  AgentToolResult,
} from "@earendil-works/pi-agent-core";
import type { Model } from "@earendil-works/pi-ai";
import type { TSchema } from "typebox";
import {
  decodeFrame,
  encodeFrame,
  JsonObject,
  RuntimeFrame,
} from "./protocol";
import { PiSessionRunner } from "./session-runner";

type SendFrame = (frame: RuntimeFrame) => void | Promise<void>;
/** Reserved non-tool entry carried in the existing turn/restore tool tuple. */
export const PI_RUNTIME_ADAPTER_FACTS_KEY = "__pi_runtime_adapter_facts__" as const;

export function isPiRuntimeAdapterFacts(value: unknown): boolean {
  return Boolean(asRecord(value)?.[PI_RUNTIME_ADAPTER_FACTS_KEY]);
}

type Turn = JsonObject & {
  operation_id: string;
  session_id: string;
  turn_id: string;
  prompt_text: string;
  system_prompt?: string | null;
  model_ref?: string;
  tools?: JsonObject[];
};

type PendingTool = {
  resolve: (value: AgentToolResult<Record<string, unknown>>) => void;
  reject: (error: Error) => void;
};

type RestoredTool = {
  invocationId: string;
  toolCallId: string;
  toolName: string;
};

type QueuedIntervention = {
  queueEntryId: string;
  commandId: string;
  idempotencyKey: string;
  kind: "steering" | "followup";
  text: string;
  operationId: string;
  message: object;
  consumed: boolean;
};

function nativeImport<T>(specifier: string): Promise<T> {
  const loader = new Function("moduleName", "return import(moduleName);") as (moduleName: string) => Promise<T>;
  return loader(specifier);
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

function safeDetail(value: unknown, fallback: string): string {
  const text = textValue(value).trim();
  if (
    !text
    || text.length > 8_000
    || /api[_-]?key|authorization|bearer\s|sk-[a-z0-9]|[A-Za-z]:[\\/]|\\\\|\/(?:Users|home|var|tmp|etc|private|opt|mnt|workspace)(?:[\\/]|$)|https?:\/\/\S+|\?[^\s]+=/i.test(text)
  ) {
    return fallback;
  }
  return text;
}

function jsonObject(value: unknown): JsonObject {
  const record = asRecord(value);
  if (!record) return Object.freeze({}) as JsonObject;
  return record as JsonObject;
}

function modelForTurn(turn: Turn): Model<any> {
  // This is a provider-neutral identity.  PiSessionRunner sends the request
  // to Python, which chooses the persisted provider/model; the worker never
  // resolves a provider key or makes a network request.
  return {
    api: "openai-completions",
    provider: "platform",
    id: turn.model_ref || "server-authoritative-model",
    name: "Finetune Platform model broker",
    reasoning: false,
    input: ["text"],
    contextWindow: 128_000,
    maxTokens: 16_384,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  } as unknown as Model<any>;
}

class PiToolRpcBridge {
  private readonly turn: Turn;
  private readonly sendFrame: SendFrame;
  private sequence = 0;
  private readonly pending = new Map<string, PendingTool>();
  private restored: RestoredTool | null = null;

  constructor(turn: Turn, sendFrame: SendFrame) {
    this.turn = turn;
    this.sendFrame = sendFrame;
  }

  tools(): AgentTool<any>[] {
    const rawTools = Array.isArray(this.turn.tools) ? this.turn.tools : [];
    return rawTools.flatMap((raw) => {
      const schema = asRecord(raw);
      const name = textValue(schema?.name);
      if (!name || !schema) return [];
      const description = safeDetail(schema.description, "Canonical read-only tool");
      const parameters = (schema.parameters || { type: "object", properties: {}, additionalProperties: false }) as TSchema;
      const tool: AgentTool<any> = {
        name,
        label: name,
        description,
        parameters,
        executionMode: "sequential",
        execute: async (toolCallId, params, signal) => this.invoke(name, toolCallId, params, signal),
      };
      return [tool];
    });
  }

  async handleFrame(frame: RuntimeFrame): Promise<boolean> {
    if (frame.type !== "tool.result" && frame.type !== "tool.error") return false;
    const payload = asRecord(frame.payload) || {};
    const result = asRecord(payload.result);
    if (!result) return false;
    const invocationId = textValue(result.invocation_id);
    const pending = this.pending.get(invocationId);
    if (!pending) return false;
    this.pending.delete(invocationId);
    if (result.status !== "success") {
      pending.reject(new Error(safeDetail(result.error_message, "canonical tool execution failed")));
      return true;
    }
    const output = jsonObject(result.output);
    const inlineText = textValue(result.inline_text);
    pending.resolve({
      content: [{ type: "text", text: inlineText || JSON.stringify(output) || "" }],
      details: output as Record<string, unknown>,
    });
    return true;
  }

  restore(invocation: JsonObject): void {
    this.restored = {
      invocationId: textValue(invocation.invocation_id),
      toolCallId: textValue(invocation.tool_call_id),
      toolName: textValue(invocation.canonical_tool_name),
    };
  }

  takeRestoredResult(frame: RuntimeFrame): { tool: RestoredTool; result: JsonObject } | null {
    if (frame.type !== "tool.result" && frame.type !== "tool.error") return null;
    const payload = asRecord(frame.payload) || {};
    const result = asRecord(payload.result);
    const restored = this.restored;
    if (!result || !restored || textValue(result.invocation_id) !== restored.invocationId) return null;
    this.restored = null;
    return { tool: restored, result: result as JsonObject };
  }

  abort(): void {
    for (const pending of this.pending.values()) pending.reject(new Error("tool execution was cancelled"));
    this.pending.clear();
  }

  private async invoke(
    canonicalName: string,
    toolCallId: string,
    params: unknown,
    signal?: AbortSignal,
  ): Promise<AgentToolResult<Record<string, unknown>>> {
    if (signal?.aborted) throw new Error("tool execution was cancelled");
    const invocationId = id("pi-tool-invocation");
    const request: RuntimeFrame = {
      schema_version: "agent.pi.runtime.v1",
      frame_id: id("pi-tool-invoke"),
      correlation_id: invocationId,
      session_id: this.turn.session_id,
      operation_id: this.turn.operation_id,
      sequence: this.sequence++,
      type: "tool.invoke",
      sent_at: now(),
      payload: {
        invocation: {
          contract_kind: "request",
          invocation_id: invocationId,
          tool_call_id: toolCallId,
          operation_id: this.turn.operation_id,
          session_id: this.turn.session_id,
          turn_id: this.turn.turn_id,
          canonical_tool_name: canonicalName,
          arguments: jsonObject(params),
          idempotency_key: invocationId,
          sequence: this.sequence,
          attempt: 1,
          requested_at: now(),
        },
      },
    };
    const encoded = encodeFrameForTransport(request);
    const result = new Promise<AgentToolResult<Record<string, unknown>>>((resolve, reject) => {
      this.pending.set(invocationId, { resolve, reject });
    });
    const abort = (): void => {
      const pending = this.pending.get(invocationId);
      if (pending) {
        this.pending.delete(invocationId);
        pending.reject(new Error("tool execution was cancelled"));
      }
    };
    signal?.addEventListener("abort", abort, { once: true });
    try {
      await this.sendFrame(encoded);
      return await result;
    } catch (error) {
      this.pending.delete(invocationId);
      throw error;
    } finally {
      signal?.removeEventListener("abort", abort);
    }
  }
}

function encodeFrameForTransport(frame: RuntimeFrame): RuntimeFrame {
  return decodeFrame(encodeFrame(frame));
}

export class PiTurnHost {
  private readonly sendFrame: SendFrame;
  private readonly onFinished: () => void;
  private agent: Agent | null = null;
  private runner: PiSessionRunner | null = null;
  private toolBridge: PiToolRpcBridge | null = null;
  private turn: Turn | null = null;
  private cancelled = false;
  private sequence = 0;
  private finished = false;
  private eventQueue: Promise<void> = Promise.resolve();
  private eventError: unknown = null;
  private readonly queuedInterventions = new Map<string, QueuedIntervention>();
  private initializationReady: Promise<void> = Promise.resolve();

  constructor(sendFrame: SendFrame, onFinished: () => void) {
    this.sendFrame = sendFrame;
    this.onFinished = onFinished;
  }

  async start(frame: RuntimeFrame): Promise<void> {
    const payload = asRecord(frame.payload) || {};
    const turn = asRecord(payload.turn) as Turn | null;
    if (!turn || turn.session_id !== frame.session_id || turn.operation_id !== frame.operation_id) {
      await this.fail("invalid Pi turn command");
      return;
    }
    this.initializationReady = this.initialize(turn, []);
    await this.initializationReady;
    await this.lifecycle("turn.started", { turn_id: turn.turn_id });
    try {
      const agent = this.agent;
      if (!agent) throw new Error("Pi agent initialization failed");
      await agent.prompt(turn.prompt_text);
      await agent.waitForIdle();
      await this.flushAgentEvents();
      if (this.cancelled || agent.state.errorMessage) {
        await this.lifecycle("turn.failed", { turn_id: turn.turn_id, detail: this.cancelled ? "cancelled" : "Pi turn failed" });
      } else {
        await this.lifecycle("turn.completed", { turn_id: turn.turn_id });
      }
    } catch (_error) {
      await this.fail(this.cancelled ? "cancelled" : "Pi turn failed");
    } finally {
      this.finish();
    }
  }

  async restore(frame: RuntimeFrame): Promise<void> {
    const payload = asRecord(frame.payload) || {};
    const restoreState = asRecord(payload.restore_state);
    const invocation = asRecord(restoreState?.pending_invocation);
    const messages = Array.isArray(restoreState?.messages) ? restoreState.messages : null;
    if (!restoreState || !invocation || !messages || messages.length < 2) {
      throw new Error("invalid Pi restore command");
    }
    const turn: Turn = {
      operation_id: textValue(invocation.operation_id),
      session_id: textValue(invocation.session_id),
      turn_id: textValue(invocation.turn_id),
      prompt_text: "",
      system_prompt: textValue(restoreState.system_prompt),
      model_ref: textValue(restoreState.model_ref),
      tools: Array.isArray(restoreState.tools) ? restoreState.tools.map(jsonObject) : [],
    };
    // runtime.restore is an independently journaled command and therefore has
    // its own operation_id. The nested invocation retains the original turn
    // operation; only session ownership must match the restore envelope.
    if (turn.session_id !== frame.session_id) {
      throw new Error("Pi restore correlation mismatch");
    }
    this.initializationReady = this.initialize(turn, messages.map(jsonObject));
    await this.initializationReady;
    this.toolBridge?.restore(invocation as JsonObject);
  }

  async handleFrame(frame: RuntimeFrame): Promise<boolean> {
    if (frame.type === "runtime.enqueue_steering" || frame.type === "runtime.enqueue_followup") {
      await this.enqueue(frame);
      return true;
    }
    const restored = this.toolBridge?.takeRestoredResult(frame);
    if (restored && this.agent) {
      const result = restored.result;
      const output = jsonObject(result.output);
      const inlineText = textValue(result.inline_text);
      this.agent.state.messages = [
        ...this.agent.state.messages,
        {
          role: "toolResult",
          toolCallId: restored.tool.toolCallId,
          toolName: restored.tool.toolName,
          content: [{
            type: "text",
            text: result.status === "success"
              ? inlineText || JSON.stringify(output) || ""
              : safeDetail(result.error_message, "canonical tool execution failed"),
          }],
          details: output as Record<string, unknown>,
          isError: result.status !== "success",
          timestamp: Date.now(),
        },
      ];
      void this.continueRestored();
      return true;
    }
    if (this.toolBridge && await this.toolBridge.handleFrame(frame)) return true;
    return this.runner?.handleFrame(frame) || false;
  }

  /**
   * Admit a committed queue command into Pi Core's native queue.  The host
   * never appends a user message to state.messages here: Pi Core owns the
   * steering/follow-up drain points and emits message_start for the exact
   * queued object when it is actually consumed.
   */
  async enqueue(frame: RuntimeFrame): Promise<boolean> {
    await this.initializationReady;
    const turn = this.turn;
    const agent = this.agent;
    if (!turn || !agent) throw new Error("Pi turn is not active");
    const payload = asRecord(frame.payload) || {};
    const nested = asRecord(payload.steering || payload.followup);
    const kind: "steering" | "followup" = frame.type === "runtime.enqueue_steering"
      ? "steering"
      : frame.type === "runtime.enqueue_followup"
        ? "followup"
        : (() => { throw new Error("invalid Pi intervention frame"); })();
    if (!nested
      || frame.session_id !== turn.session_id
      || nested.session_id !== turn.session_id
      || nested.operation_id !== frame.operation_id
      || nested.command_id === undefined
      || nested.queue_entry_id === undefined
      || nested.idempotency_key === undefined
      || nested.turn_id !== turn.turn_id) {
      throw new Error("Pi intervention correlation is invalid");
    }
    const queueEntryId = textValue(nested.queue_entry_id);
    const commandId = textValue(nested.command_id);
    const idempotencyKey = textValue(nested.idempotency_key);
    const text = textValue(nested.text);
    const existing = this.queuedInterventions.get(queueEntryId);
    if (existing) {
      if (existing.commandId !== commandId
        || existing.operationId !== frame.operation_id
        || existing.idempotencyKey !== idempotencyKey
        || existing.kind !== kind
        || existing.text !== text) {
        throw new Error("Pi intervention identity conflict");
      }
      return true;
    }
    const message = {
      role: "user",
      content: [{ type: "text", text }],
      timestamp: Date.now(),
    } as object;
    const queued: QueuedIntervention = {
      queueEntryId,
      commandId,
      idempotencyKey,
      kind,
      text,
      operationId: frame.operation_id,
      message,
      consumed: false,
    };
    this.queuedInterventions.set(queueEntryId, queued);
    if (kind === "steering") {
      agent.steer(message as never);
    } else {
      agent.followUp(message as never);
    }
    await this.lifecycle(
      "queue.accepted",
      {
        turn_id: turn.turn_id,
        queue_entry_id: queueEntryId,
        command_id: commandId,
        idempotency_key: idempotencyKey,
        kind,
        state: "accepted",
      },
      queueEntryId,
      frame.operation_id,
    );
    return true;
  }

  cancel(frame?: RuntimeFrame): void {
    if (frame) {
      const turn = this.turn;
      const payload = asRecord(frame.payload) || {};
      const cancel = asRecord(payload.cancel);
      if (!turn
        || !cancel
        || frame.type !== "runtime.cancel"
        || frame.session_id !== turn.session_id
        || frame.correlation_id !== turn.turn_id
        || cancel.session_id !== turn.session_id
        || cancel.operation_id !== frame.operation_id
        || cancel.target_operation_id !== turn.operation_id) {
        throw new Error("Pi cancellation correlation is invalid");
      }
    }
    this.cancelled = true;
    this.agent?.abort();
    this.toolBridge?.abort();
  }

  private async initialize(turn: Turn, messages: JsonObject[]): Promise<void> {
    this.turn = turn;
    this.toolBridge = new PiToolRpcBridge(turn, this.sendFrame);
    this.runner = new PiSessionRunner({
      sessionId: turn.session_id,
      operationId: turn.operation_id,
      turnId: turn.turn_id,
      sendFrame: this.sendFrame,
    });
    const module = await nativeImport<typeof import("@earendil-works/pi-agent-core")>("@earendil-works/pi-agent-core");
    const agent = new module.Agent({
      streamFn: this.runner.streamFn,
      toolExecution: "sequential",
      sessionId: turn.session_id,
      initialState: {
        systemPrompt: textValue(turn.system_prompt),
        model: modelForTurn(turn),
        messages: messages as any,
        tools: this.toolBridge.tools(),
        thinkingLevel: "off",
      },
    });
    this.agent = agent;
    agent.subscribe((event) => this.enqueueAgentEvent(event));
  }

  private async continueRestored(): Promise<void> {
    const agent = this.agent;
    const turn = this.turn;
    if (!agent || !turn || this.finished) return;
    try {
      await agent.continue();
      await agent.waitForIdle();
      await this.flushAgentEvents();
      if (this.cancelled || agent.state.errorMessage) {
        await this.lifecycle("turn.failed", { turn_id: turn.turn_id, detail: this.cancelled ? "cancelled" : "Pi turn failed" });
      } else {
        await this.lifecycle("turn.completed", { turn_id: turn.turn_id });
      }
    } catch (_error) {
      await this.fail(this.cancelled ? "cancelled" : "Pi turn failed");
    } finally {
      this.finish();
    }
  }

  private enqueueAgentEvent(event: AgentEvent): Promise<void> {
    // Pi's subscription callback is synchronous.  Returning an async handler
    // would leave its promise unobserved and could let turn.completed overtake
    // message/tool lifecycle frames.  Serialize them explicitly and surface
    // any transport failure before the terminal turn event is emitted.
    this.eventQueue = this.eventQueue
      .then(() => this.handleAgentEvent(event))
      .catch((error) => {
        if (this.eventError === null) this.eventError = error;
      });
    return this.eventQueue;
  }

  private async flushAgentEvents(): Promise<void> {
    await this.eventQueue;
    if (this.eventError !== null) throw this.eventError;
  }

  private async handleAgentEvent(event: AgentEvent): Promise<void> {
    const turn = this.turn;
    if (!turn) return;
    if (event.type === "message_start") {
      await this.lifecycle("message.started", { turn_id: turn.turn_id, message_id: `${turn.turn_id}-assistant` });
      const queued = [...this.queuedInterventions.values()].find(
        (entry) => !entry.consumed && entry.message === event.message,
      );
      if (queued) {
        queued.consumed = true;
        await this.lifecycle(
          "queue.consumed",
          {
            turn_id: turn.turn_id,
            queue_entry_id: queued.queueEntryId,
            command_id: queued.commandId,
            idempotency_key: queued.idempotencyKey,
            kind: queued.kind,
            state: "consumed",
          },
          queued.queueEntryId,
          queued.operationId,
        );
      }
    } else if (event.type === "message_end") {
      await this.lifecycle("message.completed", {
        turn_id: turn.turn_id,
        message_id: `${turn.turn_id}-assistant`,
        detail: messageDetail(event.message),
      });
    } else if (event.type === "tool_execution_start") {
      await this.lifecycle("tool.started", {
        turn_id: turn.turn_id,
        tool_call_id: event.toolCallId,
        detail: safeDetail(event.toolName, "canonical tool"),
      });
    } else if (event.type === "tool_execution_end") {
      await this.lifecycle("tool.completed", {
        turn_id: turn.turn_id,
        tool_call_id: event.toolCallId,
        detail: event.isError ? "error" : "success",
      });
    }
  }

  private async lifecycle(
    type: Extract<RuntimeFrame["type"], "turn.started" | "turn.completed" | "turn.failed" | "message.started" | "message.completed" | "tool.started" | "tool.completed" | "queue.accepted" | "queue.consumed">,
    payload: Record<string, unknown>,
    correlationId?: string,
    operationId?: string,
  ): Promise<void> {
    const turn = this.turn;
    if (!turn) return;
    const frame: RuntimeFrame = {
      schema_version: "agent.pi.runtime.v1",
      frame_id: id("pi-lifecycle"),
      correlation_id: correlationId || turn.turn_id,
      session_id: turn.session_id,
      operation_id: operationId || turn.operation_id,
      sequence: this.sequence++,
      type,
      sent_at: now(),
      payload: payload as JsonObject,
    };
    await this.sendFrame(encodeFrameForTransport(frame));
  }

  private async fail(detail: string): Promise<void> {
    if (this.finished || !this.turn) return;
    await this.lifecycle("turn.failed", { turn_id: this.turn.turn_id, detail: safeDetail(detail, "Pi turn failed") });
  }

  private finish(): void {
    if (this.finished) return;
    this.finished = true;
    this.toolBridge?.abort();
    this.onFinished();
  }
}

function messageDetail(message: unknown): string {
  const record = asRecord(message);
  const content = record?.content;
  if (typeof content === "string") return safeDetail(content, "assistant message completed");
  if (!Array.isArray(content)) return "assistant message completed";
  const text = content
    .flatMap((item) => {
      const part = asRecord(item);
      return part?.type === "text" ? [textValue(part.text)] : [];
    })
    .join("");
  return safeDetail(text, "assistant message completed");
}

export default PiTurnHost;
