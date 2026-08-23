/**
 * Task 9 Platform Tool adapter.
 *
 * Pi receives only the persisted Python projection. Every execution is a
 * CanonicalToolInvocation sent over agent.pi.runtime.v1 to the Python
 * Canonical Tool Gateway. There are no local filesystem, edit, or shell
 * implementations in this module.
 */

import type {
  AgentToolResult,
  AgentToolUpdateCallback,
  ToolDefinition,
} from "@earendil-works/pi-coding-agent";
import {
  decodeFrame,
  encodeFrame,
  JsonObject,
  RuntimeFrame,
} from "./protocol";

export const PLATFORM_TOOL_PROJECTION_SCHEMA_VERSION = "platform.tool-projection.v1" as const;

const SECRET_FIELD_NAMES = new Set([
  "api_key",
  "apikey",
  "authorization",
  "bearer",
  "credential",
  "password",
  "provider_secret",
  "runtime_token",
  "secret",
  "token",
]);

const PROJECTION_KEYS = new Set(["schemaVersion", "tools"]);
const TOOL_KEYS = new Set([
  "name",
  "label",
  "description",
  "parameters",
  "promptSnippet",
  "promptGuidelines",
  "executionMode",
]);

export interface PlatformToolSchema {
  readonly name: string;
  readonly label: string;
  readonly description: string;
  readonly parameters: Record<string, unknown>;
  readonly promptSnippet?: string;
  readonly promptGuidelines?: readonly string[];
  readonly executionMode?: "sequential";
}

export interface PlatformToolProjection {
  readonly schemaVersion: typeof PLATFORM_TOOL_PROJECTION_SCHEMA_VERSION;
  readonly tools: readonly PlatformToolSchema[];
}

export interface PlatformToolWorkspaceFact {
  readonly workspaceId: string;
}

export interface PlatformToolApprovalFact {
  readonly policyVersion: string;
}

export interface PlatformToolOperationsOptions {
  readonly sessionId: string;
  readonly operationId: string;
  readonly turnId: string;
  readonly projection?: PlatformToolProjection;
  readonly workspace?: PlatformToolWorkspaceFact;
  readonly approval?: PlatformToolApprovalFact;
  readonly sendFrame?: (frame: RuntimeFrame) => void | Promise<void>;
}

export interface PlatformToolFailure {
  readonly failClosed: true;
  readonly code: string;
  readonly message: string;
}

export type PlatformToolDetails = Record<string, unknown>;

/**
 * Structured outcome of one Canonical Tool Gateway invocation, used by the
 * native-tool-definitions adapter (Phase D). `resultRef` carries the
 * tool.result frame's result_ref object when the Gateway fell back to the
 * managed result store for an oversized payload.
 */
export type GatewayToolOutcome =
  | {
    readonly status: "success";
    readonly inlineText: string;
    readonly output: unknown;
    readonly resultRef: unknown;
  }
  | {
    readonly status: "error";
    readonly code: string;
    readonly message: string;
  };

interface RawGatewayResult {
  readonly success: boolean;
  readonly inlineText: string;
  readonly output: unknown;
  readonly resultRef: unknown;
  readonly code: string;
  readonly message: string;
}

interface PendingInvocation {
  readonly invocationId: string;
  readonly resolve: (result: RawGatewayResult) => void;
  readonly reject: (error: Error) => void;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return undefined;
  return value as Record<string, unknown>;
}

function normalizedKey(key: string): string {
  return key.toLowerCase().replace(/-/g, "_");
}

function hasForbiddenKey(value: unknown): boolean {
  if (Array.isArray(value)) return value.some((item) => hasForbiddenKey(item));
  const record = asRecord(value);
  if (!record) return false;
  return Object.entries(record).some(([key, nested]) => SECRET_FIELD_NAMES.has(normalizedKey(key)) || hasForbiddenKey(nested));
}

function requireText(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) throw new Error(`platform tool ${field} is invalid`);
  return value;
}

function requireObject(value: unknown, field: string): Record<string, unknown> {
  const record = asRecord(value);
  if (!record) throw new Error(`platform tool ${field} is invalid`);
  return record;
}

