/**
 * Task 9 Platform Resource adapter.
 *
 * Resource discovery is manifest-driven and bounded. The adapter invokes only
 * the published Pi skill/template parsers for explicitly listed paths; it does
 * not discover extensions, packages, provider registrations, home-directory
 * resources, or executable files.
 */

import { createHash } from "node:crypto";
import { readFile, realpath } from "node:fs/promises";
import { isAbsolute, join, relative, resolve } from "node:path";
import type {
  LoadExtensionsResult,
  PromptTemplate,
  ResourceDiagnostic,
  ResourceLoader,
  Skill,
} from "@earendil-works/pi-coding-agent";

export const PLATFORM_RESOURCE_SCHEMA_VERSION = "platform.resource-manifest.v1" as const;

type ResourceKind = "context" | "append_prompt" | "template" | "skill";
type ResourceProvenance = "workspace" | "platform";

export interface PlatformResourceManifestEntry {
  readonly kind: ResourceKind;
  readonly canonicalPath: string;
  readonly digest: string;
  readonly provenance: ResourceProvenance;
}

export interface PlatformResourceLoaderOptions {
  readonly workspaceRoot: string;
  readonly platformRoot: string;
  readonly resources: readonly PlatformResourceManifestEntry[];
}

export interface PlatformResourceProvenance {
  readonly kind: ResourceKind;
  readonly canonicalPath: string;
  readonly digest: string;
  readonly provenance: ResourceProvenance;
}

type PiCodingAgentModule = typeof import("@earendil-works/pi-coding-agent");

const MANIFEST_KEYS = new Set(["kind", "canonicalPath", "digest", "provenance"]);
const OPTIONS_KEYS = new Set(["workspaceRoot", "platformRoot", "resources"]);
const RESOURCE_KINDS = new Set<ResourceKind>(["context", "append_prompt", "template", "skill"]);
const PROVENANCES = new Set<ResourceProvenance>(["workspace", "platform"]);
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

function assertExactKeys(record: Record<string, unknown>, allowed: ReadonlySet<string>, label: string): void {
  for (const key of Object.keys(record)) {
    if (!allowed.has(key)) throw new Error(`${label} has unknown field ${key}`);
  }
}

function requireText(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) throw new Error(`platform resource ${field} is invalid`);
  return value;
}

function isWithin(candidate: string, root: string): boolean {
  const child = relative(root, candidate);
  return child === "" || (!child.startsWith("..") && !isAbsolute(child));
}

