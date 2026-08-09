/**
 * Task 9 Platform Session adapter.
 *
 * Pi's SessionManager is used only in memory. The adapter emits normalized,
 * reasoning-free journal facts and snapshot candidates to the Python owner;
 * it never opens or writes a Pi JSONL session file.
 */

import { createHash } from "node:crypto";
import type {
  SessionEntry,
  SessionManager,
  SessionTreeNode,
} from "@earendil-works/pi-coding-agent";
import type { Message } from "@earendil-works/pi-ai";
import {
  JsonObject,
  MAX_INLINE_TEXT_BYTES,
} from "./protocol";
import { computePlatformManifestDigest } from "./platform-resource-loader";

export const PLATFORM_SESSION_JOURNAL_SCHEMA_VERSION = "platform.session-journal.v1" as const;
export const PLATFORM_SESSION_STATE_SCHEMA_VERSION = "platform.session-state.v1" as const;
const EMPTY_RESOURCE_MANIFEST_DIGEST = computePlatformManifestDigest({
  schemaVersion: "platform.resource-manifest.v1",
  resources: [],
  totalByteSize: 0,
});

const STORE_KEYS = new Set([
  "sessionManager",
  "sessionId",
  "operationId",
  "onJournalEntry",
  "onSnapshotCandidate",
  "onSessionState",
  "resourceManifestDigest",
  "model",
  "modelFact",
  "thinkingLevel",
  "tools",
  "turnId",
  "workspaceId",
  "approvalPolicyVersion",
  "restoreState",
]);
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

const OBSERVED_APPEND_METHODS = [
  "appendMessage",
  "appendThinkingLevelChange",
  "appendModelChange",
  "appendCompaction",
  "appendCustomEntry",
  "appendSessionInfo",
  "appendCustomMessageEntry",
  "appendLabelChange",
  "branchWithSummary",
] as const;

type ObservedAppendMethod = (typeof OBSERVED_APPEND_METHODS)[number];
type PublicSessionMethod = (...args: unknown[]) => unknown;

// A SessionManager is an in-memory authority for one PlatformSessionStore.
// Rejecting a second observation prevents two stores from projecting the same
// native append twice while keeping all state outside Pi's private fields.
const ACTIVE_OBSERVATIONS = new WeakSet<object>();

const PRIVATE_PATH_PATTERN = /(?:[A-Za-z]:[\\/][^\s"'<>]+|\\\\[^\s"'<>]+|\/(?:Users|home|var|tmp|etc|private|opt|mnt)(?:[\\/][^\s"'<>]*)?)/gi;
const AUTH_VALUE_PATTERN = /(?:Bearer\s+|sk-)[^\s,]+/gi;
const PI_SESSION_STATE_NATIVE_EVENTS = new Set([
  "entry_appended",
  "compaction_start",
  "compaction_end",
  "auto_retry_start",
  "auto_retry_end",
  "branch",
  "restore",
]);

export type PlatformSessionStatePhase =
  | "journal"
  | "before_compaction"
  | "compacted"
  | "compaction_aborted"
  | "retrying"
  | "retry_succeeded"
  | "retry_exhausted"
  | "tree_changed"
  | "restored";

type JournalEntryBody = {
  readonly id: string;
  readonly parentId: string | null;
  readonly type: string;
  readonly timestamp: string;
  readonly [key: string]: unknown;
};

export interface PlatformSessionJournalEntry extends JournalEntryBody {
  readonly schemaVersion: typeof PLATFORM_SESSION_JOURNAL_SCHEMA_VERSION;
  readonly sessionId: string;
  readonly operationId: string;
}

export interface PlatformSnapshotCandidate {
  readonly contract_kind: "request";
  readonly snapshot_id: string;
  readonly operation_id: string;
  readonly session_id: string;
  readonly sequence: number;
  readonly state_digest: string;
  readonly created_at: string;
}

export interface PlatformSessionState {
  readonly contract_kind: "event";
  readonly schema_version: typeof PLATFORM_SESSION_STATE_SCHEMA_VERSION;
  readonly session_id: string;
  readonly operation_id: string;
  readonly turn_id: string | null;
  readonly leaf_id: string | null;
  readonly entries: readonly JsonObject[];
  readonly branch: readonly JsonObject[];
  readonly tree: readonly JsonObject[];
  readonly model: JsonObject | null;
  readonly thinking_level: string | null;
  readonly resource_manifest_digest: string;
  readonly tools: readonly JsonObject[];
  readonly workspace_id?: string | null;
  readonly approval_policy_version?: string | null;
}

export interface PlatformSessionStateEvent {
  readonly contract_kind: "event";
  readonly session_id: string;
  readonly operation_id: string;
  readonly phase: PlatformSessionStatePhase;
  readonly native_event: string;
  readonly state_digest: string;
  readonly state: PlatformSessionState;
}