function assertExactKeys(record: Record<string, unknown>, allowed: ReadonlySet<string>, label: string): void {
  for (const key of Object.keys(record)) {
    if (!allowed.has(key)) throw new Error(`${label} has unknown field ${key}`);
  }
}

function validateProjection(input: PlatformToolProjection): PlatformToolProjection {
  const projection = requireObject(input, "projection");
  if (hasForbiddenKey(projection)) throw new Error("platform tool projection contains a forbidden credential field");
  assertExactKeys(projection, PROJECTION_KEYS, "platform tool projection");
  if (projection.schemaVersion !== PLATFORM_TOOL_PROJECTION_SCHEMA_VERSION) {
    throw new Error("platform tool projection schema version is unsupported");
  }
  if (!Array.isArray(projection.tools)) throw new Error("platform tool projection tools is invalid");
  const seen = new Set<string>();
  const tools = projection.tools.map((raw, index) => {
    const tool = requireObject(raw, `projection.tools[${index}]`);
    assertExactKeys(tool, TOOL_KEYS, `platform tool projection tool ${index}`);
    const name = requireText(tool.name, "name");
    if (seen.has(name)) throw new Error("platform tool projection contains duplicate names");
    seen.add(name);
    const label = requireText(tool.label, "label");
    const description = requireText(tool.description, "description");
    const parameters = requireObject(tool.parameters, "parameters");
    const promptSnippet = tool.promptSnippet === undefined ? undefined : requireText(tool.promptSnippet, "promptSnippet");
    const promptGuidelines = tool.promptGuidelines === undefined
      ? undefined
      : Array.isArray(tool.promptGuidelines) && tool.promptGuidelines.every((item) => typeof item === "string")
        ? Object.freeze([...tool.promptGuidelines])
        : (() => { throw new Error("platform tool promptGuidelines is invalid"); })();
    if (tool.executionMode !== undefined && tool.executionMode !== "sequential") {
      throw new Error("platform tool executionMode must be sequential");
    }
    return Object.freeze({
      name,
      label,
      description,
      parameters,
      ...(promptSnippet === undefined ? {} : { promptSnippet }),
      ...(promptGuidelines === undefined ? {} : { promptGuidelines }),
      executionMode: "sequential" as const,
    });
  });
  return Object.freeze({
    schemaVersion: PLATFORM_TOOL_PROJECTION_SCHEMA_VERSION,
    tools: Object.freeze(tools),
  });
}

function safeDetails(value: unknown): PlatformToolDetails {
  if (Array.isArray(value)) return { value: value.filter((item) => !hasForbiddenKey(item)) };
  const record = asRecord(value);
  if (!record) return { value };
  const result: Record<string, unknown> = {};
  for (const [key, nested] of Object.entries(record)) {
    const normalized = normalizedKey(key);
    if (SECRET_FIELD_NAMES.has(normalized) || ["thinking", "reasoning", "thought_signature", "redacted"].includes(normalized)) continue;
    if (Array.isArray(nested)) result[key] = nested.map((item) => asRecord(item) ? safeDetails(item) : item);
    else if (asRecord(nested)) result[key] = safeDetails(nested);
    else result[key] = nested;
  }
  return result;
}

function safeGatewayMessage(code: string | undefined): string {
  switch (code) {
    case "approval_required": return "approval is required by the Python Gateway";
    case "tool_not_projected": return "tool is not enabled for this Pi turn";
    case "workspace_unavailable": return "the approved Workspace is unavailable";
    case "handler_missing": return "the Python Gateway handler is unavailable";
    default: return "the Python Gateway rejected the tool invocation";
  }
}

function id(prefix: string, counter: number): string {
  return `${prefix}-${counter.toString(36)}`;
}

function failResult(code: string, message: string): AgentToolResult<PlatformToolDetails> {
  return {
    content: [{ type: "text", text: `${code}: ${message}` }],
    details: { code, message },
  };
}