function digestText(value: string): string {
  return createHash("sha256").update(value, "utf8").digest("hex");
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

function validateOptions(input: PlatformResourceLoaderOptions): {
  workspaceRoot: string;
  platformRoot: string;
  resources: PlatformResourceManifestEntry[];
} {
  const record = asRecord(input);
  if (!record) throw new Error("platform resource loader configuration is incomplete");
  assertNoSecretFields(record);
  assertExactKeys(record, OPTIONS_KEYS, "platform resource loader");
  const workspaceRoot = resolve(requireText(record.workspaceRoot, "workspaceRoot"));
  const platformRoot = resolve(requireText(record.platformRoot, "platformRoot"));
  if (!isAbsolute(workspaceRoot) || !isAbsolute(platformRoot)) throw new Error("platform resource roots must be absolute");
  if (!Array.isArray(record.resources)) throw new Error("platform resource resources is invalid");
  const seen = new Set<string>();
  const resources = record.resources.map((raw, index) => {
    const entry = asRecord(raw);
    if (!entry) throw new Error(`platform resource entry ${index} is invalid`);
    assertExactKeys(entry, MANIFEST_KEYS, `platform resource entry ${index}`);
    const kind = requireText(entry.kind, "kind") as ResourceKind;
    const canonicalPath = resolve(requireText(entry.canonicalPath, "canonicalPath"));
    const digest = requireText(entry.digest, "digest");
    const provenance = requireText(entry.provenance, "provenance") as ResourceProvenance;
    if (!RESOURCE_KINDS.has(kind) || !PROVENANCES.has(provenance) || !/^[0-9a-f]{64}$/.test(digest)) {
      throw new Error(`platform resource entry ${index} is invalid`);
    }
    const root = provenance === "workspace" ? workspaceRoot : platformRoot;
    if (!isWithin(canonicalPath, root)) throw new Error("platform resource path is outside the approved root");
    const identity = `${kind}:${canonicalPath}`;
    if (seen.has(identity)) throw new Error("platform resource manifest contains a duplicate path");
    seen.add(identity);
    return Object.freeze({ kind, canonicalPath, digest, provenance });
  });
  return { workspaceRoot, platformRoot, resources };
}

/**
 * A custom ResourceLoader implementation that never delegates to Pi's broad
 * DefaultResourceLoader discovery. Call reload() before supplying it to an
 * AgentSession.
 */
export class PlatformResourceLoader implements ResourceLoader {
  private readonly workspaceRoot: string;
  private readonly platformRoot: string;
  private readonly resources: readonly PlatformResourceManifestEntry[];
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
    this.resources = validated.resources;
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

  getSkillsPrompt(): string {
    return this.skillsPrompt;
  }

  extendResources(_paths: unknown): never {
    throw new Error("platform resource extension is not permitted");
  }

  async reload(_options?: unknown): Promise<void> {
    try {
      const sdk = await loadPiCodingAgent();
      const contextFiles: Array<{ path: string; content: string }> = [];
      const appendPrompts: string[] = [];
      const appendSources: Array<{ path: string }> = [];
      const provenance: PlatformResourceProvenance[] = [];
      const promptPaths: string[] = [];
      const skillPaths: string[] = [];
      const skillDigests = new Map<string, string>();

      for (const entry of this.resources) {
        const canonicalPath = await realpath(entry.canonicalPath);
        const root = entry.provenance === "workspace" ? await realpath(this.workspaceRoot) : await realpath(this.platformRoot);
        if (!isWithin(canonicalPath, root)) throw new Error("platform resource path escaped its approved root");
        const contentPath = entry.kind === "skill" ? join(canonicalPath, "SKILL.md") : canonicalPath;
        const contentRealPath = await realpath(contentPath);
        if (!isWithin(contentRealPath, root)) throw new Error("platform resource content escaped its approved root");
        const content = await readFile(contentRealPath, "utf8");
        if (digestText(content) !== entry.digest) throw new Error("platform resource digest mismatch");
        provenance.push({
          kind: entry.kind,
          canonicalPath,
          digest: entry.digest,
          provenance: entry.provenance,
        });
        if (entry.kind === "context") contextFiles.push({ path: canonicalPath, content });
        if (entry.kind === "append_prompt") {
          appendPrompts.push(content);
          appendSources.push({ path: canonicalPath });
        }
        if (entry.kind === "template") promptPaths.push(canonicalPath);
        if (entry.kind === "skill") {
          skillPaths.push(canonicalPath);
          skillDigests.set(canonicalPath, entry.digest);
        }
      }

      const skillResults = skillPaths.map((dir) => sdk.loadSkillsFromDir({
        dir,
        source: "platform-manifest",
      }));
      const skills = skillResults.flatMap((result) => result.skills);
      const skillDiagnostics = skillResults.flatMap((result) => result.diagnostics);
      // Prompt-template parsing is exposed through the published
      // DefaultResourceLoader. Its discovery is fully disabled; only the
      // manifest paths are retained as additional prompt paths.
      const promptLoader = new sdk.DefaultResourceLoader({
        cwd: this.workspaceRoot,
        agentDir: this.platformRoot,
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
      this.contextFiles = contextFiles;
      this.appendPrompts = appendPrompts;
      this.appendSources = appendSources;
      this.prompts = promptResult.prompts;
      this.promptDiagnostics = promptResult.diagnostics;
      this.skills = skills;
      this.skillDiagnostics = skillDiagnostics;
      this.skillsPrompt = sdk.formatSkillsForPrompt(skills);
      this.provenance = provenance;
      // Keep the digest map alive through the validation above; an explicit
      // read of every listed skill directory is the only allowed skill path.
      void skillDigests;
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
      throw new Error("platform resources could not be loaded safely");
    }
  }
}

export async function createPlatformResourceLoader(options: PlatformResourceLoaderOptions): Promise<PlatformResourceLoader> {
  const loader = new PlatformResourceLoader(options);
  await loader.reload();
  return loader;
}