export interface PlatformSessionStoreOptions {
  readonly sessionManager: SessionManager;
  readonly sessionId: string;
  readonly operationId: string;
  readonly onJournalEntry: (entry: PlatformSessionJournalEntry) => void;
  readonly onSnapshotCandidate: (candidate: PlatformSnapshotCandidate) => void | Promise<void>;
  readonly onSessionState?: (event: PlatformSessionStateEvent) => void | Promise<void>;
  readonly resourceManifestDigest?: string;
  readonly model?: { readonly provider: string; readonly modelId: string } | null;
  readonly modelFact?: JsonObject | null;
  readonly thinkingLevel?: string | null;
  readonly tools?: readonly JsonObject[];
  readonly turnId?: string | null;
  readonly workspaceId?: string | null;
  readonly approvalPolicyVersion?: string | null;
  readonly restoreState?: PlatformSessionState;
}

export interface CreatePlatformSessionStoreOptions {
  readonly cwd: string;
  readonly sessionId: string;
  readonly operationId: string;
  readonly onJournalEntry: (entry: PlatformSessionJournalEntry) => void;
  readonly onSnapshotCandidate: (candidate: PlatformSnapshotCandidate) => void | Promise<void>;
  readonly onSessionState?: (event: PlatformSessionStateEvent) => void | Promise<void>;
  readonly resourceManifestDigest?: string;
  readonly model?: { readonly provider: string; readonly modelId: string } | null;
  readonly modelFact?: JsonObject | null;
  readonly thinkingLevel?: string | null;
  readonly tools?: readonly JsonObject[];
  readonly turnId?: string | null;
  readonly workspaceId?: string | null;
  readonly approvalPolicyVersion?: string | null;
  readonly restoreState?: PlatformSessionState;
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

function normalizedKey(key: string): string {
  return key.toLowerCase().replace(/-/g, "_");
}

function isHiddenReasoningKey(key: string): boolean {
  const normalized = normalizedKey(key);
  return normalized === "thinking"
    || normalized === "reasoning"
    || normalized.startsWith("thinking_")
    || normalized.startsWith("reasoning_")
    || normalized.startsWith("thought_")
    || normalized === "redacted";
}

function sanitizeValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value
      .map((item) => sanitizeValue(item))
      .filter((item) => item !== undefined);
  }
  const record = asRecord(value);
  if (!record) return value;
  if (record.type === "thinking" || record.type === "reasoning") return undefined;
  const result: Record<string, unknown> = {};
  for (const [key, nested] of Object.entries(record)) {
    const normalized = normalizedKey(key);
    if (SECRET_FIELD_NAMES.has(normalized) || isHiddenReasoningKey(key)) continue;
    const safe = sanitizeValue(nested);
    if (safe !== undefined) result[key] = safe;
  }
  return result;
}

function persistedValue(value: unknown, key?: string): unknown {
  if (typeof value === "string") {
    const redacted = value
      .replace(AUTH_VALUE_PATTERN, "[REDACTED]")
      .replace(PRIVATE_PATH_PATTERN, "[REDACTED_PATH]");
    if (Buffer.byteLength(redacted, "utf8") > MAX_INLINE_TEXT_BYTES) {
      throw new Error("platform session state contains oversized text; ResultRef backing store is unavailable");
    }
    return redacted;
  }
  if (Array.isArray(value)) {
    return value
      .map((item) => persistedValue(item, key))
      .filter((item) => item !== undefined);
  }
  const record = asRecord(value);
  if (!record) return value;
  if (record.type === "thinking" || record.type === "reasoning") return undefined;
  const result: Record<string, unknown> = {};
  for (const [rawKey, nested] of Object.entries(record)) {
    const normalized = normalizedKey(rawKey);
    if (SECRET_FIELD_NAMES.has(normalized)) continue;
    if (isHiddenReasoningKey(rawKey) && !(normalized === "reasoning" && typeof nested === "boolean")) continue;
    const safe = persistedValue(nested, normalized);
    if (safe !== undefined) result[rawKey] = safe;
  }
  return result;
}

function safeText(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) throw new Error(`platform session ${field} is invalid`);
  return value;
}

function safeDigest(value: unknown, field: string): string {
  const digest = safeText(value, field);
  if (!/^[0-9a-f]{64}$/.test(digest)) throw new Error(`platform session ${field} is invalid`);
  return digest;
}

function assertExactKeys(record: Record<string, unknown>, allowed: ReadonlySet<string>, label: string): void {
  for (const key of Object.keys(record)) {
    if (!allowed.has(key)) throw new Error(`${label} has unknown field ${key}`);
  }
}

function stableValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map((item) => stableValue(item));
  const record = asRecord(value);
  if (!record) return value;
  return Object.fromEntries(
    Object.keys(record).sort().map((key) => [key, stableValue(record[key])]),
  );
}

