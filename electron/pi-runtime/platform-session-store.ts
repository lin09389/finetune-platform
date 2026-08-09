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

export const PLATFORM_SESSION_JOURNAL_SCHEMA_VERSION = "platform.session-journal.v1" as const;
export const PLATFORM_SESSION_STATE_SCHEMA_VERSION = "platform.session-state.v1" as const;

const STORE_KEYS = new Set([
  "sessionManager",
  "sessionId",
  "operationId",
  "onJournalEntry",
  "onSnapshotCandidate",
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

export interface PlatformSessionStoreOptions {
  readonly sessionManager: SessionManager;
  readonly sessionId: string;
  readonly operationId: string;
  readonly onJournalEntry: (entry: PlatformSessionJournalEntry) => void;
  readonly onSnapshotCandidate: (candidate: PlatformSnapshotCandidate) => void | Promise<void>;
}

export interface CreatePlatformSessionStoreOptions {
  readonly cwd: string;
  readonly sessionId: string;
  readonly operationId: string;
  readonly onJournalEntry: (entry: PlatformSessionJournalEntry) => void;
  readonly onSnapshotCandidate: (candidate: PlatformSnapshotCandidate) => void | Promise<void>;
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

function safeText(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) throw new Error(`platform session ${field} is invalid`);
  return value;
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
      return { ...base, message: sanitizeValue(entry.message) };
    case "compaction":
      return {
        ...base,
        summary: entry.summary,
        firstKeptEntryId: entry.firstKeptEntryId,
        tokensBefore: entry.tokensBefore,
      };
    case "branch_summary":
      return { ...base, fromId: entry.fromId, summary: entry.summary };
    case "model_change":
      return { ...base, provider: entry.provider, modelId: entry.modelId };
    case "thinking_level_change":
      return { ...base, level: entry.thinkingLevel };
    case "custom":
      return { ...base, customType: entry.customType, data: sanitizeValue(entry.data) };
    case "custom_message":
      return { ...base, customType: entry.customType, content: sanitizeValue(entry.content), display: entry.display };
    case "label":
      return { ...base, targetId: entry.targetId, label: entry.label };
    case "session_info":
      return { ...base, name: entry.name };
    default:
      return base;
  }
}

function normalizeTree(node: SessionTreeNode): { entry: JournalEntryBody; children: unknown[] } {
  return {
    entry: normalizeSessionEntry(node.entry),
    children: node.children.map((child) => normalizeTree(child)),
  };
}

function assertInMemory(manager: SessionManager): void {
  if (typeof manager.getSessionFile !== "function" || typeof manager.isPersisted !== "function") {
    throw new Error("platform session manager does not expose the required public API");
  }
  if (manager.getSessionFile() !== undefined || manager.isPersisted()) {
    throw new Error("platform session store requires an in-memory manager; persisted managers are forbidden");
  }
}

/** SessionManager wrapper that has no file writer and emits only normalized facts. */
export class PlatformSessionStore {
  public readonly sessionManager: SessionManager;
  public readonly sessionId: string;
  public readonly operationId: string;

  private readonly onJournalEntry: (entry: PlatformSessionJournalEntry) => void;
  private readonly onSnapshotCandidate: (candidate: PlatformSnapshotCandidate) => void | Promise<void>;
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
    this.onJournalEntry({
      schemaVersion: PLATFORM_SESSION_JOURNAL_SCHEMA_VERSION,
      sessionId: this.sessionId,
      operationId: this.operationId,
      ...normalized,
    });
    return entryId;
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
    const safeMessage = sanitizeValue(message);
    if (!safeMessage || typeof safeMessage !== "object") throw new Error("platform session message is invalid");
    return this.sessionManager.appendMessage(safeMessage as Message);
  }

  appendCompaction(summary: string, firstKeptEntryId: string, tokensBefore: number): string {
    if (!Number.isSafeInteger(tokensBefore) || tokensBefore < 0) throw new Error("platform session tokensBefore is invalid");
    return this.sessionManager.appendCompaction(
      safeText(summary, "summary"),
      safeText(firstKeptEntryId, "firstKeptEntryId"),
      tokensBefore,
    );
  }

  appendModelChange(provider: string, modelId: string): string {
    return this.sessionManager.appendModelChange(safeText(provider, "provider"), safeText(modelId, "modelId"));
  }

  appendThinkingLevelChange(level: string): string {
    return this.sessionManager.appendThinkingLevelChange(safeText(level, "level"));
  }

  appendCustomEntry(customType: string, data?: unknown): string {
    return this.sessionManager.appendCustomEntry(safeText(customType, "customType"), sanitizeValue(data));
  }

  appendSessionInfo(name: string): string {
    return this.sessionManager.appendSessionInfo(safeText(name, "name"));
  }

  appendCustomMessageEntry(customType: string, content: string | unknown[], display: boolean, details?: unknown): string {
    if (typeof display !== "boolean") throw new Error("platform session display is invalid");
    const safeContent = sanitizeValue(content);
    if (typeof safeContent !== "string" && !Array.isArray(safeContent)) {
      throw new Error("platform session custom message content is invalid");
    }
    return this.sessionManager.appendCustomMessageEntry(
      safeText(customType, "customType"),
      safeContent as Parameters<SessionManager["appendCustomMessageEntry"]>[1],
      display,
      sanitizeValue(details),
    );
  }

  appendLabelChange(targetId: string, label: string | undefined): string {
    return this.sessionManager.appendLabelChange(safeText(targetId, "targetId"), label);
  }

  branchWithSummary(branchFromId: string | null, summary: string, details?: unknown): string {
    if (branchFromId !== null) safeText(branchFromId, "branchFromId");
    return this.sessionManager.branchWithSummary(branchFromId, safeText(summary, "summary"), sanitizeValue(details));
  }

  getEntries(): JournalEntryBody[] {
    return this.sessionManager.getEntries().map((entry) => normalizeSessionEntry(entry));
  }

  getBranch(): JournalEntryBody[] {
    return this.sessionManager.getBranch().map((entry) => normalizeSessionEntry(entry));
  }

  getTree(): Array<{ entry: JournalEntryBody; children: unknown[] }> {
    return this.sessionManager.getTree().map((node) => normalizeTree(node));
  }

  async snapshot(): Promise<PlatformSnapshotCandidate> {
    const state = {
      schemaVersion: PLATFORM_SESSION_STATE_SCHEMA_VERSION,
      sessionId: this.sessionId,
      operationId: this.operationId,
      leafId: this.sessionManager.getLeafId(),
      entries: this.getEntries(),
      branch: this.getBranch(),
      tree: this.getTree(),
    };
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
  assertExactKeys(record, new Set(["cwd", "sessionId", "operationId", "onJournalEntry", "onSnapshotCandidate"]), "platform session store creation");
  const cwd = safeText(record.cwd, "cwd");
  const sessionId = safeText(record.sessionId, "sessionId");
  const sdk = await loadPiCodingAgent();
  const sessionManager = sdk.SessionManager.inMemory(cwd, { id: sessionId });
  return new PlatformSessionStore({
    sessionManager,
    sessionId,
    operationId: safeText(record.operationId, "operationId"),
    onJournalEntry: record.onJournalEntry as (entry: PlatformSessionJournalEntry) => void,
    onSnapshotCandidate: record.onSnapshotCandidate as (candidate: PlatformSnapshotCandidate) => void | Promise<void>,
  });
}
