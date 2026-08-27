/**
 * Task 11 trusted Pi prompt/context/template/Skills adapter.
 *
 * Python compiles the persisted declarations and sends a private local
 * binding.  This module validates the redacted manifest again immediately
 * before calling the published Pi resource APIs.  It deliberately does not
 * use Pi's broad discovery paths, extensions, packages, provider registry, or
 * executable resources.
 */

import { createHash } from "node:crypto";
import { open, realpath } from "node:fs/promises";
import { isAbsolute, relative, resolve } from "node:path";
import type {
  LoadExtensionsResult,
  PromptTemplate,
  ResourceDiagnostic,
  ResourceLoader,
  Skill,
} from "@earendil-works/pi-coding-agent";

export const PLATFORM_RESOURCE_SCHEMA_VERSION = "platform.resource-manifest.v1" as const;

type ResourceKind = "context" | "append_prompt" | "template" | "skill";
type ResourceTrustOrigin = "workspace" | "platform";

export interface PlatformResourceManifestEntry {
  readonly kind: ResourceKind;
  readonly canonicalReference: string;
  readonly digest: string;
  readonly byteSize: number;
  readonly precedence: number;
  readonly trustOrigin: ResourceTrustOrigin;
}

export interface PlatformResourceManifest {
  readonly schemaVersion: typeof PLATFORM_RESOURCE_SCHEMA_VERSION;
  readonly resources: readonly PlatformResourceManifestEntry[];
  readonly totalByteSize: number;
  readonly manifestDigest: string;
}

export interface PlatformResourceLoaderOptions {
  readonly workspaceRoot: string;
  readonly platformRoot?: string;
  readonly manifest?: PlatformResourceManifest;
  readonly resources?: readonly [];
}

export interface PlatformResourceProvenance {
  readonly kind: ResourceKind;
  readonly canonicalReference: string;
  readonly digest: string;
  readonly byteSize: number;
  readonly precedence: number;
  readonly trustOrigin: ResourceTrustOrigin;
}

export interface PlatformResourceSummary {
  readonly resourceCount: number;
  readonly totalByteSize: number;
  readonly manifestDigest: string;
  readonly kindCounts: Readonly<Record<ResourceKind, number>>;
}

type PiCodingAgentModule = typeof import("@earendil-works/pi-coding-agent");

const MANIFEST_KEYS = new Set(["schemaVersion", "resources", "totalByteSize", "manifestDigest"]);
const MANIFEST_ENTRY_KEYS = new Set([
  "kind",
  "canonicalReference",
  "digest",
  "byteSize",
  "precedence",
  "trustOrigin",
]);
const OPTIONS_KEYS = new Set(["workspaceRoot", "platformRoot", "manifest", "resources"]);
const RESOURCE_KINDS = new Set<ResourceKind>(["context", "append_prompt", "template", "skill"]);
const TRUST_ORIGINS = new Set<ResourceTrustOrigin>(["workspace", "platform"]);
const SECRET_FIELD_NAMES = new Set([
  "api_key",
  "apikey",
  "authorization",
  "bearer",
  "credential",
  "credentials",
  "password",
  "provider_secret",
  "runtime_token",
  "secret",
  "secrets",
  "token",
]);
const CREDENTIAL_BASENAMES = new Set([
  "auth.json",
  "credentials.json",
  "credentials.yaml",
  "credentials.yml",
  "id_rsa",
  "id_ed25519",
  "known_hosts",
  "secrets.json",
]);
const EXECUTABLE_SUFFIXES = new Set([
  ".bat",
  ".cmd",
  ".com",
  ".dll",
  ".dylib",
  ".exe",
  ".msi",
  ".node",
  ".ps1",
  ".py",
  ".pyc",
  ".pyd",
  ".sh",
  ".so",
]);
const CREDENTIAL_SUFFIXES = new Set([".key", ".p12", ".pem", ".pfx"]);
export const MAX_RESOURCE_ENTRIES = 128;
export const MAX_SINGLE_RESOURCE_BYTES = 8 * 1024;
export const MAX_TOTAL_RESOURCE_BYTES = 32 * 1024;
// Keep the product token budgets explicit.  Admission charges the exact
// UTF-8 byte count, a provider-independent upper bound that cannot be
// exceeded by a tokenizer which packs ASCII less efficiently than 4 bytes per
// token.
export const MAX_SINGLE_RESOURCE_TOKENS = 2_048;
export const MAX_TOTAL_RESOURCE_TOKENS = 8_192;
export const MAX_CANONICAL_REFERENCE_BYTES = 256;
const MAX_PRECEDENCE = 1_000_000;
const SAFE_ERROR = "platform resources could not be loaded safely";
const CREDENTIAL_CONTENT = /^\s*(?:api[_-]?key|authorization|bearer|password|provider[_-]?secret|runtime[_-]?token|secret|token)\s*[:=]/im;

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