function stateDigest(value: unknown): string {
  return createHash("sha256")
    .update(JSON.stringify(stableValue(value)), "utf8")
    .digest("hex");
}

export function platformSessionStateDigest(value: PlatformSessionState): string {
  return stateDigest(value);
}

function canonicalValue(value: unknown): string {
  return JSON.stringify(stableValue(value));
}

function baseEntry(entry: SessionEntry): JournalEntryBody {
  return {
    id: String(entry.id),
    parentId: entry.parentId === null ? null : String(entry.parentId),
    type: String(entry.type),
    timestamp: String(entry.timestamp),
  };
}

/** Normalize a public Pi session entry without preserving hidden reasoning or credentials. */
export function normalizeSessionEntry(entry: SessionEntry): JournalEntryBody {
  const base = baseEntry(entry);
  switch (entry.type) {
    case "message":
      return { ...base, message: persistedValue(entry.message) };
    case "compaction":
      return {
        ...base,
        summary: persistedValue(entry.summary),
        firstKeptEntryId: entry.firstKeptEntryId,
        tokensBefore: entry.tokensBefore,
        ...(entry.details === undefined ? {} : { details: persistedValue(entry.details) }),
        ...(entry.usage === undefined ? {} : { usage: persistedValue(entry.usage) }),
        ...(entry.fromHook === undefined ? {} : { fromHook: entry.fromHook }),
      };
    case "branch_summary":
      return {
        ...base,
        fromId: entry.fromId,
        summary: persistedValue(entry.summary),
        ...(entry.details === undefined ? {} : { details: persistedValue(entry.details) }),
        ...(entry.usage === undefined ? {} : { usage: persistedValue(entry.usage) }),
        ...(entry.fromHook === undefined ? {} : { fromHook: entry.fromHook }),
      };
    case "model_change":
      return { ...base, provider: entry.provider, modelId: entry.modelId };
    case "thinking_level_change":
      return { ...base, level: entry.thinkingLevel };
    case "custom":
      return { ...base, customType: entry.customType, data: persistedValue(entry.data) };
    case "custom_message":
      return { ...base, customType: entry.customType, content: persistedValue(entry.content), display: entry.display };
    case "label":
      return { ...base, targetId: entry.targetId, label: persistedValue(entry.label) };
    case "session_info":
      return { ...base, name: persistedValue(entry.name) };
    default:
      return base;
  }
}

function normalizeTree(node: SessionTreeNode): JsonObject {
  // The complete normalized entries are already present in `entries`.
  // Keeping only identity and type here preserves exact branch topology
  // without duplicating large message bodies in every nested tree node.
  return {
    entry: {
      id: String(node.entry.id),
      parentId: node.entry.parentId === null ? null : String(node.entry.parentId),
      type: String(node.entry.type),
    },
    children: node.children.map((child) => normalizeTree(child)),
  } as unknown as JsonObject;
}

function assertInMemory(manager: SessionManager): void {
  if (typeof manager.getSessionFile !== "function" || typeof manager.isPersisted !== "function") {
    throw new Error("platform session manager does not expose the required public API");
  }
  if (manager.getSessionFile() !== undefined || manager.isPersisted()) {
    throw new Error("platform session store requires an in-memory manager; persisted managers are forbidden");
  }
}

function hasResultRef(value: unknown): boolean {
  if (Array.isArray(value)) return value.some((item) => hasResultRef(item));
  const record = asRecord(value);
  if (!record) return false;
  if (record.result_ref !== undefined) return true;
  return Object.values(record).some((item) => hasResultRef(item));
}

function restoreString(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) throw new Error(`platform restore ${field} is invalid`);
  return value;
}

function restoreStateShape(value: unknown): PlatformSessionState {
  const record = asRecord(value);
  if (!record || record.contract_kind !== "event" || record.schema_version !== PLATFORM_SESSION_STATE_SCHEMA_VERSION) {
    throw new Error("platform restore session-state schema is unsupported");
  }
  const arrays = ["entries", "branch", "tree", "tools"] as const;
  for (const key of arrays) {
    if (!Array.isArray(record[key]) || (record[key] as unknown[]).some((item) => !asRecord(item))) {
      throw new Error(`platform restore ${key} is invalid`);
    }
  }
  const digest = safeDigest(record.resource_manifest_digest, "resource_manifest_digest");
  return {
    contract_kind: "event",
    schema_version: PLATFORM_SESSION_STATE_SCHEMA_VERSION,
    session_id: restoreString(record.session_id, "session_id"),
    operation_id: restoreString(record.operation_id, "operation_id"),
    turn_id: record.turn_id === null || record.turn_id === undefined ? null : restoreString(record.turn_id, "turn_id"),
    leaf_id: record.leaf_id === null || record.leaf_id === undefined ? null : restoreString(record.leaf_id, "leaf_id"),
    entries: record.entries as JsonObject[],
    branch: record.branch as JsonObject[],
    tree: record.tree as JsonObject[],
    model: record.model === null || record.model === undefined ? null : record.model as JsonObject,
    thinking_level: record.thinking_level === null || record.thinking_level === undefined
      ? null
      : restoreString(record.thinking_level, "thinking_level"),
    resource_manifest_digest: digest,
    tools: record.tools as JsonObject[],
    workspace_id: record.workspace_id === null || record.workspace_id === undefined
      ? null
      : restoreString(record.workspace_id, "workspace_id"),
    approval_policy_version: record.approval_policy_version === null || record.approval_policy_version === undefined
      ? null
      : restoreString(record.approval_policy_version, "approval_policy_version"),
  };
}

