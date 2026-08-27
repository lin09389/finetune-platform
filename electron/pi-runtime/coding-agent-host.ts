/**
 * Published Pi Coding Agent SDK host for one Python-authorized Build session.
 *
 * The host owns exactly one in-memory AgentSession for the active Build
 * session. A completed turn releases only its per-turn adapters; Python
 * remains the authority for model/provider facts, credentials, Workspace,
 * approval, Gateway execution, and the durable journal/outbox. This module
 * only composes the four Task 9 adapters and translates native SDK events to
 * agent.pi.runtime.v1 frames.
 */

import type {
  AgentSession,
  AgentSessionEvent,
  ModelRuntime,
  SessionManager,
  ToolDefinition,
} from "@earendil-works/pi-coding-agent";
import type { AgentMessage, ThinkingLevel } from "@earendil-works/pi-agent-core";
import type { Api, Context, Message, Model, ToolResultMessage } from "@earendil-works/pi-ai";
import { assertMemoryScope, parseMemoryContext, withMemoryContext, type MemoryContext } from "./platform-memory-context";
import {
  createNativeModelRuntime,
  type ModelGrant,
  type NativeModelRuntimeHandle,
  type PlatformModelFact,
  PLATFORM_MODEL_SCHEMA_VERSION,
} from "./native-model-runtime";
import {
  createNativeToolDefinitions,
  migratedLegacyToolNames,
  nativeModelFacingName,
} from "./native-tool-definitions";
import {
  PlatformToolOperations,
  PLATFORM_TOOL_PROJECTION_SCHEMA_VERSION,
  type PlatformToolProjection,
} from "./platform-tool-operations";
import {
  computePlatformManifestDigest,
  createPlatformResourceLoader,
  type PlatformResourceManifest,
} from "./platform-resource-loader";
import {
  createPlatformSessionStore,
  type PlatformSessionJournalEntry,
  type PlatformSessionState,
  type PlatformSessionStateEvent,
  type PlatformSessionStore,
} from "./platform-session-store";
import {
  decodeFrame,
  encodeFrame,
  JsonObject,
  MAX_INLINE_TEXT_BYTES,
  RuntimeFrame,
} from "./protocol";
import { PI_RUNTIME_ADAPTER_FACTS_KEY } from "./runtime-adapter-facts";

export { PI_RUNTIME_ADAPTER_FACTS_KEY };

export const PI_RUNTIME_ADAPTER_FACTS_SCHEMA = "platform.agent-session-facts.v1" as const;

type SendFrame = (frame: RuntimeFrame) => void | Promise<void>;
type Finished = () => void;

export interface CodingAgentHostOptions {
  /** Current session-scoped model grant, or null before Python issues one. */
  readonly getGrant?: () => ModelGrant | null;
  /** Test seam: build the native runtime from the grant (fake stream). */
  readonly createModelRuntime?: (grant: ModelGrant) => Promise<NativeModelRuntimeHandle>;
}

interface AdapterFacts {
  readonly memory?: MemoryContext;
  readonly schemaVersion: typeof PI_RUNTIME_ADAPTER_FACTS_SCHEMA;
  readonly host: "coding-agent";
  readonly model: PlatformModelFact;
  readonly workspace: { readonly workspaceId: string };
  readonly approval: { readonly policyVersion: string };
  readonly resources: PlatformResourceManifest & {
    readonly workspaceRoot?: string;
    readonly platformRoot?: string;
  };
}

interface TurnRecord {
  readonly operationId: string;
  readonly sessionId: string;
  readonly turnId: string;
  readonly promptText: string;
  readonly modelRef: string;
  readonly tools: readonly JsonObject[];
  readonly facts: AdapterFacts;
}

interface PendingRestoredInvocation {
  readonly invocationId: string;
  readonly toolCallId: string;
  readonly toolName: string;
  readonly operationId: string;
  readonly sessionId: string;
  readonly turnId: string;
}

interface QueuedIntervention {
  readonly queueEntryId: string;
  readonly commandId: string;
  readonly idempotencyKey: string;
  readonly kind: "steering" | "followup";
  readonly text: string;
  readonly operationId: string;
  accepted: boolean;
  consumptionPending: boolean;
  consumed: boolean;
}

type PiCodingAgentModule = typeof import("@earendil-works/pi-coding-agent");

let piCodingAgentPromise: Promise<PiCodingAgentModule> | undefined;

function nativeImport<T>(specifier: string): Promise<T> {
  const loader = new Function("moduleName", "return import(moduleName);") as (moduleName: string) => Promise<T>;
  return loader(specifier);
}

function loadPiCodingAgent(): Promise<PiCodingAgentModule> {
  piCodingAgentPromise ??= nativeImport<PiCodingAgentModule>("@earendil-works/pi-coding-agent");
  return piCodingAgentPromise;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return undefined;
  return value as Record<string, unknown>;
}

function text(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) throw new Error(`coding-agent ${field} is invalid`);
  return value;
}

function exactKeys(record: Record<string, unknown>, allowed: ReadonlySet<string>, label: string): void {
  for (const key of Object.keys(record)) {
    if (!allowed.has(key)) throw new Error(`coding-agent ${label} is invalid`);
  }
}

const SECRET_KEYS = new Set([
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

function normalizedKey(key: string): string {
  return key.toLowerCase().replace(/-/g, "_");
}

function assertNoSecretKeys(value: unknown): void {
  if (Array.isArray(value)) {
    value.forEach(assertNoSecretKeys);
    return;
  }
  const record = asRecord(value);
  if (!record) return;
  for (const [key, nested] of Object.entries(record)) {
    if (SECRET_KEYS.has(normalizedKey(key))) throw new Error("coding-agent facts contain a forbidden credential field");
    assertNoSecretKeys(nested);
  }
}

function jsonObject(value: unknown, field: string): JsonObject {
  const record = asRecord(value);
  if (!record) throw new Error(`coding-agent ${field} is invalid`);
  return record as JsonObject;
}

function now(): string {
  return new Date().toISOString();
}

function id(prefix: string, sequence: number): string {
  return `${prefix}-${sequence.toString(36)}`;
}

function safeMessageDetail(_value: unknown): string {
  // User/model/tool content is not copied into lifecycle frames. Details are
  // deliberately stable so secrets cannot cross the renderer/public boundary.
  return "message completed";
}

function stableJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map((item) => stableJson(item)).join(",")}]`;
  const record = asRecord(value);
  if (record) {
    return `{${Object.keys(record).sort().map((key) => `${JSON.stringify(key)}:${stableJson(record[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function safePersistedError(value: unknown): string {
  const detail = textValue(value).trim();
  if (
    !detail
    || detail.length > 8_000
    || /api[_-]?key|authorization|bearer\s|sk-[a-z0-9]|[A-Za-z]:[\\/]|\\\\|\/(?:Users|home|var|tmp|etc|private|opt|mnt|workspace)(?:[\\/]|$)|https?:\/\/\S+|\?[^\s]+=/i.test(detail)
  ) {
    return "canonical tool execution failed";
  }
  return detail;
}

function persistedResultTimestamp(value: unknown): number {
  const completedAt = text(value, "completed_at");
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?Z$/.exec(completedAt);
  if (!match) {
    throw new Error("coding-agent completed_at is invalid");
  }
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = Number(match[6]);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const daysInMonth = month === 2 ? (leap ? 29 : 28) : [4, 6, 9, 11].includes(month) ? 30 : 31;
  if (year < 1 || year > 9999 || month < 1 || month > 12 || day < 1 || day > daysInMonth || hour > 23 || minute > 59 || second > 59) {
    throw new Error("coding-agent completed_at is invalid");
  }
  const timestamp = Date.parse(completedAt);
  if (!Number.isFinite(timestamp)) {
    throw new Error("coding-agent completed_at is invalid");
  }
  return timestamp;
}

function exactToolResultMessage(raw: Record<string, unknown>, pending: PendingRestoredInvocation): ToolResultMessage {
  const isError = raw.status !== "success";
  const output = raw.output === null || raw.output === undefined ? undefined : jsonObject(raw.output, "tool output");
  const resultRef = raw.result_ref === null || raw.result_ref === undefined ? undefined : jsonObject(raw.result_ref, "result_ref");
  const inlineText = typeof raw.inline_text === "string" ? raw.inline_text : undefined;
  let details: JsonObject;
  let contentText: string;
  if (!isError) {
    if (inlineText !== undefined) {
      contentText = inlineText;
      details = output || resultRef ? ({ ...(output || {}), ...(resultRef ? { result_ref: resultRef } : {}) } as JsonObject) : {};
    } else if (output) {
      details = output;
      contentText = stableJson(output);
    } else if (resultRef) {
      details = { result_ref: resultRef } as JsonObject;
      contentText = stableJson(details);
    } else {
      throw new Error("coding-agent successful tool result is incomplete");
    }
  } else {
    const errorCode = text(raw.error_code, "error_code");
    const errorMessage = safePersistedError(raw.error_message);
    details = {
      ...(output || {}),
      error_code: errorCode,
      error_message: errorMessage,
    } as JsonObject;
    contentText = errorMessage;
  }
  return {
    role: "toolResult",
    toolCallId: pending.toolCallId,
    toolName: pending.toolName,
    content: [{ type: "text", text: contentText }],
    details,
    isError,
    timestamp: persistedResultTimestamp(raw.completed_at),
  };
}

function messageRole(value: unknown): string {
  return textValue(asRecord(value)?.role);
}

function textValue(value: unknown): string {
  return typeof value === "string" ? value : value == null ? "" : String(value);
}

function contentText(value: unknown): string {
  if (typeof value === "string") return value;
  if (!Array.isArray(value)) return "";
  return value.map((item) => {
    const record = asRecord(item);
    return record?.type === "text" ? textValue(record.text) : "";
  }).join("");
}

function messageText(message: unknown): string {
  const record = asRecord(message);
  return contentText(record?.content);
}

const VIRTUAL_WORKSPACE_ROOT = "/workspace";
const VIRTUAL_AGENT_ROOT = "/agent";

function sanitizeNativePromptPaths(value: string): string {
  // The published native builder includes documentation paths from its own
  // installed package.  Keep the native prompt text, but project those
  // implementation paths to a stable virtual label before the Python broker
  // or the durable model-request journal can observe them.
  return value.replace(
    /(?:[A-Za-z]:[\\/]|\/)[^\r\n]*?node_modules[\\/](?:@[^\\/]+[\\/])?pi-coding-agent[\\/][^\s"'`<>]+/gi,
    "/pi-docs",
  );
}

