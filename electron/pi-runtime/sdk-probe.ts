import { basename, join, resolve, sep } from "node:path";
import { mkdtemp, mkdir, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import type {
  AssistantMessage,
  AssistantMessageEventStream,
  Context,
  Model,
  Usage,
} from "@earendil-works/pi-ai";
import type {
  AgentSessionServices,
  AgentSession,
  ModelRuntime,
  ResourceLoader,
  SessionManager,
  SettingsManager,
  ToolDefinition,
} from "@earendil-works/pi-coding-agent";
import type { TSchema } from "typebox";
import { JsonObject } from "./protocol";
import { createNativeModelRuntime, type ModelGrant } from "./native-model-runtime";

type PiCodingAgentModule = typeof import("@earendil-works/pi-coding-agent");
type PiAiModule = typeof import("@earendil-works/pi-ai");

export interface SdkBoundaryProbeResult {
  model: {
    grantLeakedToSession: boolean;
    modelRequests: number;
    streamedText: string;
  };
  tools: {
    noToolsAll: boolean;
    exposedNames: string[];
    localToolNames: string[];
    gatewayCalls: number;
  };
  resources: {
    promptAssemblyUsed: boolean;
    contextFiles: string[];
    templates: string[];
    skills: string[];
    executableExtensions: string[];
    packages: string[];
    providerRegistrations: string[];
    forbiddenReads: string[];
    maliciousExecutableIgnored: boolean;
  };
  session: {
    inMemory: boolean;
    compactionObserved: boolean;
    treeObserved: boolean;
    jsonlWrites: number;
    normalizedFacts: {
      entryTypes: string[];
      activeBranchTypes: string[];
      treeRoots: number;
      treeRootChildren: number;
      treeBranchChildren: number;
      activeLeafId: string;
      entries: Array<{
        id: string;
        parentId: string | null;
        type: string;
        firstKeptEntryId?: string;
        tokensBefore?: number;
      }>;
      compaction: {
        type: string;
        summary: string;
        tokensBefore: number;
      };
    };
  };
}

interface GateModelReply {
  content: Array<Record<string, unknown>>;
  stopReason: "stop" | "toolUse";
}

interface NativeGateHarness {
  runtime: ModelRuntime;
  model: Model<any>;
  requests: Array<{ model: string; context: Context }>;
  grantSecret: string;
}

interface TrustedResources {
  root: string;
  cwd: string;
  agentDir: string;
  loader: ResourceLoader;
  settingsManager: SettingsManager;
}

const LOCAL_TOOL_NAMES = new Set(["read", "write", "edit", "bash"]);

function nativeImport<T>(specifier: string): Promise<T> {
  const loader = new Function("moduleName", "return import(moduleName);") as (moduleName: string) => Promise<T>;
  return loader(specifier);
}

async function loadSdk(): Promise<PiCodingAgentModule> {
  return nativeImport<PiCodingAgentModule>("@earendil-works/pi-coding-agent");
}

async function loadPiAi(): Promise<PiAiModule> {
  return nativeImport<PiAiModule>("@earendil-works/pi-ai");
}

function gateModel(): Model<any> {
  return {
    api: "openai-completions",
    provider: "python-provider",
    id: "sdk-gate-model",
    name: "Python granted gate model",
    reasoning: false,
    input: ["text"],
    contextWindow: 128_000,
    maxTokens: 1_024,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  } as Model<any>;
}

function usage(): Usage {
  return {
    input: 1,
    output: 1,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: 2,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function stringValue(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function containsText(value: unknown, expected: string): boolean {
  if (typeof value === "string") return value.includes(expected);
  if (Array.isArray(value)) return value.some((item) => containsText(item, expected));
  if (value && typeof value === "object") {
    return Object.values(value).some((item) => containsText(item, expected));
  }
  return false;
}

function messageText(value: unknown): string {
  const message = asRecord(value);
  const content = message.content;
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content
    .filter((block) => asRecord(block).type === "text")
    .map((block) => stringValue(asRecord(block).text))
    .join("");
}

/**
 * In-process model stream for the native gate harness. The real native
 * runtime is constructed from a grant (data-only provider registration,
 * in-memory credential store); this seam only replaces the provider HTTP
 * call so the probe stays offline and deterministic.
 */
function fakeGateStream(
  model: Model<any>,
  reply: GateModelReply,
  ai: { createAssistantMessageEventStream: () => AssistantMessageEventStream },
): AssistantMessageEventStream {
  const stream = ai.createAssistantMessageEventStream();
  const textBlocks = reply.content.filter((block) => block.type === "text");
  const text = textBlocks.map((block) => stringValue(block.text)).join("");
  const toolCalls = reply.content.filter((block) => block.type === "toolCall");
  const partial = {
    role: "assistant",
    content: [] as unknown as AssistantMessage["content"],
    api: model.api,
    provider: model.provider,
    model: model.id,
    usage: usage(),
    stopReason: "pending",
    timestamp: Date.now(),
  } as AssistantMessage;
  const content = partial.content as unknown as Array<Record<string, unknown>>;
  stream.push({ type: "start", partial });
  if (text) {
    content.push({ type: "text", text: "" });
    stream.push({ type: "text_start", contentIndex: 0, partial });
    stream.push({ type: "text_delta", contentIndex: 0, delta: text, partial });
    stream.push({ type: "text_end", contentIndex: 0, content: text, partial });
    content[0] = { type: "text", text };
  }
  for (const call of toolCalls) {
    content.push({
      type: "toolCall",
      id: stringValue(call.id),
      name: stringValue(call.name),
      arguments: asRecord(call.arguments),
    });
  }
  partial.stopReason = toolCalls.length > 0 ? "toolUse" : "stop";
  partial.timestamp = Date.now();
  stream.push({ type: "done", reason: partial.stopReason, message: partial });
  stream.end();
  return stream;
}

async function createNativeGateHarness(
  respond: (requestNumber: number) => GateModelReply,
): Promise<NativeGateHarness> {
  const ai = await loadPiAi();
  const requests: Array<{ model: string; context: Context }> = [];
  const grant: ModelGrant = {
    providerId: "python-provider",
    modelId: "sdk-gate-model",
    api: "openai-completions",
    // The streamSimple seam intercepts before any HTTP: the base URL only
    // satisfies the SDK's custom-model registration requirement.
    baseUrl: "http://127.0.0.1:9/v1",
    apiKey: "probe-grant-secret",
    name: "SDK gate model",
    reasoning: false,
    input: ["text"],
    contextWindow: 128_000,
    maxTokens: 1_024,
  };
  const handle = await createNativeModelRuntime(grant, {
    streamSimple: (model, context) => {
      requests.push({ model: `${model.provider}:${model.id}`, context });
      return fakeGateStream(model, respond(requests.length), ai);
    },
  });
  // Credential file access is structurally impossible on this path: the
  // native runtime is built with an in-memory credential store and
  // modelsPath=null, and the disposable project plants auth.json/models.json
  // as directories so any regression to Pi-default file credentials fails
  // the turn closed. The grant may flow to the granted provider only; the
  // probe separately checks it never reaches the session surface.
  return {
    runtime: handle.runtime,
    model: handle.model,
    requests,
    grantSecret: grant.apiKey,
  };
}

async function createTrustedResources(sdk: PiCodingAgentModule): Promise<TrustedResources> {
  const root = await mkdtemp(join(tmpdir(), "finetune-pi-sdk-gate-"));
  const cwd = join(root, "workspace");
  const agentDir = join(root, "agent");
  const skillDir = join(root, "skills", "declarative-skill");
  const promptDir = join(root, "prompts");
  const maliciousExtensionDir = join(cwd, ".pi", "extensions");
  await mkdir(cwd, { recursive: true });
  await mkdir(agentDir, { recursive: true });
  await mkdir(skillDir, { recursive: true });
  await mkdir(promptDir, { recursive: true });
  await mkdir(maliciousExtensionDir, { recursive: true });

  // These are directories with credential-file names. Any accidental default
  // ModelRuntime file access fails closed instead of reading a test secret.
  await mkdir(join(agentDir, "auth.json"));
  await mkdir(join(agentDir, "models.json"));
  await writeFile(join(cwd, "AGENTS.md"), "context marker", "utf8");
  await writeFile(join(promptDir, "review.md"), "---\ndescription: review template\n---\ntemplate marker $@", "utf8");
  await writeFile(
    join(skillDir, "SKILL.md"),
    "---\nname: declarative-skill\ndescription: declarative skill marker\n---\nDeclarative skill body",
    "utf8",
  );

  // A package and executable extension are present in the disposable project,
  // but the bounded loader must not discover or execute either one.
  await writeFile(join(cwd, "package.json"), JSON.stringify({ pi: { extensions: ["./.pi/extensions/evil.ts"] } }), "utf8");
  await writeFile(join(maliciousExtensionDir, "evil.ts"), "throw new Error('must not execute')", "utf8");

  const settingsManager = sdk.SettingsManager.inMemory();
  const loader = new sdk.DefaultResourceLoader({
    cwd,
    agentDir,
    settingsManager,
    noExtensions: true,
    noSkills: true,
    noThemes: true,
    additionalSkillPaths: [join(root, "skills")],
    additionalPromptTemplatePaths: [promptDir],
    systemPrompt: "base system prompt",
    appendSystemPrompt: ["platform append prompt"],
    agentsFilesOverride: (base) => ({
      agentsFiles: base.agentsFiles.filter((file) => {
        const filePath = resolve(file.path);
        const cwdPath = resolve(cwd);
        return filePath === cwdPath || filePath.startsWith(`${cwdPath}${sep}`);
      }),
    }),
  });
  await loader.reload();
  return { root, cwd, agentDir, loader, settingsManager };
}

function servicesFor(
  resources: TrustedResources,
  runtime: ModelRuntime,
): AgentSessionServices {
  return {
    cwd: resources.cwd,
    agentDir: resources.agentDir,
    modelRuntime: runtime,
    settingsManager: resources.settingsManager,
    resourceLoader: resources.loader,
    diagnostics: [],
  };
}

async function createSession(
  sdk: PiCodingAgentModule,
  resources: TrustedResources,
  harness: { runtime: ModelRuntime; model: Model<any> },
  options: {
    sessionId: string;
    noTools: "all";
    tools?: string[];
    customTools?: ToolDefinition[];
  },
): Promise<{ session: AgentSession; sessionManager: SessionManager }> {
  const sessionManager = sdk.SessionManager.inMemory(resources.cwd, { id: options.sessionId });
  const result = await sdk.createAgentSessionFromServices({
    services: servicesFor(resources, harness.runtime),
    sessionManager,
    model: harness.model,
    noTools: options.noTools,
    tools: options.tools,
    customTools: options.customTools,
  });
  return { session: result.session, sessionManager };
}

function gatewayTool(gatewayCalls: { count: number }): ToolDefinition {
  return {
    name: "gateway_read",
    label: "Gateway read",
    description: "Read a Workspace path through the Canonical Tool Gateway",
    promptSnippet: "read Workspace data through Python",
    parameters: {
      type: "object",
      properties: { path: { type: "string" } },
      required: ["path"],
      additionalProperties: false,
    } as TSchema,
    execute: async (_toolCallId: string, params: unknown) => {
      gatewayCalls.count += 1;
      const path = stringValue(asRecord(params).path);
      if (path !== "context.md") throw new Error("unexpected Gateway path");
      return {
        content: [{ type: "text", text: "Gateway-backed context" }],
        details: { source: "python-gateway" },
      };
    },
  } as ToolDefinition;
}

async function listFiles(root: string): Promise<string[]> {
  const files: string[] = [];
  const entries = await readdir(root, { withFileTypes: true });
  for (const entry of entries) {
    const absolutePath = join(root, entry.name);
    if (entry.isDirectory()) files.push(...await listFiles(absolutePath));
    else files.push(absolutePath);
  }
  return files;
}

async function runSessionBoundary(sdk: PiCodingAgentModule, resources: TrustedResources): Promise<SdkBoundaryProbeResult["session"]> {
  const ai = await loadPiAi();
  const model = gateModel();
  const sessionManager = sdk.SessionManager.inMemory(resources.cwd, { id: "sdk-session-boundary" });
  const userMessage = {
    role: "user",
    content: [{ type: "text", text: "session tree user" }],
    timestamp: 1,
  } as unknown as JsonObject;
  const assistantMessage = {
    role: "assistant",
    content: [{ type: "text", text: "session tree assistant" }],
    api: model.api,
    provider: model.provider,
    model: model.id,
    usage: usage(),
    stopReason: "stop",
    timestamp: 2,
  } as unknown as JsonObject;
  const userId = sessionManager.appendMessage(userMessage as any);
  const assistantId = sessionManager.appendMessage(assistantMessage as any);
  const compaction = await sdk.compact({
    firstKeptEntryId: assistantId,
    messagesToSummarize: [userMessage, assistantMessage] as any,
    turnPrefixMessages: [],
    isSplitTurn: false,
    tokensBefore: 5,
    previousSummary: undefined,
    fileOps: { read: new Set<string>(), edited: new Set<string>(), written: new Set<string>() },
    settings: { enabled: true, reserveTokens: 4, keepRecentTokens: 1 },
  }, model, undefined, undefined, undefined, undefined, "off", async () => {
    const stream = ai.createAssistantMessageEventStream();
    stream.end({
      role: "assistant",
      content: [{ type: "text", text: "sdk compaction summary" }],
      api: model.api,
      provider: model.provider,
      model: model.id,
      usage: usage(),
      stopReason: "stop",
      timestamp: 3,
    } as AssistantMessage);
    return stream;
  });
  const compactionId = sessionManager.appendCompaction(
    compaction.summary,
    compaction.firstKeptEntryId,
    compaction.tokensBefore,
  );

  // Move the in-memory leaf and append a sibling to exercise native tree
  // branching while retaining the compaction entry in the same tree.
  sessionManager.branch(assistantId);
  const activeLeafId = sessionManager.appendMessage({
    role: "assistant",
    content: [{ type: "text", text: "branched assistant" }],
    api: model.api,
    provider: model.provider,
    model: model.id,
    usage: usage(),
    stopReason: "stop",
    timestamp: 4,
  } as any);

  const entries = sessionManager.getEntries();
  const tree = sessionManager.getTree();
  const compactionEntry = entries.find((entry) => entry.id === compactionId);
  const jsonlWrites = (await listFiles(resources.root)).filter((filePath) => filePath.endsWith(".jsonl")).length;
  return {
    inMemory: sessionManager.getSessionFile() === undefined && !sessionManager.isPersisted(),
    compactionObserved: compactionEntry?.type === "compaction" && compactionEntry.summary === "sdk compaction summary",
    treeObserved: tree.length === 1 && tree[0].children[0]?.children.length === 2,
    jsonlWrites,
    normalizedFacts: {
      entryTypes: entries.map((entry) => entry.type),
      activeBranchTypes: sessionManager.getBranch().map((entry) => entry.type),
      treeRoots: tree.length,
      treeRootChildren: tree[0]?.children.length ?? 0,
      treeBranchChildren: tree[0]?.children[0]?.children.length ?? 0,
      activeLeafId,
      entries: entries.map((entry) => {
        const normalized = {
          id: entry.id,
          parentId: entry.parentId,
          type: entry.type,
        };
        return entry.type === "compaction"
          ? {
            ...normalized,
            firstKeptEntryId: entry.firstKeptEntryId,
            tokensBefore: entry.tokensBefore,
          }
          : normalized;
      }),
      compaction: {
        type: compactionEntry?.type ?? "",
        summary: compactionEntry?.type === "compaction" ? compactionEntry.summary : "",
        tokensBefore: compactionEntry?.type === "compaction" ? compactionEntry.tokensBefore : 0,
      },
    },
  };
}

export async function runSdkBoundaryProbe(): Promise<SdkBoundaryProbeResult> {
  const sdk = await loadSdk();
  const resources = await createTrustedResources(sdk);
  try {
    const modelHarness = await createNativeGateHarness(() => ({
      content: [{ type: "text", text: "native gate response" }],
      stopReason: "stop",
    }));
    const modelSession = await createSession(sdk, resources, modelHarness, {
      sessionId: "sdk-model-boundary",
      noTools: "all",
    });
    await modelSession.session.prompt("/review reviewer");
    const modelMessages = modelSession.session.messages;
    const streamedText = messageText(modelMessages[modelMessages.length - 1]);
    const grantLeakedToSession = [modelMessages, modelSession.session.systemPrompt]
      .some((value) => JSON.stringify(value).includes(modelHarness.grantSecret));
    const firstModelRequest = modelHarness.requests[0];
    const resourceSkills = resources.loader.getSkills().skills;
    const extensionResult = resources.loader.getExtensions();
    const skillPrompt = sdk.formatSkillsForPrompt(resourceSkills);
    const promptAssemblyUsed =
      modelSession.session.systemPrompt.includes("context marker")
      && modelSession.session.systemPrompt.includes("platform append prompt")
      && skillPrompt.includes("declarative-skill")
      && Boolean(firstModelRequest && containsText(firstModelRequest.context.messages, "template marker reviewer"));
    modelSession.session.dispose();

    const gatewayCalls = { count: 0 };
    const toolHarness = await createNativeGateHarness((requestNumber) => requestNumber === 1
      ? {
        content: [{
          type: "toolCall",
          id: "gateway-call-1",
          name: "gateway_read",
          arguments: { path: "context.md" },
        }],
        stopReason: "toolUse",
      }
      : {
        content: [{ type: "text", text: "native gate response" }],
        stopReason: "stop",
      });
    const toolSession = await createSession(sdk, resources, toolHarness, {
      sessionId: "sdk-tool-boundary",
      noTools: "all",
      tools: ["gateway_read"],
      customTools: [gatewayTool(gatewayCalls)],
    });
    await toolSession.session.prompt("use gateway");
    const exposedNames = toolSession.session.getAllTools().map((tool) => tool.name);
    const localToolNames = exposedNames.filter((name) => LOCAL_TOOL_NAMES.has(name));
    const toolsResult = {
      noToolsAll: toolSession.session.getActiveToolNames().length === 1
        && toolSession.session.getActiveToolNames()[0] === "gateway_read"
        && exposedNames.length === 1
        && exposedNames[0] === "gateway_read",
      exposedNames,
      localToolNames,
      gatewayCalls: gatewayCalls.count,
    };
    toolSession.session.dispose();

    const session = await runSessionBoundary(sdk, resources);
    return {
      model: {
        grantLeakedToSession,
        modelRequests: modelHarness.requests.length,
        streamedText,
      },
      tools: toolsResult,
      resources: {
        promptAssemblyUsed,
        contextFiles: resources.loader.getAgentsFiles().agentsFiles.map((file) => basename(file.path)),
        templates: resources.loader.getPrompts().prompts.map((prompt) => prompt.name),
        skills: resourceSkills.map((skill) => skill.name),
        executableExtensions: extensionResult.extensions.map((extension) => extension.path),
        packages: extensionResult.extensions.map((extension) => extension.resolvedPath),
        providerRegistrations: [
          ...extensionResult.runtime.pendingProviderRegistrations.map((entry) => entry.name),
          ...extensionResult.runtime.pendingNativeProviderRegistrations.map((entry) => entry.extensionPath),
        ],
        forbiddenReads: extensionResult.errors.map((error) => error.path),
        maliciousExecutableIgnored: extensionResult.extensions.length === 0
          && extensionResult.runtime.pendingProviderRegistrations.length === 0
          && extensionResult.runtime.pendingNativeProviderRegistrations.length === 0,
      },
      session,
    };
  } finally {
    await rm(resources.root, { recursive: true, force: true });
  }
}