function withoutIdentity(value: Record<string, unknown>): Record<string, unknown> {
  const copy = { ...value };
  delete copy.id;
  delete copy.parentId;
  delete copy.timestamp;
  return copy;
}

function mapIdentityToOld(value: Record<string, unknown>, reverse: ReadonlyMap<string, string>): Record<string, unknown> {
  const copy = withoutIdentity(value);
  if (typeof value.id === "string") copy.id = reverse.get(value.id) || value.id;
  if (value.parentId === null) copy.parentId = null;
  else if (typeof value.parentId === "string") copy.parentId = reverse.get(value.parentId) || value.parentId;
  for (const key of ["fromId", "targetId"] as const) {
    if (typeof value[key] === "string") copy[key] = reverse.get(value[key]) || value[key];
  }
  return copy;
}

function mapTreeEntryToOld(value: Record<string, unknown>, reverse: ReadonlyMap<string, string>): Record<string, unknown> {
  const copy = { ...value };
  if (typeof value.id === "string") copy.id = reverse.get(value.id) || value.id;
  if (value.parentId === null) copy.parentId = null;
  else if (typeof value.parentId === "string") copy.parentId = reverse.get(value.parentId) || value.parentId;
  for (const key of ["fromId", "targetId"] as const) {
    if (typeof value[key] === "string") copy[key] = reverse.get(value[key]) || value[key];
  }
  return copy;
}

function mapTreeToOld(value: JsonObject, reverse: ReadonlyMap<string, string>): JsonObject {
  const record = value as unknown as Record<string, unknown>;
  const entry = asRecord(record.entry);
  const children = Array.isArray(record.children)
    ? record.children.map((child) => mapTreeToOld(child as JsonObject, reverse))
    : [];
  return {
    entry: entry ? mapTreeEntryToOld(entry, reverse) as unknown as JsonObject : {},
    children,
  } as unknown as JsonObject;
}

function withoutTreeTimestamps(value: unknown): unknown {
  if (Array.isArray(value)) return value.map((item) => withoutTreeTimestamps(item));
  const record = asRecord(value);
  if (!record) return value;
  const copy: Record<string, unknown> = { ...record };
  if (copy.entry && asRecord(copy.entry)) {
    const entry = { ...(copy.entry as Record<string, unknown>) };
    delete entry.timestamp;
    copy.entry = entry;
  }
  if (copy.children !== undefined) copy.children = withoutTreeTimestamps(copy.children);
  return copy;
}