function brokerJsonValue(value: unknown): unknown {
  if (value == null || typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return value;
  }
  if (Array.isArray(value)) return value.map((item) => brokerJsonValue(item));
  const record = asRecord(value);
  if (!record) return undefined;
  const result: Record<string, unknown> = {};
  for (const [key, nested] of Object.entries(record)) {
    if (/^(api[_-]?key|authorization|bearer|credential|password|provider_secret|runtime_token|secret|token)$/i.test(key.replace(/-/g, "_"))) continue;
    const safe = brokerJsonValue(nested);
    if (safe !== undefined) result[key] = safe;
  }
  return result;
}

function protocolMessageForBudget(message: Message): Record<string, unknown> {
  const value = asRecord(message) || {};
  const result: Record<string, unknown> = {};
  for (const [key, nested] of Object.entries(value)) {
    if (key === "timestamp" || key === "api" || key === "provider" || key === "model") continue;
    const safe = brokerJsonValue(nested);
    if (safe !== undefined) result[key] = safe;
  }
  return result;
}

function assertBrokerMessageBudget(messages: readonly Message[]): void {
  for (const message of messages) {
    const serialized = JSON.stringify(protocolMessageForBudget(message));
    if (Buffer.byteLength(serialized, "utf8") > MAX_INLINE_TEXT_BYTES) {
      throw new Error("coding-agent model message exceeds inline byte budget");
    }
  }
}

function contextForBroker(context: Context): Context {
  const systemPrompt = context.systemPrompt;
  if (!systemPrompt) {
    assertBrokerMessageBudget(context.messages);
    return context;
  }
  const safeSystemPrompt = sanitizeNativePromptPaths(systemPrompt);
  const safeMessages = context.messages.map((message) => {
    const record = asRecord(message);
    if (record?.role !== "system") return message;
    const content = record.content;
    if (typeof content === "string") return { ...record, content: sanitizeNativePromptPaths(content) } as unknown as Message;
    if (!Array.isArray(content)) return message;
    return {
      ...record,
      content: content.map((item) => {
        const itemRecord = asRecord(item);
        return itemRecord?.type === "text" && typeof itemRecord.text === "string"
          ? { ...itemRecord, text: sanitizeNativePromptPaths(itemRecord.text) }
          : item;
      }),
    } as unknown as Message;
  });
  const first = context.messages[0] as unknown as Record<string, unknown> | undefined;
  if (first?.role === "system") {
    const result = { ...context, systemPrompt: safeSystemPrompt, messages: safeMessages };
    assertBrokerMessageBudget(result.messages);
    return result;
  }
  // Pi's public Context keeps the generated system prompt separate from its
  // Message[] history.  Preserve the frozen runtime envelope by projecting it
  // into the existing messages field only at the Python model seam; it is not
  // written into the SDK session store or any renderer DTO.
  const systemMessage = {
    role: "system",
    content: [{ type: "text", text: safeSystemPrompt }],
  } as unknown as Message;
  const result = { ...context, systemPrompt: safeSystemPrompt, messages: [systemMessage, ...safeMessages] };
  assertBrokerMessageBudget(result.messages);
  return result;
}

function parseModelFact(value: unknown): PlatformModelFact {
  const record = asRecord(value);
  if (!record) throw new Error("coding-agent model fact is incomplete");
  assertNoSecretKeys(record);
  exactKeys(record, new Set([
    "schemaVersion",
    "provider",
    "modelId",
    "api",
    "name",
    "reasoning",
    "input",
    "contextWindow",
    "maxTokens",
    "baseUrl",
  ]), "model fact");
  if (record.schemaVersion !== PLATFORM_MODEL_SCHEMA_VERSION) throw new Error("coding-agent model fact is unsupported");
  return record as unknown as PlatformModelFact;
}

function parseFacts(value: unknown): AdapterFacts {
  const record = asRecord(value);
  if (!record) throw new Error("coding-agent adapter facts are unavailable");
  assertNoSecretKeys(record);
  exactKeys(record, new Set(["schemaVersion", "host", "model", "workspace", "approval", "resources", "memory"]), "adapter facts");
  if (record.schemaVersion !== PI_RUNTIME_ADAPTER_FACTS_SCHEMA || record.host !== "coding-agent") {
    throw new Error("coding-agent adapter facts are unsupported");
  }
  const workspace = asRecord(record.workspace);
  if (!workspace) throw new Error("coding-agent Workspace fact is incomplete");
  exactKeys(workspace, new Set(["workspaceId"]), "Workspace fact");
  const approval = asRecord(record.approval);
  if (!approval) throw new Error("coding-agent approval fact is incomplete");
  exactKeys(approval, new Set(["policyVersion"]), "approval fact");
  const resources = asRecord(record.resources);
  if (!resources) throw new Error("coding-agent resource fact is incomplete");
  exactKeys(resources, new Set([
    "schemaVersion",
    "resources",
    "totalByteSize",
    "manifestDigest",
    "workspaceRoot",
    "platformRoot",
  ]), "resource fact");
  if (resources.schemaVersion !== "platform.resource-manifest.v1" || !Array.isArray(resources.resources)) {
    throw new Error("coding-agent resource fact is unsupported");
  }
  const hasManifestFacts = resources.totalByteSize !== undefined || resources.manifestDigest !== undefined;
  if (!hasManifestFacts && resources.resources.length !== 0) {
    throw new Error("coding-agent resource fact is unsupported");
  }
  if (hasManifestFacts && (resources.totalByteSize === undefined || resources.manifestDigest === undefined)) {
    throw new Error("coding-agent resource fact is incomplete");
  }
  const manifest: PlatformResourceManifest = hasManifestFacts
    ? {
        schemaVersion: "platform.resource-manifest.v1",
        resources: resources.resources as PlatformResourceManifest["resources"],
        totalByteSize: resources.totalByteSize as number,
        manifestDigest: resources.manifestDigest as string,
      }
    : {
        schemaVersion: "platform.resource-manifest.v1",
        resources: [],
        totalByteSize: 0,
        manifestDigest: computePlatformManifestDigest({
          schemaVersion: "platform.resource-manifest.v1",
          resources: [],
          totalByteSize: 0,
        }),
      };
  for (const rootKey of ["workspaceRoot", "platformRoot"] as const) {
    if (resources[rootKey] !== undefined && typeof resources[rootKey] !== "string") {
      throw new Error("coding-agent resource root is invalid");
    }
  }
  if (manifest.resources.length > 0 && typeof resources.workspaceRoot !== "string") {
    throw new Error("coding-agent resource roots are incomplete");
  }
  if (
    manifest.resources.some((entry) => asRecord(entry)?.trustOrigin === "platform")
    && typeof resources.platformRoot !== "string"
  ) throw new Error("coding-agent platform resource root is incomplete");
  return {
    schemaVersion: PI_RUNTIME_ADAPTER_FACTS_SCHEMA,
    host: "coding-agent",
    model: parseModelFact(record.model),
    ...(record.memory !== undefined ? { memory: parseMemoryContext(record.memory) } : {}),
    workspace: { workspaceId: text(workspace.workspaceId, "Workspace fact") },
    approval: { policyVersion: text(approval.policyVersion, "approval fact") },
    resources: {
      ...manifest,
      ...(typeof resources.workspaceRoot === "string" ? { workspaceRoot: resources.workspaceRoot } : {}),
      ...(typeof resources.platformRoot === "string" ? { platformRoot: resources.platformRoot } : {}),
    },
  };
}