/** One session-scoped, sequential Canonical Tool Gateway transport. */
export class PlatformToolOperations {
  private readonly sessionId: string;
  private readonly operationId: string;
  private readonly turnId: string;
  private readonly projection?: PlatformToolProjection;
  private readonly workspace?: PlatformToolWorkspaceFact;
  private readonly approval?: PlatformToolApprovalFact;
  private readonly sendFrame?: (frame: RuntimeFrame) => void | Promise<void>;
  private readonly pending = new Map<string, PendingInvocation>();
  private readonly queue: Array<() => Promise<void>> = [];
  private busy = false;
  private sequence = 0;
  private invocationCounter = 0;
  private readonly failure?: PlatformToolFailure;

  constructor(options: PlatformToolOperationsOptions) {
    const record = asRecord(options);
    if (!record) throw new Error("platform tool operations configuration is incomplete");
    assertExactKeys(record, new Set(["sessionId", "operationId", "turnId", "projection", "workspace", "approval", "sendFrame"]), "platform tool operations");
    this.sessionId = requireText(record.sessionId, "sessionId");
    this.operationId = requireText(record.operationId, "operationId");
    this.turnId = requireText(record.turnId, "turnId");
    this.sendFrame = typeof record.sendFrame === "function" ? record.sendFrame as PlatformToolOperationsOptions["sendFrame"] : undefined;
    this.workspace = this.validateFact(record.workspace, "workspace", "workspaceId") as PlatformToolWorkspaceFact | undefined;
    this.approval = this.validateFact(record.approval, "approval", "policyVersion") as PlatformToolApprovalFact | undefined;
    try {
      this.projection = record.projection === undefined ? undefined : validateProjection(record.projection as PlatformToolProjection);
    } catch (error) {
      this.failure = {
        failClosed: true,
        code: "projection_invalid",
        message: "the persisted tool projection is invalid",
      };
    }
    if (!this.projection) {
      this.failure = this.failure || { failClosed: true, code: "projection_missing", message: "the persisted tool projection is unavailable" };
    } else if (!this.workspace) {
      this.failure = { failClosed: true, code: "workspace_missing", message: "the approved Workspace fact is unavailable" };
    } else if (!this.approval) {
      this.failure = { failClosed: true, code: "approval_missing", message: "the approval policy fact is unavailable" };
    } else if (!this.sendFrame) {
      this.failure = { failClosed: true, code: "handler_missing", message: "the Python Gateway handler is unavailable" };
    }
  }

  private validateFact(value: unknown, label: string, field: string): PlatformToolWorkspaceFact | PlatformToolApprovalFact | undefined {
    if (value === undefined) return undefined;
    const record = requireObject(value, label);
    assertExactKeys(record, new Set([field]), `platform tool ${label}`);
    if (hasForbiddenKey(record)) throw new Error(`platform tool ${label} contains a forbidden credential field`);
    return { [field]: requireText(record[field], `${label}.${field}`) } as unknown as PlatformToolWorkspaceFact | PlatformToolApprovalFact;
  }

  getFailure(): PlatformToolFailure {
    return this.failure || { failClosed: true, code: "unknown", message: "tool operations are unavailable" };
  }

  getToolDefinitions(): readonly ToolDefinition[] {
    if (this.failure || !this.projection) return [];
    return this.projection.tools.map((tool) => ({
      name: tool.name,
      label: tool.label,
      description: tool.description,
      parameters: tool.parameters,
      ...(tool.promptSnippet === undefined ? {} : { promptSnippet: tool.promptSnippet }),
      ...(tool.promptGuidelines === undefined ? {} : { promptGuidelines: [...tool.promptGuidelines] }),
      executionMode: "sequential" as const,
      execute: (toolCallId: string, params: unknown, signal?: AbortSignal, onUpdate?: AgentToolUpdateCallback<PlatformToolDetails>) =>
        this.invoke(tool.name, toolCallId, params, signal, onUpdate),
    } as unknown as ToolDefinition));
  }

  tools(): readonly ToolDefinition[] {
    return this.getToolDefinitions();
  }