function restoreEntry(
  manager: SessionManager,
  entry: Record<string, unknown>,
  idMap: ReadonlyMap<string, string>,
): string {
  const type = restoreString(entry.type, "entry.type");
  const parentId = entry.parentId === null ? null : restoreString(entry.parentId, "entry.parentId");
  if (parentId === null) manager.resetLeaf();
  else {
    const mapped = idMap.get(parentId);
    if (!mapped) throw new Error("platform restore entry parent is missing");
    manager.branch(mapped);
  }
  if (type === "message") {
    if (hasResultRef(entry.message)) throw new Error("platform restore message ResultRef is unresolved");
    return manager.appendMessage(entry.message as Message);
  }
  if (type === "compaction") {
    if (hasResultRef(entry.summary)) throw new Error("platform restore compaction ResultRef is unresolved");
    const firstKept = restoreString(entry.firstKeptEntryId, "entry.firstKeptEntryId");
    const mappedFirstKept = idMap.get(firstKept);
    if (!mappedFirstKept) throw new Error("platform restore compaction entry is missing first kept entry");
    return manager.appendCompaction(
      restoreString(entry.summary, "entry.summary"),
      mappedFirstKept,
      typeof entry.tokensBefore === "number" ? entry.tokensBefore : (() => { throw new Error("platform restore tokensBefore is invalid"); })(),
      entry.details,
      entry.fromHook === true,
      entry.usage as never,
    );
  }
  if (type === "branch_summary") {
    if (hasResultRef(entry.summary)) throw new Error("platform restore branch summary ResultRef is unresolved");
    const fromId = restoreString(entry.fromId, "entry.fromId");
    const mappedFrom = idMap.get(fromId);
    if (!mappedFrom) throw new Error("platform restore branch summary parent is missing");
    return manager.branchWithSummary(mappedFrom, restoreString(entry.summary, "entry.summary"), entry.details, entry.fromHook === true, entry.usage as never);
  }
  if (type === "model_change") return manager.appendModelChange(restoreString(entry.provider, "entry.provider"), restoreString(entry.modelId, "entry.modelId"));
  if (type === "thinking_level_change") return manager.appendThinkingLevelChange(restoreString(entry.level, "entry.level"));
  if (type === "custom") return manager.appendCustomEntry(restoreString(entry.customType, "entry.customType"), entry.data);
  if (type === "custom_message") {
    if (hasResultRef(entry.content)) throw new Error("platform restore custom message ResultRef is unresolved");
    return manager.appendCustomMessageEntry(restoreString(entry.customType, "entry.customType"), entry.content as never, entry.display === true, entry.details);
  }
  if (type === "label") {
    const targetId = restoreString(entry.targetId, "entry.targetId");
    const mappedTarget = idMap.get(targetId);
    if (!mappedTarget) throw new Error("platform restore label target is missing");
    return manager.appendLabelChange(mappedTarget, typeof entry.label === "string" ? entry.label : undefined);
  }
  if (type === "session_info") return manager.appendSessionInfo(typeof entry.name === "string" ? entry.name : "");
  throw new Error("platform restore entry type is unknown");
}

function restoreSessionManager(cwd: string, state: PlatformSessionState, sdk: PiCodingAgentModule): SessionManager {
  const manager = sdk.SessionManager.inMemory(cwd, { id: state.session_id });
  const idMap = new Map<string, string>();
  for (const raw of state.entries) {
    const entry = raw as unknown as Record<string, unknown>;
    const oldId = restoreString(entry.id, "entry.id");
    if (idMap.has(oldId)) throw new Error("platform restore entry id is duplicated");
    const newId = restoreEntry(manager, entry, idMap);
    const actual = manager.getEntry(newId);
    if (!actual) throw new Error("platform restore entry could not be read");
    idMap.set(oldId, newId);
    const reverse = new Map<string, string>([...idMap].map(([old, current]) => [current, old]));
    const actualNormalized = mapIdentityToOld(normalizeSessionEntry(actual), reverse);
    if (actualNormalized.id !== oldId || actualNormalized.parentId !== entry.parentId
      || canonicalValue(withoutIdentity(actualNormalized)) !== canonicalValue(withoutIdentity(entry))) {
      throw new Error("platform restore entry semantic mismatch");
    }
  }
  if (state.leaf_id === null) manager.resetLeaf();
  else {
    const mappedLeaf = idMap.get(state.leaf_id);
    if (!mappedLeaf) throw new Error("platform restore leaf is missing");
    manager.branch(mappedLeaf);
  }
  const reverse = new Map<string, string>([...idMap].map(([old, current]) => [current, old]));
  const actualBranch = manager.getBranch().map((entry) => mapIdentityToOld(normalizeSessionEntry(entry), reverse));
  if (canonicalValue(actualBranch.map((entry) => withoutIdentity(entry as unknown as Record<string, unknown>)))
    !== canonicalValue(state.branch.map((entry) => withoutIdentity(entry as unknown as Record<string, unknown>)))) {
    throw new Error("platform restore active branch mismatch");
  }
  const actualTree = manager.getTree().map((node) => mapTreeToOld(normalizeTree(node), reverse));
  if (canonicalValue(withoutTreeTimestamps(actualTree)) !== canonicalValue(withoutTreeTimestamps(state.tree))) {
    throw new Error("platform restore session tree mismatch");
  }
  return manager;
}

/** SessionManager wrapper that has no file writer and emits only normalized facts. */
export class PlatformSessionStore {
  public readonly sessionManager: SessionManager;
  public readonly sessionId: string;
  public readonly operationId: string;

  private readonly onJournalEntry: (entry: PlatformSessionJournalEntry) => void;
  private readonly onSnapshotCandidate: (candidate: PlatformSnapshotCandidate) => void | Promise<void>;
  private readonly onSessionState: (event: PlatformSessionStateEvent) => void | Promise<void>;
  private readonly resourceManifestDigest: string;
  private readonly tools: readonly JsonObject[];
  private currentModel: JsonObject | null;
  private currentThinkingLevel: string | null;
  private currentTurnId: string | null;
  private readonly workspaceId: string | null;
  private readonly approvalPolicyVersion: string | null;
  private restoreObservation: (() => void) | undefined;
  private snapshotSequence = 0;