function projectionFromTools(tools: readonly JsonObject[]): PlatformToolProjection {
  const projected = tools.map((raw, index) => {
    const record = asRecord(raw);
    if (!record) throw new Error(`coding-agent tool ${index} is invalid`);
    const name = text(record.name, `tool ${index} name`);
    const description = text(record.description, `tool ${index} description`);
    const parameters = jsonObject(record.parameters, `tool ${index} parameters`);
    return {
      name,
      label: name,
      description,
      parameters,
      executionMode: "sequential" as const,
    };
  });
  return {
    schemaVersion: PLATFORM_TOOL_PROJECTION_SCHEMA_VERSION,
    tools: projected,
  };
}

function regularTools(value: unknown): JsonObject[] {
  if (!Array.isArray(value)) throw new Error("coding-agent turn tools are invalid");
  return value.flatMap((item) => {
    const record = asRecord(item);
    if (!record || record[PI_RUNTIME_ADAPTER_FACTS_KEY] !== undefined) return [];
    return [record as JsonObject];
  });
}

function parseStartTurn(frame: RuntimeFrame): TurnRecord {
  const payload = asRecord(frame.payload);
  const raw = asRecord(payload?.turn);
  if (!raw) throw new Error("coding-agent start turn is invalid");
  const tools = regularTools(raw.tools);
  const marker = Array.isArray(raw.tools)
    ? raw.tools.map(asRecord).find((item) => item?.[PI_RUNTIME_ADAPTER_FACTS_KEY] !== undefined)?.[PI_RUNTIME_ADAPTER_FACTS_KEY]
    : undefined;
  const facts = parseFacts(marker);
  assertMemoryScope(facts.memory, text(raw.session_id, "session_id"), text(raw.turn_id, "turn_id"), facts.workspace.workspaceId);
  return {
    operationId: text(raw.operation_id, "operation_id"),
    sessionId: text(raw.session_id, "session_id"),
    turnId: text(raw.turn_id, "turn_id"),
    promptText: text(raw.prompt_text, "prompt_text"),
    modelRef: text(raw.model_ref, "model_ref"),
    tools,
    facts,
  };
}

function factsFromSessionState(state: PlatformSessionState, adapterFacts?: unknown): AdapterFacts {
  if (!state.model) throw new Error("coding-agent restore model fact is unavailable");
  if (!state.workspace_id || !state.approval_policy_version) {
    throw new Error("coding-agent restore Workspace or approval fact is unavailable");
  }
  const model = parseModelFact(state.model);
  if (adapterFacts !== undefined && adapterFacts !== null) {
    const rebuilt = parseFacts(adapterFacts);
    if (rebuilt.resources.manifestDigest !== state.resource_manifest_digest) {
      throw new Error("coding-agent restore resource manifest digest conflict");
    }
    if (
      rebuilt.workspace.workspaceId !== state.workspace_id
      || rebuilt.approval.policyVersion !== state.approval_policy_version
    ) {
      throw new Error("coding-agent restore adapter facts conflict");
    }
    return { ...rebuilt, model };
  }
  const emptyResources = {
    schemaVersion: "platform.resource-manifest.v1" as const,
    resources: [],
    totalByteSize: 0,
    manifestDigest: computePlatformManifestDigest({
      schemaVersion: "platform.resource-manifest.v1",
      resources: [],
      totalByteSize: 0,
    }),
  };
  if (state.resource_manifest_digest !== emptyResources.manifestDigest) {
    throw new Error("coding-agent restore resource manifest is unavailable");
  }
  return {
    schemaVersion: PI_RUNTIME_ADAPTER_FACTS_SCHEMA,
    host: "coding-agent",
    model,
    workspace: { workspaceId: state.workspace_id },
    approval: { policyVersion: state.approval_policy_version },
    resources: emptyResources,
  };
}

function parseRestore(frame: RuntimeFrame): {
  turn: TurnRecord;
  pending: PendingRestoredInvocation | null;
  messages: JsonObject[];
  sessionState?: PlatformSessionState;
} {
  const payload = asRecord(frame.payload);
  const restoreState = asRecord(payload?.restore_state);
  const restoredSessionState = payload?.session_state as PlatformSessionState | null | undefined;
  const adapterFacts = payload?.adapter_facts;
  if (!restoreState && !restoredSessionState) throw new Error("coding-agent restore state is unavailable");
  if (restoredSessionState) {
    const sourceOperationId = typeof payload?.source_operation_id === "string" ? payload.source_operation_id : null;
    if (restoredSessionState.session_id !== frame.session_id
      || (restoredSessionState.operation_id !== frame.operation_id
        && sourceOperationId !== restoredSessionState.operation_id)) {
      throw new Error("coding-agent restore session-state correlation conflict");
    }
  }
  const pending = restoreState ? asRecord(restoreState.pending_invocation) : null;
  const sessionState = restoredSessionState || undefined;
  const sessionId = pending ? text(pending.session_id, "restore session_id") : text(sessionState?.session_id, "restore session_id");
  const operationId = pending ? text(pending.operation_id, "restore operation_id") : text(sessionState?.operation_id, "restore operation_id");
  const turnId = pending ? text(pending.turn_id, "restore turn_id") : text(sessionState?.turn_id, "restore turn_id");
  const messages = pending && restoreState && Array.isArray(restoreState.messages)
    ? restoreState.messages.map((item) => jsonObject(item, "restore message"))
    : [];
  if (pending && messages.length < 2) throw new Error("coding-agent restore messages are incomplete");
  const tools = pending && restoreState ? regularTools(restoreState.tools) : [...(sessionState?.tools || [])];
  const facts = pending && restoreState
    ? parseFacts(Array.isArray(restoreState.tools)
      ? restoreState.tools.map(asRecord).find((item) => item?.[PI_RUNTIME_ADAPTER_FACTS_KEY] !== undefined)?.[PI_RUNTIME_ADAPTER_FACTS_KEY]
      : undefined)
    : factsFromSessionState(sessionState as PlatformSessionState, adapterFacts);
  const pendingRecord = pending
    ? {
        invocationId: text(pending.invocation_id, "restore invocation_id"),
        toolCallId: text(pending.tool_call_id, "restore tool_call_id"),
        // The persisted invocation carries the Gateway canonical name; the
        // SDK history must stay consistent with the model-facing name the
        // assistant toolCall was issued under.
        toolName: nativeModelFacingName(text(pending.canonical_tool_name, "restore tool name"))
          ?? text(pending.canonical_tool_name, "restore tool name"),
        operationId,
        sessionId,
        turnId,
      }
    : null;
  assertMemoryScope(facts.memory, sessionId, turnId, facts.workspace.workspaceId);
  return {
    turn: {
      operationId,
      sessionId,
      turnId,
      promptText: "",
      modelRef: pending && restoreState ? text(restoreState.model_ref, "restore model_ref") : text(sessionState?.model?.modelId, "restore model_ref"),
      tools,
      facts,
    },
    pending: pendingRecord,
    messages,
    ...(sessionState ? { sessionState } : {}),
  };
}