  private invoke(
    canonicalToolName: string,
    toolCallId: string,
    params: unknown,
    signal?: AbortSignal,
    _onUpdate?: AgentToolUpdateCallback<PlatformToolDetails>,
  ): Promise<AgentToolResult<PlatformToolDetails>> {
    return new Promise<AgentToolResult<PlatformToolDetails>>((resolve, reject) => {
      this.queue.push(async () => {
        try {
          const raw = await this.request(canonicalToolName, toolCallId, params, signal);
          resolve(raw.success
            ? {
              content: [{ type: "text", text: raw.inlineText }],
              details: safeDetails(raw.output),
            }
            : failResult(raw.code, raw.message));
        } catch (error) {
          reject(error);
        }
      });
      this.drainQueue();
    });
  }

  /**
   * Invoke one projected canonical tool for a native-tool operations seam.
   * The structured outcome keeps the raw Gateway output and result_ref so
   * native adapters can rebuild Buffers or page managed results; projection
   * membership and credential hygiene fail closed exactly like the
   * projection-driven tool path.
   */
  /**
   * Invoke one projected canonical tool for a native-tool operations seam.
   * The structured outcome keeps the raw Gateway output and result_ref so
   * native adapters can rebuild Buffers or page managed results; projection
   * membership and credential hygiene fail closed exactly like the
   * projection-driven tool path.
   *
   * `platformInternal` marks the adapter-internal managed-result reader
   * (`workspace.read_result` only): it reassembles an oversized payload the
   * Gateway already returned by reference, so it is platform machinery
   * rather than a model capability and may run even when the turn's
   * projection does not list the reader. Every other check (credentials,
   * transport, cancellation, correlation) still applies, and no other tool
   * name is ever eligible.
   */
  invokeGatewayTool(
    canonicalToolName: string,
    params: unknown,
    signal?: AbortSignal,
    options?: { readonly platformInternal?: boolean; readonly toolCallId?: string },
  ): Promise<GatewayToolOutcome> {
    const platformInternal = options?.platformInternal === true && canonicalToolName === "workspace.read_result";
    // Native SDK definitions receive the model's real tool-call identity in
    // ToolDefinition.execute(). The identity is passed through the narrow
    // dispatch seam; only the adapter-internal result reader keeps its
    // synthetic identity because it is not a model capability.
    const toolCallId = platformInternal
      ? `native-op-${(++this.invocationCounter).toString(36)}`
      : options?.toolCallId ?? `native-op-${(++this.invocationCounter).toString(36)}`;
    return new Promise<GatewayToolOutcome>((resolve, reject) => {
      this.queue.push(async () => {
        try {
          const raw = await this.request(
            canonicalToolName,
            toolCallId,
            params,
            signal,
            platformInternal,
          );
          resolve(raw.success
            ? { status: "success", inlineText: raw.inlineText, output: raw.output, resultRef: raw.resultRef }
            : { status: "error", code: raw.code, message: raw.message });
        } catch (error) {
          reject(error);
        }
      });
      this.drainQueue();
    });
  }