  constructor(options: PlatformSessionStoreOptions) {
    const record = asRecord(options);
    if (!record) throw new Error("platform session store configuration is incomplete");
    assertExactKeys(record, STORE_KEYS, "platform session store");
    if (typeof record.onJournalEntry !== "function" || typeof record.onSnapshotCandidate !== "function") {
      throw new Error("platform session store callbacks are required");
    }
    this.sessionManager = options.sessionManager;
    this.sessionId = safeText(options.sessionId, "sessionId");
    this.operationId = safeText(options.operationId, "operationId");
    this.onJournalEntry = options.onJournalEntry;
    this.onSnapshotCandidate = options.onSnapshotCandidate;
    this.onSessionState = typeof record.onSessionState === "function" ? options.onSessionState! : () => {};
    this.resourceManifestDigest = options.resourceManifestDigest === undefined
      ? EMPTY_RESOURCE_MANIFEST_DIGEST
      : safeDigest(options.resourceManifestDigest, "resourceManifestDigest");
    const model = options.modelFact || options.model;
    this.currentModel = model ? persistedValue(model) as JsonObject : null;
    if (this.currentModel) {
      const modelRecord = asRecord(this.currentModel);
      if (!modelRecord || typeof modelRecord.provider !== "string" || typeof modelRecord.modelId !== "string") {
        throw new Error("platform session model fact is invalid");
      }
      safeText(modelRecord.provider, "model.provider");
      safeText(modelRecord.modelId, "model.modelId");
    }
    this.currentThinkingLevel = options.thinkingLevel === null || options.thinkingLevel === undefined
      ? null
      : safeText(options.thinkingLevel, "thinkingLevel");
    this.currentTurnId = options.turnId === null || options.turnId === undefined
      ? null
      : safeText(options.turnId, "turnId");
    this.workspaceId = options.workspaceId === null || options.workspaceId === undefined
      ? null
      : safeText(options.workspaceId, "workspaceId");
    this.approvalPolicyVersion = options.approvalPolicyVersion === null || options.approvalPolicyVersion === undefined
      ? null
      : safeText(options.approvalPolicyVersion, "approvalPolicyVersion");
    this.tools = (options.tools || []).map((tool) => {
      const safe = persistedValue(tool);
      if (!safe || typeof safe !== "object" || Array.isArray(safe)) throw new Error("platform session tool is invalid");
      return safe as JsonObject;
    });
    assertInMemory(this.sessionManager);
    this.installAppendObservation();
  }

  isInMemory(): boolean {
    return this.sessionManager.getSessionFile() === undefined && !this.sessionManager.isPersisted();
  }

  private emitEntry(entryId: string): string {
    const entry = this.sessionManager.getEntry(entryId);
    if (!entry) throw new Error("platform session entry could not be read");
    const normalized = normalizeSessionEntry(entry);
    if (entry.type === "model_change") {
      this.currentModel = {
        ...(this.currentModel || {}),
        provider: entry.provider,
        modelId: entry.modelId,
      } as JsonObject;
    } else if (entry.type === "thinking_level_change") {
      this.currentThinkingLevel = entry.thinkingLevel;
    }
    this.onJournalEntry({
      schemaVersion: PLATFORM_SESSION_JOURNAL_SCHEMA_VERSION,
      sessionId: this.sessionId,
      operationId: this.operationId,
      ...normalized,
    });
    this.emitSessionState("journal", "entry_appended");
    return entryId;
  }

  private emitSessionState(phase: PlatformSessionStatePhase, nativeEvent: string): void {
    if (!PI_SESSION_STATE_NATIVE_EVENTS.has(nativeEvent)) throw new Error("platform session native event is unsupported");
    const state = this.getState();
    this.onSessionState({
      contract_kind: "event",
      session_id: this.sessionId,
      operation_id: this.operationId,
      phase,
      native_event: nativeEvent,
      state_digest: stateDigest(state),
      state,
    });
  }

  private installAppendObservation(): void {
    const manager = this.sessionManager as unknown as Record<string, unknown>;
    if (ACTIVE_OBSERVATIONS.has(manager)) {
      throw new Error("platform session manager already has an append observer");
    }
    const originals = new Map<ObservedAppendMethod, PublicSessionMethod>();
    try {
      for (const methodName of OBSERVED_APPEND_METHODS) {
        const original = manager[methodName];
        if (typeof original !== "function") {
          throw new Error(`platform session manager public method ${methodName} is unavailable`);
        }
        const originalMethod = original as PublicSessionMethod;
        originals.set(methodName, originalMethod);
        manager[methodName] = (...args: unknown[]): unknown => {
          const entryId = originalMethod.apply(manager, args);
          if (typeof entryId !== "string" || entryId.length === 0) {
            throw new Error(`platform session manager method ${methodName} returned an invalid entry id`);
          }
          this.emitEntry(entryId);
          return entryId;
        };
      }
    } catch (error) {
      for (const [methodName, original] of originals) manager[methodName] = original;
      throw error;
    }
    ACTIVE_OBSERVATIONS.add(manager);
    this.restoreObservation = () => {
      if (!ACTIVE_OBSERVATIONS.has(manager)) return;
      for (const [methodName, original] of originals) manager[methodName] = original;
      ACTIVE_OBSERVATIONS.delete(manager);
      this.restoreObservation = undefined;
    };
  }