function encodeForTransport(frame: RuntimeFrame): RuntimeFrame {
  return decodeFrame(encodeFrame(frame));
}

export class CodingAgentHost {
  private readonly sendFrame: SendFrame;
  private readonly onFinished: Finished;
  private readonly pendingInterventions = new Map<string, QueuedIntervention>();
  private readonly messageIds = new WeakMap<object, string>();
  private readonly assistantChunkCounts = new Map<string, number>();
  private turn: TurnRecord | null = null;
  private memorySuppressedForCompaction = false;
  private session: AgentSession | null = null;
  private store: PlatformSessionStore | null = null;
  private toolOperations: PlatformToolOperations | null = null;
  private nativeDefinitions: ReadonlyMap<string, ToolDefinition> | null = null;
  private modelRuntime: ModelRuntime | null = null;
  private model: Model<Api> | null = null;
  private sessionToolDefinitions: readonly ToolDefinition[] | null = null;
  private unsubscribe: (() => void) | undefined;
  private pendingRestore: PendingRestoredInvocation | null = null;
  private approvalId: string | null = null;
  private restoreRun: Promise<void> | null = null;
  private closeRun: Promise<void> | null = null;
  private initializeRun: Promise<void> | null = null;
  private outbound = Promise.resolve();
  private outboundError: unknown = null;
  private modelBoundaryError: Error | null = null;
  private sequence = 0;
  private messageSequence = 0;
  private lastAssistantMessageId: string | null = null;
  private currentAssistantMessageId: string | null = null;
  private disposed = false;
  private cancelled = false;
  private finished = false;
  private journalEntryCount = 0;
  private activeToolNames: string[] = [];
  private terminal: "completed" | "failed" | null = null;
  private agentSessionDisposeCount = 0;
  private platformStoreDisposeCount = 0;
  private sessionSignature: string | null = null;
  private settledTurn: TurnRecord | null = null;
  private maintenanceTurn: TurnRecord | null = null;

  private readonly options: CodingAgentHostOptions;

  constructor(sendFrame: SendFrame, onFinished: Finished, options: CodingAgentHostOptions = {}) {
    if (typeof sendFrame !== "function" || typeof onFinished !== "function") {
      throw new Error("coding-agent host configuration is incomplete");
    }
    if (options.getGrant !== undefined && typeof options.getGrant !== "function") {
      throw new Error("coding-agent host grant accessor is invalid");
    }
    if (options.createModelRuntime !== undefined && typeof options.createModelRuntime !== "function") {
      throw new Error("coding-agent host model runtime factory is invalid");
    }
    this.sendFrame = sendFrame;
    this.onFinished = onFinished;
    this.options = options;
  }

  getSessionManager(): SessionManager {
    if (!this.store) throw new Error("coding-agent session is not initialized");
    return this.store.sessionManager;
  }

  getActiveToolNames(): string[] {
    return this.session?.getActiveToolNames() || [...this.activeToolNames];
  }

  getJournalEntryCount(): number {
    return this.journalEntryCount;
  }

  getDisposeCounts(): { agentSession: number; platformStore: number } {
    return {
      agentSession: this.agentSessionDisposeCount,
      platformStore: this.platformStoreDisposeCount,
    };
  }

  getSessionState(): PlatformSessionState {
    if (!this.store) throw new Error("coding-agent session is not initialized");
    return this.store.getState();
  }

  async compact(customInstructions?: string): Promise<void> {
    const session = this.session;
    if (!session || this.disposed || this.cancelled) throw new Error("coding-agent compaction is unavailable");
    try {
      await session.compact(customInstructions);
      await session.waitForIdle();
      if (this.modelBoundaryError) throw this.modelBoundaryError;
      await this.flushOutbound();
    } catch (_error) {
      if (this.cancelled) throw new Error("coding-agent compaction was cancelled");
      console.error("coding-agent compaction failed:", _error);
      throw new Error("coding-agent compaction failed");
    }
  }

  async navigateTree(targetId: string, options?: { summarize?: boolean; customInstructions?: string }): Promise<void> {
    const session = this.session;
    const store = this.store;
    if (!session || !store || this.disposed || this.cancelled) throw new Error("coding-agent tree navigation is unavailable");
    await session.navigateTree(text(targetId, "tree target"), {
      summarize: options?.summarize === true,
      customInstructions: options?.customInstructions,
    });
    store.notifyNativeState("tree_changed", "branch");
    await this.flushOutbound();
  }

  /**
   * Execute one durable session-tree maintenance command (branch/compaction).
   * The command was committed to the Python journal before transport, so the
   * host re-validates the exact envelope correlation and then drives the
   * already-hosted native SDK operation.  Authoritative state flows back
   * through the store's native session-state notifications.
   */
  async applySessionMaintenance(frame: RuntimeFrame): Promise<void> {
    if (frame.type !== "runtime.navigate_tree" && frame.type !== "runtime.compact") {
      throw new Error("coding-agent session maintenance type is invalid");
    }
    const store = this.store;
    if (!store || this.disposed || this.cancelled) throw new Error("coding-agent session maintenance is unavailable");
    if (this.turn) throw new Error("coding-agent session maintenance requires a settled turn");
    const payload = asRecord(frame.payload);
    const command = asRecord(payload?.[frame.type === "runtime.navigate_tree" ? "navigate" : "compact"]);
    if (!command) throw new Error("coding-agent session maintenance is invalid");
    const sessionId = store.getState().session_id;
    if (
      frame.session_id !== sessionId
      || command.session_id !== sessionId
      || command.operation_id !== frame.operation_id
      || frame.correlation_id !== text(command.command_id, "command_id")
    ) throw new Error("coding-agent session maintenance correlation conflict");
    text(command.idempotency_key, "idempotency_key");
    const customInstructions = typeof command.custom_instructions === "string" ? command.custom_instructions : undefined;
    this.ensureMaintenanceAdapters(frame.operation_id);
    if (frame.type === "runtime.navigate_tree") {
      await this.navigateTree(text(command.target_id, "target_id"), {
        summarize: command.summarize === true,
        customInstructions,
      });
      return;
    }
    await this.compact(customInstructions);
  }

  /**
   * Durable maintenance arrives only after the turn settles, and the settled
   * turn dropped its adapters. Compaction and summarized navigation still
   * need the per-operation tool projection, so the adapters are rebuilt from
   * the settled turn with the maintenance command's operation identity.
   */
  private ensureMaintenanceAdapters(operationId: string): void {
    // The adapters carry the operation id (Gateway invocations from
    // maintenance commands are tagged with it), so a different maintenance
    // command must rebuild them; an idempotent retry of the same command
    // reuses the adapters it already has.
    if (this.toolOperations && this.maintenanceTurn?.operationId === operationId) return;
    const settled = this.settledTurn;
    if (!settled || !this.session || !this.store) {
      throw new Error("coding-agent session maintenance adapters are unavailable");
    }
    this.maintenanceTurn = { ...settled, operationId };
    this.createTurnAdapters(this.maintenanceTurn);
  }

  async start(frame: RuntimeFrame): Promise<void> {
    if (this.turn || this.disposed) throw new Error("coding-agent host is already active");
    const turn = parseStartTurn(frame);
    this.beginTurn(turn);
    try {
      if (!this.session) {
        this.initializeRun ??= this.initialize([], turn);
      } else {
        this.prepareTurn(turn);
      }
      if (!this.initializeRun) throw new Error("coding-agent session initialization is unavailable");
      await this.initializeRun;
      if (this.cancelled || this.disposed) throw new Error("coding-agent turn was cancelled during initialization");
      this.emitLifecycle("turn.started", { turn_id: turn.turnId });
      await this.flushOutbound();
      await this.session!.prompt(turn.promptText);
      await this.session!.waitForIdle();
      if (this.modelBoundaryError) throw this.modelBoundaryError;
      await this.flushOutbound();
      if (this.cancelled) {
        this.emitTerminal("cancelled");
        throw new Error("coding-agent turn was cancelled");
      }
      this.emitTerminal("completed", true);
      await this.flushOutbound();
    } catch (error) {
      if (this.turn) this.emitFailure(this.cancelled ? "cancelled" : "coding_agent_failed");
      try { await this.flushOutbound(); } catch (_transportError) { /* preserve the original turn failure */ }
      await this.settleTurn();
      if (!this.session) await this.close();
      throw error instanceof Error ? new Error("coding-agent host failed") : new Error("coding-agent host failed");
    } finally {
      await this.settleTurn();
      this.finishTurnOnce();
    }
  }