  private async request(
    canonicalToolName: string,
    toolCallId: string,
    params: unknown,
    signal?: AbortSignal,
    platformInternalReader = false,
  ): Promise<RawGatewayResult> {
    if (this.failure || !this.projection || !this.workspace || !this.approval || !this.sendFrame) {
      const failure = this.failure || { failClosed: true, code: "gateway_unavailable", message: "the Python Gateway boundary is unavailable" };
      return { success: false, inlineText: "", output: undefined, resultRef: undefined, code: failure.code, message: failure.message };
    }
    const argumentsRecord = requireObject(params, "tool arguments");
    if (hasForbiddenKey(argumentsRecord)) {
      return { success: false, inlineText: "", output: undefined, resultRef: undefined, code: "arguments_forbidden", message: "tool arguments contain a forbidden credential field" };
    }
    if (!platformInternalReader && !this.projection.tools.some((tool) => tool.name === canonicalToolName)) {
      return { success: false, inlineText: "", output: undefined, resultRef: undefined, code: "tool_not_projected", message: "tool is not enabled for this Pi turn" };
    }
    if (signal?.aborted) {
      return { success: false, inlineText: "", output: undefined, resultRef: undefined, code: "cancelled", message: "tool invocation was cancelled" };
    }
    const invocationId = id("pi-tool-invocation", ++this.invocationCounter);
    const invocation = {
      contract_kind: "request",
      invocation_id: invocationId,
      tool_call_id: requireText(toolCallId, "toolCallId"),
      operation_id: this.operationId,
      session_id: this.sessionId,
      turn_id: this.turnId,
      canonical_tool_name: canonicalToolName,
      arguments: argumentsRecord as JsonObject,
      idempotency_key: id("pi-tool-idempotency", this.invocationCounter),
      sequence: this.sequence++,
      attempt: 1,
      requested_at: new Date().toISOString(),
    } as JsonObject;
    return new Promise<RawGatewayResult>((resolve, reject) => {
      const pending: PendingInvocation = { invocationId, resolve, reject };
      this.pending.set(invocationId, pending);
      if (signal) {
        const abort = (): void => {
          if (!this.pending.delete(invocationId)) return;
          resolve({ success: false, inlineText: "", output: undefined, resultRef: undefined, code: "cancelled", message: "tool invocation was cancelled" });
        };
        if (signal.aborted) {
          abort();
          return;
        }
        signal.addEventListener("abort", abort, { once: true });
      }
      try {
        const frame: RuntimeFrame = {
          schema_version: "agent.pi.runtime.v1",
          frame_id: id("pi-tool-frame", this.invocationCounter),
          correlation_id: invocationId,
          session_id: this.sessionId,
          operation_id: this.operationId,
          sequence: invocation.sequence as number,
          type: "tool.invoke",
          sent_at: new Date().toISOString(),
          payload: { invocation },
        };
        void Promise.resolve(this.sendFrame?.(decodeFrame(encodeFrame(frame)))).catch(() => {
          if (!this.pending.delete(invocationId)) return;
          resolve({ success: false, inlineText: "", output: undefined, resultRef: undefined, code: "gateway_transport_error", message: "the Python Gateway transport failed" });
        });
      } catch (_error) {
        this.pending.delete(invocationId);
        resolve({ success: false, inlineText: "", output: undefined, resultRef: undefined, code: "gateway_transport_error", message: "the Python Gateway transport failed" });
      }
    });
  }

  private drainQueue(): void {
    if (this.busy) return;
    const next = this.queue.shift();
    if (!next) return;
    this.busy = true;
    void next().finally(() => {
      this.busy = false;
      this.drainQueue();
    });
  }

  handleFrame(frame: RuntimeFrame): boolean {
    if (frame.type !== "tool.result" && frame.type !== "tool.error") return false;
    const result = asRecord(frame.payload.result);
    if (!result) return false;
    const invocationId = typeof result.invocation_id === "string" ? result.invocation_id : undefined;
    if (!invocationId || frame.correlation_id !== invocationId || frame.session_id !== this.sessionId || frame.operation_id !== this.operationId) return false;
    const pending = this.pending.get(invocationId);
    if (!pending) return false;
    this.pending.delete(invocationId);
    if (result.status === "success") {
      const inlineText = typeof result.inline_text === "string" ? result.inline_text : "";
      pending.resolve({
        success: true,
        inlineText,
        output: result.output,
        resultRef: result.result_ref === undefined || result.result_ref === null ? undefined : result.result_ref,
        code: "",
        message: "",
      });
    } else {
      const code = typeof result.error_code === "string" ? result.error_code : "tool_gateway_error";
      const message = safeGatewayMessage(code);
      pending.resolve({ success: false, inlineText: "", output: undefined, resultRef: undefined, code, message });
    }
    return true;
  }

  abort(): void {
    for (const [invocationId, pending] of this.pending) {
      this.pending.delete(invocationId);
      pending.resolve({ success: false, inlineText: "", output: undefined, resultRef: undefined, code: "cancelled", message: "tool invocation was cancelled" });
    }
  }
}
