import { basename, join, resolve, sep } from "node:path";
import { mkdtemp, mkdir, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import type {
  AssistantMessage,
  Context,
  Model,
  SimpleStreamOptions,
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
import {
  decodeFrame,
  encodeFrame,
  JsonObject,
  RuntimeFrame,
} from "./protocol";
import { PiSessionRunner } from "./session-runner";

type PiCodingAgentModule = typeof import("@earendil-works/pi-coding-agent");
type PiAiModule = typeof import("@earendil-works/pi-ai");

export interface SdkBoundaryProbeResult {
  model: {
    forbiddenReads: string[];
    receivedCredential: boolean;
    brokerRequests: number;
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

interface BrokerResponse {
  content: Array<Record<string, unknown>>;
  stopReason: "stop" | "toolUse";
}

interface BrokerHarness {
  runtime: ModelRuntime;
  runner: PiSessionRunner;
  requests: RuntimeFrame[];
  forbiddenReads: string[];
  receivedCredential: () => boolean;
}

interface TrustedResources {
  root: string;
  cwd: string;
  agentDir: string;
  loader: ResourceLoader;
  settingsManager: SettingsManager;
}

const SESSION_ID = "sdk-gate-session";
const OPERATION_ID = "sdk-gate-operation";
const TURN_ID = "sdk-gate-turn";
const SENT_AT = "2026-08-08T00:00:00.000Z";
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
    provider: "platform-broker",
    id: "sdk-gate-model",
    name: "Python broker gate model",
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

function requestFromFrame(frame: RuntimeFrame): Record<string, unknown> {
  return asRecord(asRecord(frame.payload).request);
}

function completionFrame(
  request: Record<string, unknown>,
  response: BrokerResponse,
  sequence: number,
): RuntimeFrame {
  const requestId = stringValue(request.request_id);
  const operationId = stringValue(request.operation_id);
  const sessionId = stringValue(request.session_id) || SESSION_ID;
  const modelRef = stringValue(request.model_ref);
  const separator = modelRef.indexOf(":");
  const provider = separator >= 0 ? modelRef.slice(0, separator) : "platform-broker";
  const modelId = separator >= 0 ? modelRef.slice(separator + 1) : "sdk-gate-model";
  const assistantMessage = {
    role: "assistant",
    content: response.content,
    api: "openai-completions",
    provider,
    model: modelId,
    usage: usage(),
    stopReason: response.stopReason,
    timestamp: Date.now(),
  };
  return decodeFrame(encodeFrame({
    schema_version: "agent.pi.runtime.v1",
    frame_id: `sdk-gate-response-${sequence}`,
    correlation_id: requestId,
    session_id: sessionId,
    operation_id: operationId,
    sequence,
    type: "model.completion",
    sent_at: SENT_AT,
    payload: {
      completion: {
        contract_kind: "result",
        request_id: requestId,
        operation_id: operationId,
        session_id: sessionId,
        stop_reason: response.stopReason,
        assistant_message: assistantMessage,
        usage: {
          prompt_tokens: 1,
          completion_tokens: 1,
          total_tokens: 2,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          reasoning_tokens: 0,
        },
        completed_at: SENT_AT,
      },
    },
  }));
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

function createBrokerHarness(
  responseForRequest: (request: Record<string, unknown>, requestNumber: number) => BrokerResponse,
): BrokerHarness {
  const requests: RuntimeFrame[] = [];
  const forbiddenReads: string[] = [];
  let receivedCredential = false;
  let responseSequence = 0;
  let runner: PiSessionRunner;
  const model = gateModel();

  runner = new PiSessionRunner({
    sessionId: SESSION_ID,
    operationId: OPERATION_ID,
    turnId: TURN_ID,
    sendFrame: async (frame) => {
      if (frame.type !== "model.sample") return;
      requests.push(frame);
      const request = requestFromFrame(frame);
      runner.handleFrame(completionFrame(request, responseForRequest(request, requests.length), ++responseSequence));
    },
  });

  const runtime = {
    streamSimple: (requestedModel: Model<any>, context: Context, options?: SimpleStreamOptions) => {
      const optionRecord = asRecord(options);
      if (typeof optionRecord.apiKey === "string" && optionRecord.apiKey.length > 0) receivedCredential = true;
      if (optionRecord.headers && Object.keys(asRecord(optionRecord.headers)).length > 0) receivedCredential = true;
      if (optionRecord.env && Object.keys(asRecord(optionRecord.env)).length > 0) receivedCredential = true;
      return runner.streamFn(requestedModel, context, options) as any;
    },
    hasConfiguredAuth: () => true,
    checkAuth: async () => undefined,
    isUsingOAuth: () => false,
    getAuth: async () => {
      forbiddenReads.push("auth.json");
      throw new Error("Pi credential lookup is forbidden in the SDK probe");
    },
    getModel: () => model,
    getModels: () => [model],
    getAvailable: async () => [model],
    getAvailableSnapshot: () => [model],
    getProviders: () => [],
    getProvider: () => undefined,
    getError: () => undefined,
    getRegisteredProviderConfig: () => undefined,
    getRegisteredProviderIds: () => [],
    getRegisteredNativeProvider: () => undefined,
    getCompatibilityRequestConfig: () => ({}),
    getProviderAuthStatus: () => ({ configured: true }),
    registerProvider: () => undefined,
    registerNativeProvider: () => undefined,
    unregisterProvider: () => undefined,
    refresh: async () => ({ models: [model] }),
  } as unknown as ModelRuntime;

  return {
    runtime,
    runner,
    requests,
    forbiddenReads,
    receivedCredential: () => receivedCredential,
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
  runtime: ModelRuntime,
  options: {
    sessionId: string;
    noTools: "all";
    tools?: string[];
    customTools?: ToolDefinition[];
  },
): Promise<{ session: AgentSession; sessionManager: SessionManager }> {
  const sessionManager = sdk.SessionManager.inMemory(resources.cwd, { id: options.sessionId });
  const result = await sdk.createAgentSessionFromServices({
    services: servicesFor(resources, runtime),
    sessionManager,
    model: gateModel(),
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
    const modelHarness = createBrokerHarness(() => ({
      content: [{ type: "text", text: "broker response" }],
      stopReason: "stop",
    }));
    const modelSession = await createSession(sdk, resources, modelHarness.runtime, {
      sessionId: "sdk-model-boundary",
      noTools: "all",
    });
    await modelSession.session.prompt("/review reviewer");
    const modelMessages = modelSession.session.messages;
    const streamedText = messageText(modelMessages[modelMessages.length - 1]);
    const modelRequest = requestFromFrame(modelHarness.requests[0]);
    const resourceSkills = resources.loader.getSkills().skills;
    const extensionResult = resources.loader.getExtensions();
    const skillPrompt = sdk.formatSkillsForPrompt(resourceSkills);
    const promptAssemblyUsed =
      modelSession.session.systemPrompt.includes("context marker")
      && modelSession.session.systemPrompt.includes("platform append prompt")
      && skillPrompt.includes("declarative-skill")
      && containsText(modelRequest.messages, "template marker reviewer");
    modelSession.session.dispose();

    const gatewayCalls = { count: 0 };
    const toolHarness = createBrokerHarness((_request, requestNumber) => requestNumber === 1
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
        content: [{ type: "text", text: "broker response" }],
        stopReason: "stop",
      });
    const toolSession = await createSession(sdk, resources, toolHarness.runtime, {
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
        forbiddenReads: modelHarness.forbiddenReads,
        receivedCredential: modelHarness.receivedCredential(),
        brokerRequests: modelHarness.requests.length,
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