  async restore(frame: RuntimeFrame): Promise<void> {
    if (this.turn || this.session || this.store || this.disposed) throw new Error("coding-agent restore requires a fresh host");
    const restored = parseRestore(frame);
    this.beginTurn(restored.turn);
    this.pendingRestore = restored.pending;
    try {
      this.initializeRun ??= this.initialize(restored.messages, restored.turn, restored.sessionState);
      await this.initializeRun;
      if (this.cancelled || this.disposed) throw new Error("coding-agent restore was cancelled during initialization");
    } catch (error) {
      if (!this.terminal) this.emitFailure(this.cancelled ? "cancelled" : "restore_failed");
      try { await this.flushOutbound(); } catch (_transportError) { /* preserve the original restore failure */ }
      await this.settleTurn();
      if (!this.session) await this.close();
      this.finishTurnOnce();
      throw error instanceof Error ? new Error("coding-agent restore failed") : new Error("coding-agent restore failed");
    }
  }

  async enqueue(frame: RuntimeFrame): Promise<void> {
    const turn = this.requireTurn();
    const payload = asRecord(frame.payload);
    if (frame.type !== "runtime.enqueue_steering" && frame.type !== "runtime.enqueue_followup") {
      throw new Error("coding-agent intervention type is invalid");
    }
    const command = asRecord(payload?.[frame.type === "runtime.enqueue_steering" ? "steering" : "followup"]);
    if (!command) throw new Error("coding-agent intervention is invalid");
    if (
      frame.session_id !== turn.sessionId
      || command.session_id !== turn.sessionId
      || command.operation_id !== frame.operation_id
    ) throw new Error("coding-agent intervention correlation conflict");
    const commandTurnId = text(command.turn_id, "intervention turn_id");
    if (commandTurnId !== turn.turnId) throw new Error("coding-agent intervention turn conflict");
    const queueEntryId = text(command.queue_entry_id, "queue_entry_id");
    if (frame.correlation_id !== queueEntryId) throw new Error("coding-agent intervention correlation conflict");
    const commandId = text(command.command_id, "command_id");
    const idempotencyKey = text(command.idempotency_key, "idempotency_key");
    const intervention: QueuedIntervention = {
      queueEntryId,
      commandId,
      idempotencyKey,
      kind: frame.type === "runtime.enqueue_steering" ? "steering" : "followup",
      text: text(command.text, "text"),
      operationId: frame.operation_id,
      accepted: false,
      consumptionPending: false,
      consumed: false,
    };
    if (this.cancelled || this.disposed || !this.session) throw new Error("coding-agent intervention is stale");
    const existing = this.pendingInterventions.get(queueEntryId);
    if (existing) {
      if (existing.commandId !== commandId || existing.idempotencyKey !== idempotencyKey || existing.text !== intervention.text || existing.kind !== intervention.kind) {
        throw new Error("coding-agent intervention identity conflict");
      }
      if (existing.operationId !== intervention.operationId) throw new Error("coding-agent intervention identity conflict");
      return;
    }
    this.pendingInterventions.set(queueEntryId, intervention);
    try {
      // The public prompt option is the SDK's native steering/follow-up
      // queue. It is deliberately used instead of a second Agent loop.
      await this.session.prompt(intervention.text, {
        streamingBehavior: intervention.kind === "steering" ? "steer" : "followUp",
      });
      if (this.modelBoundaryError) throw this.modelBoundaryError;
      intervention.accepted = true;
      this.emitLifecycle("queue.accepted", {
        turn_id: turn.turnId,
        queue_entry_id: queueEntryId,
        command_id: commandId,
        idempotency_key: idempotencyKey,
        kind: intervention.kind,
        state: "accepted",
      }, queueEntryId, intervention.operationId);
      if (intervention.consumptionPending) this.emitConsumed(intervention);
      await this.flushOutbound();
    } catch (error) {
      this.pendingInterventions.delete(queueEntryId);
      throw error instanceof Error ? new Error("coding-agent intervention rejected") : new Error("coding-agent intervention rejected");
    }
  }

  cancel(frame?: RuntimeFrame): void {
    const turn = this.requireTurn();
    if (frame) {
      const payload = asRecord(frame.payload);
      const cancel = asRecord(payload?.cancel);
      if (
        frame.type !== "runtime.cancel"
        || !cancel
        || frame.session_id !== turn.sessionId
        || frame.correlation_id !== turn.turnId
        || text(cancel.session_id, "cancel session_id") !== turn.sessionId
        || text(cancel.operation_id, "cancel operation_id") !== frame.operation_id
      ) {
        throw new Error("coding-agent cancellation correlation conflict");
      }
      if (text(cancel.target_operation_id, "target_operation_id") !== turn.operationId) throw new Error("coding-agent cancellation target conflict");
    }
    if (this.cancelled || this.disposed) return;
    this.cancelled = true;
    this.pendingRestore = null;
    if (!this.terminal) this.emitTerminal("cancelled");
    void this.abortCurrentTurn();
  }

  async close(): Promise<void> {
    if (this.closeRun) return this.closeRun;
    this.closeRun = (async () => {
      try {
        try { await this.initializeRun; } catch (_initializeError) { /* dispose partial composition below */ }
        await this.settleTurn();
      } catch (_error) {
        // Dispose below is still deterministic when the SDK abort rejects.
      }
      this.finishTurnOnce();
      this.dispose();
    })();
    return this.closeRun;
  }

  private async settleTurn(): Promise<void> {
    this.toolOperations?.abort();
    try {
      if (this.session?.isCompacting) {
        this.session.abortCompaction();
        // The public SDK abort path intentionally settles without always
        // emitting compaction_end. Persist the fail-closed cancellation fact
        // at the platform boundary so recovery never treats an interrupted
        // compaction as committed.
        this.store?.notifyNativeState("compaction_aborted", "compaction_end");
      }
      if (this.session && !this.session.isIdle) await this.session.abort();
    } catch (_error) {
      // A subsequent session teardown remains the final orphan-promise guard.
    }
  }

  private async abortCurrentTurn(): Promise<void> {
    try { await this.initializeRun; } catch (_initializeError) { /* the caller owns the failure */ }
    await this.settleTurn();
    this.finishTurnOnce();
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.unsubscribe?.();
    this.unsubscribe = undefined;
    this.toolOperations?.abort();
    // The SDK session and the platform observer have separate lifetimes. Both
    // are disposed exactly once, with the observer removed after the SDK has
    // stopped producing append events.
    if (this.session) {
      this.session.dispose();
      this.agentSessionDisposeCount += 1;
    }
    if (this.store) {
      this.store.dispose();
      this.platformStoreDisposeCount += 1;
    }
    this.session = null;
    this.toolOperations = null;
    this.nativeDefinitions = null;
    this.modelRuntime = null;
    this.model = null;
    this.sessionToolDefinitions = null;
    this.maintenanceTurn = null;
  }

  handleFrame(frame: RuntimeFrame): boolean {
    if (!this.turn || frame.session_id !== this.turn.sessionId) return false;
    if (frame.type === "runtime.resolve_approval") return this.handleApprovalResolution(frame);
    if (frame.type === "tool.result" || frame.type === "tool.error") {
      if (this.pendingRestore) {
        if (frame.correlation_id !== this.pendingRestore.invocationId || frame.session_id !== this.pendingRestore.sessionId || frame.operation_id !== this.pendingRestore.operationId) {
          return false;
        }
        void this.resumeExactToolResult(frame);
        return true;
      }
      const normalized = this.normalizeResultRef(frame);
      return this.toolOperations?.handleFrame(normalized) || false;
    }
    return false;
  }