function assertNoSecretFields(value: unknown): void {
  if (Array.isArray(value)) {
    for (const item of value) assertNoSecretFields(item);
    return;
  }
  const record = asRecord(value);
  if (!record) return;
  for (const [key, nested] of Object.entries(record)) {
    if (SECRET_FIELD_NAMES.has(normalizedKey(key))) throw new Error("platform resource manifest contains a forbidden credential field");
    assertNoSecretFields(nested);
  }
}

function assertExactKeys(
  record: Record<string, unknown>,
  allowed: ReadonlySet<string>,
  label: string,
  required: ReadonlySet<string> = allowed,
): void {
  for (const key of Object.keys(record)) {
    if (!allowed.has(key)) throw new Error(`${label} has unknown field`);
  }
  for (const key of required) {
    if (!Object.prototype.hasOwnProperty.call(record, key)) throw new Error(`${label} is missing a required field`);
  }
}

function requireText(value: unknown, _field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) throw new Error("platform resource manifest text is invalid");
  return value;
}

function requireNonNegativeInteger(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    throw new Error("platform resource manifest number is invalid");
  }
  return value;
}

export function estimatePlatformResourceTokens(byteSize: number): number {
  return byteSize;
}

function samePath(left: string, right: string): boolean {
  return process.platform === "win32" ? left.toLowerCase() === right.toLowerCase() : left === right;
}

function isWithin(candidate: string, root: string): boolean {
  const child = relative(root, candidate);
  return child === "" || (!child.startsWith("..") && !isAbsolute(child));
}

function stableJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map((item) => stableJson(item)).join(",")}]`;
  const record = asRecord(value);
  if (record) {
    return `{${Object.keys(record).map((key) => `${JSON.stringify(key)}:${stableJson(record[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function manifestPayload(value: {
  readonly schemaVersion: string;
  readonly resources: readonly PlatformResourceManifestEntry[];
  readonly totalByteSize: number;
}): Record<string, unknown> {
  return {
    schemaVersion: value.schemaVersion,
    resources: value.resources.map((entry) => ({
      kind: entry.kind,
      canonicalReference: entry.canonicalReference,
      digest: entry.digest,
      byteSize: entry.byteSize,
      precedence: entry.precedence,
      trustOrigin: entry.trustOrigin,
    })),
    totalByteSize: value.totalByteSize,
  };
}

export function computePlatformManifestDigest(value: {
  readonly schemaVersion: string;
  readonly resources: readonly PlatformResourceManifestEntry[];
  readonly totalByteSize: number;
}): string {
  return createHash("sha256").update(stableJson(manifestPayload(value)), "utf8").digest("hex");
}

function digestBytes(value: Buffer): string {
  return createHash("sha256").update(value).digest("hex");
}

function emptyExtensions(): LoadExtensionsResult {
  const unsupported = (operation: string): never => {
    throw new Error(`platform resources do not permit extension operation: ${operation}`);
  };
  const runtime = {
    flagValues: new Map<string, boolean | string>(),
    pendingProviderRegistrations: [],
    pendingNativeProviderRegistrations: [],
    assertActive: (): void => {},
    invalidate: (): void => {},
    registerProvider: (): never => unsupported("registerProvider"),
    registerNativeProvider: (): never => unsupported("registerNativeProvider"),
    unregisterProvider: (): never => unsupported("unregisterProvider"),
    sendMessage: (): never => unsupported("sendMessage"),
    sendUserMessage: (): never => unsupported("sendUserMessage"),
    appendEntry: (): never => unsupported("appendEntry"),
    setSessionName: (): never => unsupported("setSessionName"),
    getSessionName: (): never => unsupported("getSessionName"),
    setLabel: (): never => unsupported("setLabel"),
    getActiveTools: (): never => unsupported("getActiveTools"),
    getAllTools: (): never => unsupported("getAllTools"),
    setActiveTools: (): never => unsupported("setActiveTools"),
    refreshTools: (): never => unsupported("refreshTools"),
    getCommands: (): never => unsupported("getCommands"),
    setModel: (): never => unsupported("setModel"),
    getThinkingLevel: (): never => unsupported("getThinkingLevel"),
    setThinkingLevel: (): never => unsupported("setThinkingLevel"),
  };
  return { extensions: [], errors: [], runtime } as unknown as LoadExtensionsResult;
}

function validateReference(value: unknown): string {
  const reference = requireText(value, "canonicalReference");
  let utf8RoundTrip = false;
  try {
    const bytes = Buffer.from(reference, "utf8");
    utf8RoundTrip = new TextDecoder("utf-8", { fatal: true }).decode(bytes) === reference;
  } catch (_error) {
    utf8RoundTrip = false;
  }
  if (!utf8RoundTrip || Buffer.byteLength(reference, "utf8") > MAX_CANONICAL_REFERENCE_BYTES) {
    throw new Error("platform resource canonical reference is invalid");
  }
  if (
    reference.includes("\\")
    || reference.includes("\0")
    || reference.startsWith("/")
    || /^[A-Za-z]:/.test(reference)
    || reference.startsWith("//")
    || reference.includes(":")
  ) throw new Error("platform resource canonical reference is invalid");
  const segments = reference.split("/");
  if (segments.some((segment) => !segment || segment === "." || segment === "..")) {
    throw new Error("platform resource canonical reference is invalid");
  }
  return reference;
}

function compareUtf8(left: string, right: string): number {
  return Buffer.compare(Buffer.from(left, "utf8"), Buffer.from(right, "utf8"));
}

function compareResourceOrder(
  left: Pick<PlatformResourceManifestEntry, "precedence" | "trustOrigin" | "kind" | "canonicalReference">,
  right: Pick<PlatformResourceManifestEntry, "precedence" | "trustOrigin" | "kind" | "canonicalReference">,
): number {
  if (left.precedence !== right.precedence) return left.precedence - right.precedence;
  const trustOrder = compareUtf8(left.trustOrigin, right.trustOrigin);
  if (trustOrder !== 0) return trustOrder;
  const kindOrder = compareUtf8(left.kind, right.kind);
  if (kindOrder !== 0) return kindOrder;
  return compareUtf8(left.canonicalReference, right.canonicalReference);
}

function validateReferencePolicy(reference: string): void {
  for (const rawSegment of reference.split("/")) {
    const segment = rawSegment.toLowerCase();
    if (rawSegment.startsWith(".")) throw new Error("platform resource hidden files are not allowed");
    if (CREDENTIAL_BASENAMES.has(segment) || segment.startsWith(".env")) {
      throw new Error("platform resource credential files are not allowed");
    }
    if (segment.includes("api-key") || segment.includes("apikey") || segment.includes("secret") || segment.includes("credential") || segment.includes("password")) {
      throw new Error("platform resource credential files are not allowed");
    }
    const suffix = segment.slice(segment.lastIndexOf("."));
    if (EXECUTABLE_SUFFIXES.has(suffix) || CREDENTIAL_SUFFIXES.has(suffix)) {
      throw new Error("platform resource executable files are not allowed");
    }
  }
}

function validateManifest(input: unknown): PlatformResourceManifest {
  const record = asRecord(input);
  if (!record) throw new Error("platform resource manifest is invalid");
  assertNoSecretFields(record);
  assertExactKeys(record, MANIFEST_KEYS, "platform resource manifest");
  if (record.schemaVersion !== PLATFORM_RESOURCE_SCHEMA_VERSION) throw new Error("platform resource manifest schema version is unsupported");
  if (!Array.isArray(record.resources) || record.resources.length > MAX_RESOURCE_ENTRIES) {
    throw new Error("platform resource manifest entry count is invalid");
  }
  const totalByteSize = requireNonNegativeInteger(record.totalByteSize);
  if (totalByteSize > MAX_TOTAL_RESOURCE_BYTES) throw new Error("platform resource manifest is too large");
  const manifestDigest = requireText(record.manifestDigest, "manifestDigest");
  if (!/^[0-9a-f]{64}$/.test(manifestDigest)) throw new Error("platform resource manifest digest is invalid");
  const seen = new Set<string>();
  let total = 0;
  let totalTokens = 0;
  let previousOrder: Pick<PlatformResourceManifestEntry, "precedence" | "trustOrigin" | "kind" | "canonicalReference"> | undefined;
  const resources = record.resources.map((raw, index) => {
    const entry = asRecord(raw);
    if (!entry) throw new Error(`platform resource entry ${index} is invalid`);
    assertNoSecretFields(entry);
    assertExactKeys(entry, MANIFEST_ENTRY_KEYS, `platform resource entry ${index}`);
    const kind = requireText(entry.kind, "kind") as ResourceKind;
    const canonicalReference = validateReference(entry.canonicalReference);
    const digest = requireText(entry.digest, "digest");
    const byteSize = requireNonNegativeInteger(entry.byteSize);
    const precedence = requireNonNegativeInteger(entry.precedence);
    const trustOrigin = requireText(entry.trustOrigin, "trustOrigin") as ResourceTrustOrigin;
    if (!RESOURCE_KINDS.has(kind) || !TRUST_ORIGINS.has(trustOrigin) || !/^[0-9a-f]{64}$/.test(digest)) {
      throw new Error(`platform resource entry ${index} is invalid`);
    }
    if (byteSize > MAX_SINGLE_RESOURCE_BYTES) {
      throw new Error("platform resource entry is invalid");
    }
    if (estimatePlatformResourceTokens(byteSize) > MAX_SINGLE_RESOURCE_TOKENS) {
      throw new Error("platform resource entry token budget is too large");
    }
    if (
      precedence > MAX_PRECEDENCE
      || (kind === "skill" && !canonicalReference.endsWith("/SKILL.md") && canonicalReference !== "SKILL.md")
    ) {
      throw new Error("platform resource entry is invalid");
    }
    validateReferencePolicy(canonicalReference);
    const identity = `${trustOrigin}:${canonicalReference}`;
    if (seen.has(identity)) throw new Error("platform resource manifest contains a duplicate resource");
    seen.add(identity);
    const order = { precedence, trustOrigin, kind, canonicalReference };
    if (previousOrder !== undefined && compareResourceOrder(order, previousOrder) < 0) {
      throw new Error("platform resource manifest order is invalid");
    }
    previousOrder = order;
    total += byteSize;
    if (total > MAX_TOTAL_RESOURCE_BYTES) throw new Error("platform resource manifest is too large");
    totalTokens += estimatePlatformResourceTokens(byteSize);
    if (totalTokens > MAX_TOTAL_RESOURCE_TOKENS) throw new Error("platform resource manifest token budget is too large");
    return Object.freeze({ kind, canonicalReference, digest, byteSize, precedence, trustOrigin });
  });
  if (total !== totalByteSize) throw new Error("platform resource manifest total size is invalid");
  const normalized = Object.freeze({
    schemaVersion: PLATFORM_RESOURCE_SCHEMA_VERSION,
    resources: Object.freeze(resources),
    totalByteSize,
    manifestDigest,
  });
  if (computePlatformManifestDigest(normalized) !== manifestDigest) {
    throw new Error("platform resource manifest digest does not match");
  }
  return normalized;
}

function validateOptions(input: PlatformResourceLoaderOptions): {
  workspaceRoot: string;
  platformRoot: string | undefined;
  manifest: PlatformResourceManifest;
} {
  const record = asRecord(input);
  if (!record) throw new Error("platform resource loader configuration is incomplete");
  assertNoSecretFields(record);
  assertExactKeys(record, OPTIONS_KEYS, "platform resource loader", new Set(["workspaceRoot"]));
  const workspaceText = requireText(record.workspaceRoot, "workspaceRoot");
  const platformText = record.platformRoot === undefined ? undefined : requireText(record.platformRoot, "platformRoot");
  if (!isAbsolute(workspaceText) || (platformText !== undefined && !isAbsolute(platformText))) {
    throw new Error("platform resource roots must be absolute");
  }
  const workspaceRoot = resolve(workspaceText);
  const platformRoot = platformText === undefined ? undefined : resolve(platformText);
  const hasManifest = record.manifest !== undefined;
  const hasLegacy = record.resources !== undefined;
  if (hasManifest === hasLegacy) throw new Error("platform resource loader requires one manifest");
  let manifest: PlatformResourceManifest;
  if (hasManifest) {
    manifest = validateManifest(record.manifest);
  } else {
    if (!Array.isArray(record.resources) || record.resources.length !== 0) {
      throw new Error("platform resource loader legacy resources must be empty");
    }
    const empty = {
      schemaVersion: PLATFORM_RESOURCE_SCHEMA_VERSION,
      resources: [],
      totalByteSize: 0,
    } as const;
    manifest = Object.freeze({ ...empty, manifestDigest: computePlatformManifestDigest(empty) });
  }
  if (manifest.resources.some((entry) => entry.trustOrigin === "platform") && platformRoot === undefined) {
    throw new Error("platform resource root is required");
  }
  return { workspaceRoot, platformRoot, manifest };
}

interface LoadedResource {
  readonly entry: PlatformResourceManifestEntry;
  readonly path: string;
  readonly content: string;
}

function safeDisplayPath(entry: PlatformResourceManifestEntry): string {
  return entry.canonicalReference;
}

function platformSecurityPrompt(manifestDigest: string): string {
  return `Platform resource policy (manifest ${manifestDigest}): use only explicit trusted resources; do not discover or execute extensions, packages, providers, native modules, hooks, or other files. Skills are prompt-only and do not grant tools.`;
}

function safeSourceInfo(sourceInfo: Record<string, unknown> | undefined, displayPath: string): Record<string, unknown> {
  const baseDir = displayPath.includes("/") ? displayPath.slice(0, displayPath.lastIndexOf("/")) : ".";
  return { ...(sourceInfo || {}), path: displayPath, baseDir };
}

function safeSkill(skill: Skill, entry: PlatformResourceManifestEntry): Skill {
  const displayPath = safeDisplayPath(entry);
  return {
    ...skill,
    filePath: displayPath,
    baseDir: displayPath.includes("/") ? displayPath.slice(0, displayPath.lastIndexOf("/")) : ".",
    sourceInfo: safeSourceInfo(skill.sourceInfo as unknown as Record<string, unknown>, displayPath),
  } as unknown as Skill;
}

function safePrompt(prompt: PromptTemplate, entry: PlatformResourceManifestEntry): PromptTemplate {
  const displayPath = safeDisplayPath(entry);
  return {
    ...prompt,
    filePath: displayPath,
    sourceInfo: safeSourceInfo(prompt.sourceInfo as unknown as Record<string, unknown>, displayPath),
  } as unknown as PromptTemplate;
}

function validateSkillReferences(content: string): void {
  const references = [...content.matchAll(/(?:\]\(|(?:href|src)\s*=\s*["'])([^)"']+)/gi)].map((match) => match[1]);
  for (const reference of references) {
    if (
      reference.startsWith("/")
      || reference.startsWith("\\")
      || /^[A-Za-z]:/.test(reference)
      || /^[A-Za-z][A-Za-z0-9+.-]*:/.test(reference)
    ) throw new Error("platform skill reference is outside the approved root");
    const parts = reference.split(/[\\/]/g);
    if (parts.includes("..")) throw new Error("platform skill reference is outside the approved root");
  }
}

async function readChecked(
  candidate: string,
  root: string,
  entry: PlatformResourceManifestEntry,
): Promise<LoadedResource> {
  const canonicalRoot = await realpath(root);
  const initialPath = await realpath(candidate);
  if (!isWithin(initialPath, canonicalRoot)) throw new Error("platform resource path escaped its approved root");
  const handle = await open(initialPath, "r");
  try {
    const before = await handle.stat();
    if (!before.isFile() || before.size > MAX_SINGLE_RESOURCE_BYTES || before.size !== entry.byteSize) {
      throw new Error("platform resource size is invalid");
    }
    const bytes = await handle.readFile();
    if (bytes.byteLength !== entry.byteSize || bytes.byteLength > MAX_SINGLE_RESOURCE_BYTES) {
      throw new Error("platform resource size changed");
    }
    if (estimatePlatformResourceTokens(bytes.byteLength) > MAX_SINGLE_RESOURCE_TOKENS) {
      throw new Error("platform resource token budget is invalid");
    }
    const content = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    if (CREDENTIAL_CONTENT.test(content)) throw new Error("platform resource contains credential content");
    if (digestBytes(bytes) !== entry.digest) throw new Error("platform resource digest mismatch");
    const afterPath = await realpath(candidate);
    const handlePath = await realpath(initialPath);
    if (!samePath(initialPath, afterPath) || !samePath(initialPath, handlePath) || !isWithin(afterPath, canonicalRoot)) {
      throw new Error("platform resource path changed");
    }
    return { entry, path: initialPath, content };
  } finally {
    await handle.close();
  }
}

/**
 * A custom ResourceLoader implementation that never delegates to Pi's broad
 * DefaultResourceLoader discovery. Call reload() before supplying it to an
 * AgentSession.
 */
export class PlatformResourceLoader implements ResourceLoader {
  private readonly workspaceRoot: string;
  private readonly platformRoot: string | undefined;
  private readonly manifest: PlatformResourceManifest;
  private contextFiles: Array<{ path: string; content: string }> = [];
  private appendPrompts: string[] = [];
  private appendSources: Array<{ path: string }> = [];
  private prompts: PromptTemplate[] = [];
  private promptDiagnostics: ResourceDiagnostic[] = [];
  private skills: Skill[] = [];
  private skillDiagnostics: ResourceDiagnostic[] = [];
  private skillsPrompt = "";
  private provenance: PlatformResourceProvenance[] = [];

  constructor(options: PlatformResourceLoaderOptions) {
    const validated = validateOptions(options);
    this.workspaceRoot = validated.workspaceRoot;
    this.platformRoot = validated.platformRoot;
    this.manifest = validated.manifest;
  }

  getExtensions(): LoadExtensionsResult {
    return emptyExtensions();
  }

  getSkills(): { skills: Skill[]; diagnostics: ResourceDiagnostic[] } {
    return { skills: [...this.skills], diagnostics: [...this.skillDiagnostics] };
  }

  getPrompts(): { prompts: PromptTemplate[]; diagnostics: ResourceDiagnostic[] } {
    return { prompts: [...this.prompts], diagnostics: [...this.promptDiagnostics] };
  }

  getThemes(): { themes: never[]; diagnostics: never[] } {
    return { themes: [], diagnostics: [] };
  }

  getAgentsFiles(): { agentsFiles: Array<{ path: string; content: string }> } {
    return { agentsFiles: this.contextFiles.map((file) => ({ ...file })) };
  }

  getSystemPrompt(): undefined {
    return undefined;
  }

  getSystemPromptSource(): undefined {
    return undefined;
  }

  getAppendSystemPrompt(): string[] {
    return [...this.appendPrompts];
  }

  getAppendSystemPromptSources(): Array<{ path: string }> {
    return this.appendSources.map((source) => ({ ...source }));
  }

  getProvenance(): readonly PlatformResourceProvenance[] {
    return this.provenance.map((entry) => ({ ...entry }));
  }

  getSummary(): PlatformResourceSummary {
    const kindCounts: Record<ResourceKind, number> = {
      context: 0,
      append_prompt: 0,
      template: 0,
      skill: 0,
    };
    for (const entry of this.manifest.resources) kindCounts[entry.kind] += 1;
    return {
      resourceCount: this.manifest.resources.length,
      totalByteSize: this.manifest.totalByteSize,
      manifestDigest: this.manifest.manifestDigest,
      kindCounts: Object.freeze(kindCounts),
    };
  }

  /** Retained as an adapter diagnostic; AgentSession uses getSkills(). */
  getSkillsPrompt(): string {
    return this.skillsPrompt;
  }

  extendResources(_paths: unknown): never {
    throw new Error("platform resource extension is not permitted");
  }

  async reload(_options?: unknown): Promise<void> {
    try {
      const sdk = await loadPiCodingAgent();
      const loaded: LoadedResource[] = [];
      const rootFor = (entry: PlatformResourceManifestEntry): string => {
        if (entry.trustOrigin === "workspace") return this.workspaceRoot;
        if (this.platformRoot === undefined) throw new Error("platform resource root is required");
        return this.platformRoot;
      };
      for (const entry of this.manifest.resources) {
        validateReferencePolicy(entry.canonicalReference);
        const root = await realpath(rootFor(entry));
        const candidate = resolve(root, ...entry.canonicalReference.split("/"));
        if (!isWithin(candidate, root)) throw new Error("platform resource path is outside the approved root");
        const resource = await readChecked(candidate, root, entry);
        if (entry.kind === "skill") validateSkillReferences(resource.content);
        loaded.push(resource);
      }

      const total = loaded.reduce((sum, item) => sum + item.entry.byteSize, 0);
      if (total !== this.manifest.totalByteSize) throw new Error("platform resource total size changed");
      const contextFiles = loaded
        .filter((item) => item.entry.kind === "context")
        .map((item) => ({ path: safeDisplayPath(item.entry), content: item.content }));
      const appendPrompts = loaded
        .filter((item) => item.entry.kind === "append_prompt")
        .map((item) => item.content);
      const appendSources = loaded
        .filter((item) => item.entry.kind === "append_prompt")
        .map((item) => ({ path: safeDisplayPath(item.entry) }));
      const promptEntries = loaded.filter((item) => item.entry.kind === "template");
      const skillEntries = loaded.filter((item) => item.entry.kind === "skill");
      const promptPaths = promptEntries.map((item) => item.path);
      const skillPaths = skillEntries.map((item) => item.path);

      const skillResult = sdk.loadSkills({
        cwd: this.workspaceRoot,
        agentDir: this.platformRoot ?? "/agent",
        skillPaths,
        includeDefaults: false,
      });
      if (skillResult.diagnostics.length > 0 || skillResult.skills.length !== skillEntries.length) {
        throw new Error("platform skill loading failed");
      }
      const skills = skillResult.skills.map((skill) => {
        const pathMatch = skillEntries.find((item) => samePath(item.path, skill.filePath));
        if (!pathMatch) throw new Error("platform skill loading escaped the manifest");
        return safeSkill(skill, pathMatch.entry);
      });
      if (skills.some((skill) => !skillEntries.some((item) => skill.filePath === safeDisplayPath(item.entry)))) {
        throw new Error("platform skill projection is invalid");
      }
      // Invoke the published formatter on the projected skills, preserving
      // model-visible skill behavior without exposing host absolute paths.
      const skillsPrompt = sdk.formatSkillsForPrompt(skills);

      const promptLoader = new sdk.DefaultResourceLoader({
        cwd: this.workspaceRoot,
        agentDir: this.platformRoot ?? "/agent",
        additionalPromptTemplatePaths: promptPaths,
        noExtensions: true,
        noSkills: true,
        noPromptTemplates: true,
        noThemes: true,
        noContextFiles: true,
        extensionsOverride: () => emptyExtensions(),
        agentsFilesOverride: () => ({ agentsFiles: contextFiles }),
      });
      await promptLoader.reload();
      const promptResult = promptLoader.getPrompts();
      if (promptResult.diagnostics.length > 0 || promptResult.prompts.length !== promptEntries.length) {
        throw new Error("platform prompt template loading failed");
      }
      const prompts = promptResult.prompts.map((prompt) => {
        const pathMatch = promptEntries.find((item) => samePath(item.path, prompt.filePath));
        if (!pathMatch) throw new Error("platform prompt loading escaped the manifest");
        return safePrompt(prompt, pathMatch.entry);
      });

      // Pi's native prompt builder intentionally shows skills only when the
      // literal built-in `read` tool is selected.  This host has no local
      // built-ins (Gateway-only custom tools), so keep the native builder and
      // append the public formatter output as a prompt-only contribution.
      const promptAppend = [
        ...appendPrompts,
        ...(this.manifest.resources.length > 0
          ? [platformSecurityPrompt(this.manifest.manifestDigest)]
          : []),
        ...(skillsPrompt ? [skillsPrompt] : []),
      ];

      // The SDK parsers read explicit files themselves.  Re-read the same
      // descriptors after each parser so a replacement between validation and
      // parser consumption cannot silently change the session resources.
      for (const item of loaded) await readChecked(resolve(rootFor(item.entry), ...item.entry.canonicalReference.split("/")), rootFor(item.entry), item.entry);
      this.contextFiles = contextFiles;
      this.appendPrompts = promptAppend;
      this.appendSources = [
        ...appendSources,
        ...(this.manifest.resources.length > 0 ? [{ path: "<manifest:policy>" }] : []),
        ...(skillsPrompt ? [{ path: "<manifest:skills>" }] : []),
      ];
      this.prompts = prompts;
      this.promptDiagnostics = [];
      this.skills = skills;
      this.skillDiagnostics = [];
      this.skillsPrompt = skillsPrompt;
      this.provenance = loaded.map((item) => ({
        kind: item.entry.kind,
        canonicalReference: item.entry.canonicalReference,
        digest: item.entry.digest,
        byteSize: item.entry.byteSize,
        precedence: item.entry.precedence,
        trustOrigin: item.entry.trustOrigin,
      }));
    } catch (_error) {
      this.contextFiles = [];
      this.appendPrompts = [];
      this.appendSources = [];
      this.prompts = [];
      this.promptDiagnostics = [];
      this.skills = [];
      this.skillDiagnostics = [];
      this.skillsPrompt = "";
      this.provenance = [];
      throw new Error(SAFE_ERROR);
    }
  }
}

export async function createPlatformResourceLoader(options: PlatformResourceLoaderOptions): Promise<PlatformResourceLoader> {
  const loader = new PlatformResourceLoader(options);
  await loader.reload();
  return loader;
}