  /** Restore the public method wrappers when the owning AgentSession is closed. */
  dispose(): void {
    this.restoreObservation?.();
  }

  appendMessage(message: Message): string {
    const safeMessage = persistedValue(sanitizeValue(message));
    if (!safeMessage || typeof safeMessage !== "object") throw new Error("platform session message is invalid");
    return this.sessionManager.appendMessage(safeMessage as Message);
  }

  appendCompaction(summary: string, firstKeptEntryId: string, tokensBefore: number): string {
    if (!Number.isSafeInteger(tokensBefore) || tokensBefore < 0) throw new Error("platform session tokensBefore is invalid");
    const safeSummary = persistedValue(safeText(summary, "summary"));
    if (typeof safeSummary !== "string") throw new Error("platform session summary is invalid");
    return this.sessionManager.appendCompaction(
      safeSummary,
      safeText(firstKeptEntryId, "firstKeptEntryId"),
      tokensBefore,
    );
  }

  appendModelChange(provider: string, modelId: string): string {
    const safeProvider = persistedValue(safeText(provider, "provider"));
    const safeModelId = persistedValue(safeText(modelId, "modelId"));
    if (typeof safeProvider !== "string" || typeof safeModelId !== "string") {
      throw new Error("platform session model is invalid");
    }
    const entryId = this.sessionManager.appendModelChange(safeProvider, safeModelId);
    this.currentModel = {
      ...(this.currentModel || {}),
      provider: safeProvider,
      modelId: safeModelId,
    } as JsonObject;
    return entryId;
  }

  appendThinkingLevelChange(level: string): string {
    const safeLevel = persistedValue(safeText(level, "level"));
    if (typeof safeLevel !== "string") throw new Error("platform session thinking level is invalid");
    const entryId = this.sessionManager.appendThinkingLevelChange(safeLevel);
    this.currentThinkingLevel = safeLevel;
    return entryId;
  }

  appendCustomEntry(customType: string, data?: unknown): string {
    const safeType = persistedValue(safeText(customType, "customType"));
    if (typeof safeType !== "string") throw new Error("platform session customType is invalid");
    return this.sessionManager.appendCustomEntry(safeType, persistedValue(sanitizeValue(data)));
  }

  appendSessionInfo(name: string): string {
    const safeName = persistedValue(safeText(name, "name"));
    if (typeof safeName !== "string") throw new Error("platform session name is invalid");
    return this.sessionManager.appendSessionInfo(safeName);
  }

  appendCustomMessageEntry(customType: string, content: string | unknown[], display: boolean, details?: unknown): string {
    if (typeof display !== "boolean") throw new Error("platform session display is invalid");
    const safeContent = persistedValue(sanitizeValue(content));
    if (typeof safeContent !== "string" && !Array.isArray(safeContent)) {
      throw new Error("platform session custom message content is invalid");
    }
    return this.sessionManager.appendCustomMessageEntry(
      (() => {
        const safeType = persistedValue(safeText(customType, "customType"));
        if (typeof safeType !== "string") throw new Error("platform session customType is invalid");
        return safeType;
      })(),
      safeContent as Parameters<SessionManager["appendCustomMessageEntry"]>[1],
      display,
      persistedValue(sanitizeValue(details)),
    );
  }

  appendLabelChange(targetId: string, label: string | undefined): string {
    const safeLabel = label === undefined ? undefined : persistedValue(safeText(label, "label"));
    if (safeLabel !== undefined && typeof safeLabel !== "string") throw new Error("platform session label is invalid");
    return this.sessionManager.appendLabelChange(safeText(targetId, "targetId"), safeLabel);
  }

  branchWithSummary(branchFromId: string | null, summary: string, details?: unknown): string {
    if (branchFromId !== null) safeText(branchFromId, "branchFromId");
    const safeSummary = persistedValue(safeText(summary, "summary"));
    if (typeof safeSummary !== "string") throw new Error("platform session summary is invalid");
    return this.sessionManager.branchWithSummary(branchFromId, safeSummary, persistedValue(sanitizeValue(details)));
  }

  branch(branchFromId: string): void {
    this.sessionManager.branch(safeText(branchFromId, "branchFromId"));
    this.emitSessionState("tree_changed", "branch");
  }