  private beginTurn(turn: TurnRecord): void {
    if (this.turn || this.disposed) throw new Error("coding-agent host is already active");
    if (this.store && turn.sessionId !== this.store.sessionId) {
      throw new Error("coding-agent session correlation conflict");
    }
    if (this.sessionSignature && this.sessionSignature !== this.turnSignature(turn)) {
      throw new Error("coding-agent session facts conflict");
    }
    this.turn = turn;
    this.pendingRestore = null;
    this.approvalId = null;
    this.restoreRun = null;
    this.maintenanceTurn = null;
    this.outboundError = null;
    this.modelBoundaryError = null;
    this.cancelled = false;
    this.finished = false;
    this.terminal = null;
    this.assistantChunkCounts.clear();
    this.lastAssistantMessageId = null;
    this.currentAssistantMessageId = null;
    this.toolOperations = null;
  }

  private turnSignature(turn: TurnRecord): string {
    const { memory: _memory, ...sessionFacts } = turn.facts;
    return stableJson({
      modelRef: turn.modelRef,
      tools: turn.tools,
      facts: sessionFacts,
    });
  }

  private prepareTurn(turn: TurnRecord): void {
    if (!this.store || !this.session) throw new Error("coding-agent session is unavailable");
    if (this.store.sessionId !== turn.sessionId) throw new Error("coding-agent session correlation conflict");
    const signature = this.turnSignature(turn);
    if (this.sessionSignature && this.sessionSignature !== signature) {
      throw new Error("coding-agent session facts conflict");
    }
    this.sessionSignature ??= signature;
    this.createTurnAdapters(turn);
  }

  private createTurnAdapters(turn: TurnRecord): void {
    this.sessionSignature ??= this.turnSignature(turn);
    this.toolOperations = new PlatformToolOperations({
      sessionId: turn.sessionId,
      operationId: turn.operationId,
      turnId: turn.turnId,
      projection: projectionFromTools(turn.tools),
      workspace: turn.facts.workspace,
      approval: turn.facts.approval,
      sendFrame: (frame) => this.emitFrame(frame),
    });
    if (!this.modelRuntime || !this.model) throw new Error("coding-agent native model runtime is unavailable");
    const projectedTools = this.toolOperations.getToolDefinitions();
    if (projectedTools.length !== turn.tools.length) throw new Error("coding-agent tool projection failed closed");
    // Phase D composition: migrated families render from the Pi-native
    // factories (model-facing native names, native schema/truncation); the
    // remaining canonical tools stay projection-driven. Order follows the
    // Python projection exactly.
    const nativeByCanonical = this.nativeDefinitions ?? new Map<string, ToolDefinition>();
    const composedTools = turn.tools.map((tool, index) => {
      const canonical = text(asRecord(tool)?.name, `tool ${index} name`);
      return nativeByCanonical.get(canonical) ?? projectedTools[index];
    });
    const modelFacingNames = turn.tools.map((tool) => {
      const canonical = text(asRecord(tool)?.name, "tool name");
      return nativeModelFacingName(canonical) ?? canonical;
    });
    if (!this.sessionToolDefinitions) {
      this.sessionToolDefinitions = turn.tools.map((tool, index) => {
        const canonical = text(asRecord(tool)?.name ?? "", `tool ${index} name`);
        const native = nativeByCanonical.get(canonical);
        if (native) return native;
        // Projection-driven definitions re-dispatch through the current
        // turn's operations; native definitions already resolve the current
        // Gateway transport inside their operations closures, so they keep
        // their own execute.
        const definition = projectedTools[index];
        return {
          ...definition,
          execute: (...args: unknown[]) => {
            const active = this.toolOperations;
            const current = active?.getToolDefinitions().find((item) => item.name === canonical);
            if (!current) throw new Error("coding-agent tool operation is unavailable");
            return (current.execute as unknown as (...parameters: unknown[]) => Promise<unknown>)(...args);
          },
        } as unknown as ToolDefinition;
      }) as unknown as readonly ToolDefinition[];
    } else if (this.sessionToolDefinitions.some((definition, index) => definition.name !== composedTools[index]?.name)) {
      throw new Error("coding-agent tool projection changed across turns");
    }
    if (this.session) {
      const active = this.session.getActiveToolNames();
      if (active.length !== modelFacingNames.length || active.some((name, index) => name !== modelFacingNames[index])) {
        throw new Error("coding-agent tool activation changed across turns");
      }
    }
    this.activeToolNames = [...modelFacingNames];
  }

  private async initialize(
    initialMessages: readonly JsonObject[],
    turn: TurnRecord,
    restoreState?: PlatformSessionState,
  ): Promise<void> {
    if (this.session || this.store) throw new Error("coding-agent session was initialized twice");
    const sdk = await loadPiCodingAgent();
    // Python grants the provider credential for this session over the private
    // transport. The native runtime holds it in memory only; the secret-free
    // adapter facts remain the journaled model identity, so both must agree.
    const grant = this.options.getGrant?.() ?? null;
    if (!grant) throw new Error("coding-agent model grant is unavailable");
    if (
      grant.providerId !== turn.facts.model.provider
      || grant.modelId !== turn.facts.model.modelId
      || grant.api !== turn.facts.model.api
    ) throw new Error("coding-agent model grant correlation conflict");
    const handle = await (this.options.createModelRuntime ?? createNativeModelRuntime)(grant);
    const memoryBudget = Math.min(4096, Math.max(0, Math.floor((turn.facts.model.contextWindow - turn.facts.model.maxTokens) / 8)));
    // Path hygiene applies to every model request leaving this process for a
    // hosted provider: strip host paths and enforce the frozen inline budget.
    // Both dispatch entries (stream / streamSimple) must be covered — the SDK
    // Agent uses streamSimple while session-level flows may call stream. The
    // SDK treats a thrown stream boundary as non-fatal, so the failure must
    // also land on modelBoundaryError to fail the turn closed.
    const hygiene = <A extends unknown[]>(fn: (...args: A) => unknown, injectMemory = false): ((...args: A) => unknown) =>
      (...args: A) => {
        try {
          const memory = injectMemory && !this.memorySuppressedForCompaction ? this.turn?.facts.memory : undefined;
          if (memory && memory.totalBytes > memoryBudget) {
            throw new Error("coding-agent memory exceeds model budget");
          }
          args[1] = contextForBroker(withMemoryContext(args[1] as Context, memory));
        } catch (error) {
          this.modelBoundaryError = new Error("coding-agent model request was rejected");
          throw error;
        }
        return fn(...args);
      };
    handle.runtime.streamSimple = hygiene(handle.runtime.streamSimple.bind(handle.runtime), true) as typeof handle.runtime.streamSimple;
    handle.runtime.stream = hygiene(handle.runtime.stream.bind(handle.runtime)) as typeof handle.runtime.stream;
    this.modelRuntime = handle.runtime;
    this.model = handle.model;
    const root = turn.facts.resources.workspaceRoot || process.cwd();
    const platformRoot = turn.facts.resources.platformRoot;
    if (turn.facts.resources.resources.length > 0 && !turn.facts.resources.workspaceRoot) {
      throw new Error("coding-agent resource roots are incomplete");
    }
    if (
      turn.facts.resources.resources.some((entry) => entry.trustOrigin === "platform")
      && !platformRoot
    ) throw new Error("coding-agent platform resource root is incomplete");
    const journal = (entry: PlatformSessionJournalEntry): void => {
      void entry;
      this.journalEntryCount += 1;
      void this.store?.snapshot().catch(() => undefined);
    };
    this.store = await createPlatformSessionStore({
      cwd: root,
      sessionId: turn.sessionId,
      operationId: turn.operationId,
      onJournalEntry: journal,
      onSnapshotCandidate: (candidate) => {
        const activeTurn = this.turn ?? this.maintenanceTurn;
        if (activeTurn && candidate.session_id === activeTurn.sessionId) {
          this.emitSnapshot({ ...candidate, operation_id: activeTurn.operationId });
        }
      },
      onSessionState: (event: PlatformSessionStateEvent) => {
        const activeTurn = this.turn ?? this.maintenanceTurn;
        if (activeTurn && event.session_id === activeTurn.sessionId) this.emitSessionState(event);
      },
      resourceManifestDigest: turn.facts.resources.manifestDigest,
      model: { provider: turn.facts.model.provider, modelId: turn.facts.model.modelId },
      modelFact: turn.facts.model as unknown as JsonObject,
      thinkingLevel: restoreState?.thinking_level || null,
      tools: turn.tools,
      turnId: turn.turnId,
      workspaceId: turn.facts.workspace.workspaceId,
      approvalPolicyVersion: turn.facts.approval.policyVersion,
      ...(restoreState ? { restoreState } : {}),
    });
    for (const message of initialMessages) this.store.appendMessage(message as unknown as Message);
    if (restoreState) this.assertRestorableNativeToolContract();
    if (!this.nativeDefinitions) {
      this.nativeDefinitions = await createNativeToolDefinitions({
        dispatch: {
          invoke: (canonicalName, args, signal, options) => {
            const operations = this.toolOperations;
            if (!operations) return Promise.reject(new Error("coding-agent tool operation is unavailable"));
            return operations.invokeGatewayTool(canonicalName, args, signal, options);
          },
        },
        projectionTools: turn.tools.map((tool) => text(asRecord(tool)?.name, "tool name")),
      });
    }
    this.createTurnAdapters(turn);
    const resourceLoader = await createPlatformResourceLoader({
      workspaceRoot: root,
      platformRoot,
      manifest: {
        schemaVersion: turn.facts.resources.schemaVersion,
        resources: turn.facts.resources.resources,
        totalByteSize: turn.facts.resources.totalByteSize,
        manifestDigest: turn.facts.resources.manifestDigest,
      },
    });
    if (!this.sessionToolDefinitions || !this.modelRuntime || !this.model) throw new Error("coding-agent adapters are unavailable");
    const result = await sdk.createAgentSessionFromServices({
      services: {
        cwd: VIRTUAL_WORKSPACE_ROOT,
        agentDir: VIRTUAL_AGENT_ROOT,
        modelRuntime: this.modelRuntime,
        settingsManager: sdk.SettingsManager.inMemory({
          defaultThinkingLevel: (restoreState?.thinking_level || (turn.facts.model.reasoning ? "medium" : "off")) as ThinkingLevel,
          compaction: {
            enabled: true,
            reserveTokens: 512,
            keepRecentTokens: 2_048,
          },
          retry: {
            enabled: true,
            maxRetries: 2,
            baseDelayMs: 25,
          },
        }),
        resourceLoader,
        diagnostics: [],
      },
      sessionManager: this.store.sessionManager,
      model: this.model,
      thinkingLevel: (restoreState?.thinking_level || (turn.facts.model.reasoning ? "medium" : "off")) as ThinkingLevel,
        noTools: "all",
      tools: this.modelFacingToolNames(turn),
      customTools: [...this.sessionToolDefinitions],
    });
    this.session = result.session;
    // AgentSession.prompt() restores the SDK-native default prompt and the
    // manifest ResourceLoader contributions before each turn.  No mutable
    // internal systemPrompt field is assigned here.
    const active = this.session.getActiveToolNames();
    const expectedNames = this.modelFacingToolNames(turn);
    if (active.length !== expectedNames.length || active.some((name, index) => name !== expectedNames[index])) {
      throw new Error("coding-agent tool activation failed closed");
    }
    this.activeToolNames = [...active];
    this.unsubscribe = this.session.subscribe((event) => this.handleNativeEvent(event));
  }

  private requireTurn(): TurnRecord {
    if (!this.turn) throw new Error("coding-agent turn is not initialized");
    return this.turn;
  }

  /** Model-facing activation names: native names for migrated families. */
  private modelFacingToolNames(turn: TurnRecord): string[] {
    return turn.tools.map((tool) => {
      const canonical = text(asRecord(tool)?.name, "tool name");
      return nativeModelFacingName(canonical) ?? canonical;
    });
  }

  /**
   * Fail closed on restoring a pre-native session whose persisted SDK
   * history references migrated legacy canonical tool names (D4 policy: no
   * silent upgrades — the user creates a new session instead).
   */
  private assertRestorableNativeToolContract(): void {
    const legacy = migratedLegacyToolNames();
    if (legacy.size === 0 || !this.store) return;
    const findLegacyName = (value: unknown): string | undefined => {
      const record = asRecord(value);
      if (!record) return undefined;
      if (typeof record.toolName === "string" && legacy.has(record.toolName)) return record.toolName;
      const content = Array.isArray(record.content) ? record.content : [];
      for (const block of content) {
        const blockRecord = asRecord(block);
        if (blockRecord?.type === "toolCall" && typeof blockRecord.name === "string" && legacy.has(blockRecord.name)) {
          return String(blockRecord.name);
        }
      }
      const message = asRecord(record.message);
      return message ? findLegacyName(message) : undefined;
    };
    for (const entry of [...this.store.getState().entries, ...this.store.getState().branch]) {
      const found = findLegacyName(entry);
      if (found) {
        throw new Error(`coding-agent restore rejected a legacy ${found} tool session; create a new session`);
      }
    }
  }

  private handleNativeEvent(event: AgentSessionEvent): void {
    if (this.disposed) return;
    if (event.type === "compaction_start") {
      this.memorySuppressedForCompaction = true;
      this.store?.notifyNativeState("before_compaction", "compaction_start");
      return;
    }
    if (event.type === "compaction_end") {
      this.memorySuppressedForCompaction = false;
      this.store?.notifyNativeState(event.aborted ? "compaction_aborted" : "compacted", "compaction_end");
      return;
    }
    if (event.type === "auto_retry_start") {
      this.store?.notifyNativeState("retrying", "auto_retry_start");
      return;
    }
    if (event.type === "auto_retry_end") {
      if (!event.success) this.modelBoundaryError ??= new Error("coding-agent retry attempts exhausted");
      this.store?.notifyNativeState(event.success ? "retry_succeeded" : "retry_exhausted", "auto_retry_end");
      return;
    }
    if (event.type === "message_start") {
      const role = messageRole(event.message);
      const messageId = this.messageId(event.message);
      if (role === "assistant") this.currentAssistantMessageId = messageId;
      this.emitLifecycle("message.started", { turn_id: this.requireTurn().turnId, message_id: messageId });
      if (role === "user") this.markConsumed(messageText(event.message));
      return;
    }
    if (event.type === "message_update" && event.assistantMessageEvent.type === "text_delta") {
      const delta = event.assistantMessageEvent.delta;
      if (!delta) return;
      const messageId = this.currentAssistantMessageId || this.messageId(event.message);
      const chunkIndex = this.assistantChunkCounts.get(messageId) || 0;
      this.assistantChunkCounts.set(messageId, chunkIndex + 1);
      this.lastAssistantMessageId = messageId;
      this.emitLifecycle("assistant.text.delta", {
        turn_id: this.requireTurn().turnId,
        message_id: messageId,
        chunk_index: chunkIndex,
        text: delta,
      });
      return;
    }
    if (event.type === "message_end") {
      const role = messageRole(event.message);
      const messageId = role === "assistant" && this.currentAssistantMessageId
        ? this.currentAssistantMessageId
        : this.messageId(event.message);
      this.emitLifecycle("message.completed", {
        turn_id: this.requireTurn().turnId,
        message_id: messageId,
        detail: safeMessageDetail(event.message),
      });
      if (role === "assistant") {
        this.lastAssistantMessageId = messageId;
        this.emitLifecycle("assistant.message.completed", {
          turn_id: this.requireTurn().turnId,
          message_id: messageId,
          chunk_count: this.assistantChunkCounts.get(messageId) || 0,
        });
        this.currentAssistantMessageId = null;
      }
      return;
    }
    if (event.type === "tool_execution_start") {
      this.emitLifecycle("tool.started", {
        turn_id: this.requireTurn().turnId,
        tool_call_id: text(event.toolCallId, "tool_call_id"),
        detail: "tool execution started",
      });
      return;
    }
    if (event.type === "tool_execution_end") {
      this.emitLifecycle("tool.completed", {
        turn_id: this.requireTurn().turnId,
        tool_call_id: text(event.toolCallId, "tool_call_id"),
        detail: event.isError ? "tool execution failed" : "tool execution completed",
      });
    }
  }