  resetLeaf(): void {
    this.sessionManager.resetLeaf();
    this.emitSessionState("tree_changed", "branch");
  }

  setTurnId(turnId: string | null): void {
    this.currentTurnId = turnId === null ? null : safeText(turnId, "turnId");
  }

  notifyNativeState(phase: PlatformSessionStatePhase, nativeEvent: string): void {
    this.emitSessionState(phase, nativeEvent);
  }

  getEntries(): JournalEntryBody[] {
    return this.sessionManager.getEntries().map((entry) => normalizeSessionEntry(entry));
  }

  getBranch(): JournalEntryBody[] {
    return this.sessionManager.getBranch().map((entry) => normalizeSessionEntry(entry));
  }

  getTree(): JsonObject[] {
    return this.sessionManager.getTree().map((node) => normalizeTree(node));
  }

  getState(): PlatformSessionState {
    return {
      contract_kind: "event",
      schema_version: PLATFORM_SESSION_STATE_SCHEMA_VERSION,
      session_id: this.sessionId,
      operation_id: this.operationId,
      turn_id: this.currentTurnId,
      leaf_id: this.sessionManager.getLeafId(),
      entries: this.getEntries() as JsonObject[],
      branch: this.getBranch() as JsonObject[],
      tree: this.getTree(),
      model: this.currentModel ? { ...this.currentModel } as JsonObject : null,
      thinking_level: this.currentThinkingLevel,
      resource_manifest_digest: this.resourceManifestDigest,
      tools: [...this.tools],
      workspace_id: this.workspaceId,
      approval_policy_version: this.approvalPolicyVersion,
    };
  }

  createStateEvent(phase: PlatformSessionStatePhase, nativeEvent: string): PlatformSessionStateEvent {
    const state = this.getState();
    return {
      contract_kind: "event",
      session_id: this.sessionId,
      operation_id: this.operationId,
      phase,
      native_event: nativeEvent,
      state_digest: stateDigest(state),
      state,
    };
  }

  async snapshot(): Promise<PlatformSnapshotCandidate> {
    const state = this.getState();
    const candidate: PlatformSnapshotCandidate = {
      contract_kind: "request",
      snapshot_id: `snapshot-${(++this.snapshotSequence).toString(36)}`,
      operation_id: this.operationId,
      session_id: this.sessionId,
      sequence: this.snapshotSequence,
      state_digest: stateDigest(state),
      created_at: new Date().toISOString(),
    };
    await this.onSnapshotCandidate(candidate);
    return candidate;
  }
}

export async function createPlatformSessionStore(options: CreatePlatformSessionStoreOptions): Promise<PlatformSessionStore> {
  const record = asRecord(options);
  if (!record) throw new Error("platform session store creation configuration is incomplete");
  assertExactKeys(record, new Set([
    "cwd",
    "sessionId",
    "operationId",
    "onJournalEntry",
    "onSnapshotCandidate",
    "onSessionState",
    "resourceManifestDigest",
    "model",
    "modelFact",
    "thinkingLevel",
    "tools",
    "turnId",
    "workspaceId",
    "approvalPolicyVersion",
    "restoreState",
  ]), "platform session store creation");
  const cwd = safeText(record.cwd, "cwd");
  const sessionId = safeText(record.sessionId, "sessionId");
  const sdk = await loadPiCodingAgent();
  const restoreState = record.restoreState === undefined || record.restoreState === null
    ? undefined
    : restoreStateShape(record.restoreState);
  if (restoreState && restoreState.session_id !== sessionId) throw new Error("platform restore session correlation conflict");
  const sessionManager = restoreState
    ? restoreSessionManager(cwd, restoreState, sdk)
    : sdk.SessionManager.inMemory(cwd, { id: sessionId });
  return new PlatformSessionStore({
    sessionManager,
    sessionId,
    operationId: safeText(record.operationId, "operationId"),
    onJournalEntry: record.onJournalEntry as (entry: PlatformSessionJournalEntry) => void,
    onSnapshotCandidate: record.onSnapshotCandidate as (candidate: PlatformSnapshotCandidate) => void | Promise<void>,
    onSessionState: record.onSessionState as (event: PlatformSessionStateEvent) => void | Promise<void>,
    resourceManifestDigest: record.resourceManifestDigest as string,
    model: record.model as { provider: string; modelId: string } | null,
    modelFact: record.modelFact as JsonObject | null,
    thinkingLevel: record.thinkingLevel as string | null,
    tools: record.tools as JsonObject[],
    turnId: record.turnId as string | null,
    workspaceId: record.workspaceId as string | null,
    approvalPolicyVersion: record.approvalPolicyVersion as string | null,
    ...(restoreState ? { restoreState } : {}),
  });
}