  private messageId(message: AgentMessage): string {
    const object = message as unknown as object;
    const existing = this.messageIds.get(object);
    if (existing) return existing;
    const created = id("pi-message", ++this.messageSequence);
    this.messageIds.set(object, created);
    return created;
  }

  private markConsumed(message: string): void {
    if (!message) return;
    const intervention = [...this.pendingInterventions.values()].find((item) => !item.consumed && item.text === message);
    if (!intervention) return;
    this.emitConsumed(intervention);
  }

  private emitConsumed(intervention: QueuedIntervention): void {
    if (intervention.consumed) return;
    if (!intervention.accepted) {
      intervention.consumptionPending = true;
      return;
    }
    intervention.consumed = true;
    this.emitLifecycle("queue.consumed", {
      turn_id: this.requireTurn().turnId,
      queue_entry_id: intervention.queueEntryId,
      command_id: intervention.commandId,
      idempotency_key: intervention.idempotencyKey,
      kind: intervention.kind,
      state: "consumed",
    }, intervention.queueEntryId, intervention.operationId);
  }

  private handleApprovalResolution(frame: RuntimeFrame): boolean {
    const pending = this.pendingRestore;
    const payload = asRecord(frame.payload);
    const resolution = asRecord(payload?.resolution);
    if (!pending || !resolution) return false;
    if (
      frame.type !== "runtime.resolve_approval"
      || frame.session_id !== pending.sessionId
      || frame.correlation_id !== pending.invocationId
      || resolution.invocation_id !== pending.invocationId
      || resolution.tool_call_id !== pending.toolCallId
      || resolution.operation_id !== frame.operation_id
      || resolution.session_id !== pending.sessionId
      || resolution.decision !== "approve" && resolution.decision !== "reject"
    ) return false;
    const approvalId = text(resolution.approval_id, "approval_id");
    if (this.approvalId !== null && this.approvalId !== approvalId) return false;
    this.approvalId = approvalId;
    return true;
  }

  private async resumeExactToolResult(frame: RuntimeFrame): Promise<void> {
    const pending = this.pendingRestore;
    const session = this.session;
    const store = this.store;
    const turn = this.turn;
    if (!pending || !session || !store || !turn || this.restoreRun) return;
    const payload = asRecord(frame.payload);
    const raw = asRecord(payload?.result);
    if (!raw || raw.invocation_id !== pending.invocationId || raw.tool_call_id !== pending.toolCallId || raw.operation_id !== pending.operationId || raw.session_id !== pending.sessionId) return;
    this.pendingRestore = null;
    this.restoreRun = (async () => {
      this.emitLifecycle("turn.started", { turn_id: turn.turnId });
      const toolResult = exactToolResultMessage(raw, pending);
      // AgentSession persists this exact message through the real
      // SessionManager/PlatformSessionStore before continuing; the explicit
      // state append lets the SDK consume the same object without regenerating
      // the tool call.
      store.appendMessage(toolResult as unknown as Message);
      session.agent.state.messages = [...session.agent.state.messages, toolResult];
      await session.agent.continue();
      await session.waitForIdle();
      if (this.modelBoundaryError) throw this.modelBoundaryError;
      await this.flushOutbound();
      if (this.cancelled) this.emitTerminal("cancelled");
      else this.emitTerminal(toolResult.isError ? "tool_result_error" : "completed", true);
      await this.flushOutbound();
      await this.settleTurn();
      this.finishTurnOnce();
    })().catch(async () => {
      this.emitFailure(this.cancelled ? "cancelled" : "restore_failed");
      try { await this.flushOutbound(); } catch (_transportError) { /* preserve the original restore failure */ }
      await this.settleTurn();
      this.finishTurnOnce();
    });
    await this.restoreRun;
  }

  private normalizeResultRef(frame: RuntimeFrame): RuntimeFrame {
    if (frame.type !== "tool.result" && frame.type !== "tool.error") return frame;
    const payload = asRecord(frame.payload);
    const result = asRecord(payload?.result);
    if (!result || result.result_ref === undefined || result.result_ref === null || result.output !== undefined && result.output !== null) return frame;
    return encodeForTransport({
      ...frame,
      payload: { result: { ...result, output: { result_ref: result.result_ref as JsonObject } } as unknown as JsonObject },
    });
  }

  private emitSnapshot(candidate: { readonly snapshot_id: string; readonly operation_id: string; readonly session_id: string; readonly sequence: number; readonly state_digest: string; readonly created_at: string }): void {
    this.observeFrame({
      schema_version: "agent.pi.runtime.v1",
      frame_id: id("pi-snapshot", candidate.sequence),
      correlation_id: candidate.snapshot_id,
      session_id: candidate.session_id,
      operation_id: candidate.operation_id,
      sequence: candidate.sequence,
      type: "runtime.snapshot_candidate",
      sent_at: now(),
      payload: {
        snapshot: {
          contract_kind: "request",
          snapshot_id: candidate.snapshot_id,
          operation_id: candidate.operation_id,
          session_id: candidate.session_id,
          sequence: candidate.sequence,
          state_digest: candidate.state_digest,
          result_ref: null,
          created_at: candidate.created_at,
        },
      },
    });
  }

  private emitSessionState(event: PlatformSessionStateEvent): void {
    this.observeFrame({
      schema_version: "agent.pi.runtime.v1",
      frame_id: id("pi-session-state", ++this.sequence),
      correlation_id: event.state.turn_id || event.session_id,
      session_id: event.session_id,
      operation_id: event.operation_id,
      sequence: this.sequence,
      type: "runtime.session_state",
      sent_at: now(),
      payload: { session_state: event as unknown as JsonObject },
    });
  }

  private emitLifecycle(
    type: "turn.started" | "turn.completed" | "turn.failed" | "message.started" | "message.completed" | "assistant.text.delta" | "assistant.message.completed" | "tool.started" | "tool.completed" | "queue.accepted" | "queue.consumed",
    payload: Record<string, unknown>,
    correlationId?: string,
    operationId?: string,
  ): void {
    const turn = this.requireTurn();
    this.observeFrame({
      schema_version: "agent.pi.runtime.v1",
      frame_id: id("pi-lifecycle", ++this.sequence),
      correlation_id: correlationId || turn.turnId,
      session_id: turn.sessionId,
      operation_id: operationId || turn.operationId,
      sequence: this.sequence,
      type,
      sent_at: now(),
      payload: payload as unknown as JsonObject,
    });
  }

  private emitFrame(frame: RuntimeFrame): Promise<void> {
    if (this.disposed) return Promise.resolve();
    const safe = encodeForTransport(frame);
    const task = this.outbound.then(() => this.sendFrame(safe));
    this.outbound = task.catch((error) => this.recordOutboundError(error));
    return task;
  }

  private observeFrame(frame: RuntimeFrame): void {
    void this.emitFrame(frame).catch((error) => this.recordOutboundError(error));
  }

  private recordOutboundError(error: unknown): void {
    this.outboundError ??= error;
  }

  private async flushOutbound(): Promise<void> {
    await this.outbound;
    if (this.outboundError !== null) throw new Error("coding-agent transport failed");
  }

  private emitTerminal(detail: string, completed = false): void {
    if (this.terminal) return;
    this.terminal = completed ? "completed" : "failed";
    this.emitLifecycle(completed ? "turn.completed" : "turn.failed", {
      turn_id: this.requireTurn().turnId,
      detail,
      ...(completed && this.lastAssistantMessageId ? { final_message_id: this.lastAssistantMessageId } : {}),
    });
  }

  private emitFailure(detail: string): void {
    if (this.terminal === "completed" && this.outboundError !== null) this.terminal = null;
    this.emitTerminal(detail);
  }

  private finishTurnOnce(): void {
    if (this.finished) return;
    this.finished = true;
    this.pendingRestore = null;
    this.pendingInterventions.clear();
    this.toolOperations = null;
    // Retain the stable adapter identity for maintenance, not raw memory.
    // A later restore receives the admitted image again from Python.
    this.settledTurn = this.turn
      ? { ...this.turn, facts: { ...this.turn.facts, memory: undefined } }
      : null;
    this.turn = null;
    this.onFinished();
  }
}

export const createCodingAgentHost = (sendFrame: SendFrame, onFinished: Finished): CodingAgentHost =>
  new CodingAgentHost(sendFrame, onFinished);
