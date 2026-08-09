/**
 * Task 9 Platform Model adapter.
 *
 * The model fact is an already-persisted Python fact. This module deliberately
 * does not import Pi's credential/model stores and never constructs a native
 * provider. The only outbound operation is the existing Python broker
 * StreamFn seam.
 */

import type {
  Api,
  ApiStreamOptions,
  AssistantMessage,
  AssistantMessageEventStream,
  AuthCheck,
  AuthResult,
  Context,
  Model,
  ModelsRefreshResult,
  SimpleStreamOptions,
} from "@earendil-works/pi-ai";
import type { StreamFn } from "@earendil-works/pi-agent-core";

export const PLATFORM_MODEL_SCHEMA_VERSION = "platform.model.v1" as const;
export const PLATFORM_MODEL_REF = "server-authoritative-model" as const;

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

const MODEL_FACT_KEYS = new Set([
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
]);

export interface PlatformModelFact {
  readonly schemaVersion: typeof PLATFORM_MODEL_SCHEMA_VERSION;
  readonly provider: string;
  readonly modelId: string;
  readonly api: Api;
  readonly name: string;
  readonly reasoning: boolean;
  readonly input: readonly ("text" | "image")[];
  readonly contextWindow: number;
  readonly maxTokens: number;
  readonly baseUrl?: string;
}

export interface PlatformModelRuntimeOptions {
  readonly fact: PlatformModelFact;
  readonly streamFn: StreamFn;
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
    if (SECRET_FIELD_NAMES.has(normalizedKey(key))) {
      throw new Error("platform model fact contains a forbidden credential field");
    }
    assertNoSecretFields(nested);
  }
}

function requireText(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new Error(`platform model fact ${field} is invalid`);
  }
  return value;
}

function requireNonNegativeInteger(value: unknown, field: string): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    throw new Error(`platform model fact ${field} is invalid`);
  }
  return value;
}

function validateFact(input: PlatformModelFact): PlatformModelFact {
  const record = asRecord(input);
  if (!record) throw new Error("platform model fact is invalid");
  assertNoSecretFields(record);
  for (const key of Object.keys(record)) {
    if (!MODEL_FACT_KEYS.has(key)) throw new Error(`platform model fact has unknown field ${key}`);
  }
  if (record.schemaVersion !== PLATFORM_MODEL_SCHEMA_VERSION) {
    throw new Error("platform model fact schema version is unsupported");
  }
  const provider = requireText(record.provider, "provider");
  const modelId = requireText(record.modelId, "modelId");
  const api = requireText(record.api, "api") as Api;
  const name = requireText(record.name, "name");
  if (typeof record.reasoning !== "boolean") throw new Error("platform model fact reasoning is invalid");
  if (!Array.isArray(record.input) || record.input.length === 0 || record.input.some((item) => item !== "text" && item !== "image")) {
    throw new Error("platform model fact input is invalid");
  }
  const contextWindow = requireNonNegativeInteger(record.contextWindow, "contextWindow");
  const maxTokens = requireNonNegativeInteger(record.maxTokens, "maxTokens");
  const baseUrl = record.baseUrl === undefined ? "" : requireText(record.baseUrl, "baseUrl");
  return Object.freeze({
    schemaVersion: PLATFORM_MODEL_SCHEMA_VERSION,
    provider,
    modelId,
    api,
    name,
    reasoning: record.reasoning,
    input: Object.freeze([...record.input]) as readonly ("text" | "image")[],
    contextWindow,
    maxTokens,
    baseUrl,
  });
}

function modelFromFact(fact: PlatformModelFact): Model<Api> {
  return Object.freeze({
    id: fact.modelId,
    name: fact.name,
    api: fact.api,
    provider: fact.provider,
    baseUrl: fact.baseUrl || "",
    reasoning: fact.reasoning,
    input: [...fact.input],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    contextWindow: fact.contextWindow,
    maxTokens: fact.maxTokens,
  }) as Model<Api>;
}

function requestedModel(value: string | Model<Api> | undefined): { provider: string; id: string } | undefined {
  if (typeof value === "string") return undefined;
  if (!value || typeof value !== "object") return undefined;
  return { provider: String(value.provider), id: String(value.id) };
}

function safeStreamOptions(options: SimpleStreamOptions | ApiStreamOptions<Api> | undefined): SimpleStreamOptions {
  // The broker owns credentials and all provider-specific request settings.
  // The Pi adapter forwards only cancellation, never the caller's auth bag.
  return options?.signal ? { signal: options.signal } : {};
}

function unsupported(operation: string): never {
  throw new Error(`platform model operation is not supported: ${operation}`);
}

/**
 * Minimal Models-compatible runtime used by AgentSession.
 *
 * It is intentionally a duck-typed implementation: the published SDK accepts
 * the runtime through its public ModelRuntime service slot, while the actual
 * provider/model/secret authority remains in Python.
 */
export class PlatformModelRuntime {
  public readonly fact: PlatformModelFact;
  public readonly model: Model<Api>;
  public readonly modelRef = PLATFORM_MODEL_REF;

  private readonly streamFn: StreamFn;

  constructor(options: PlatformModelRuntimeOptions) {
    if (!options || typeof options !== "object" || typeof options.streamFn !== "function") {
      throw new Error("platform model runtime configuration is incomplete");
    }
    const optionRecord = options as unknown as Record<string, unknown>;
    for (const key of Object.keys(optionRecord)) {
      if (key !== "fact" && key !== "streamFn") throw new Error(`platform model runtime has unknown field ${key}`);
    }
    this.fact = validateFact(options.fact);
    this.model = modelFromFact(this.fact);
    this.streamFn = options.streamFn;
  }

  getProviders(): readonly [] {
    // No Pi provider registration is authoritative in this adapter.
    return [];
  }

  getProvider(_id: string): undefined {
    return undefined;
  }

  getModels(provider?: string): readonly Model<Api>[] {
    if (provider !== undefined && provider !== this.fact.provider) return [];
    return [this.model];
  }

  getModel(provider: string, id: string): Model<Api> | undefined {
    return provider === this.fact.provider && id === this.fact.modelId ? this.model : undefined;
  }

  async refresh(): Promise<ModelsRefreshResult> {
    return { aborted: false, errors: new Map() };
  }

  async checkAuth(providerId: string): Promise<AuthCheck | undefined> {
    if (providerId !== this.fact.provider) return undefined;
    return { type: "api_key", source: "python-broker" };
  }

  async getAvailable(provider?: string): Promise<readonly Model<Api>[]> {
    return this.getModels(provider);
  }

  async getAuth(providerOrModel: string | Model<Api>): Promise<AuthResult | undefined> {
    const provider = typeof providerOrModel === "string"
      ? providerOrModel
      : requestedModel(providerOrModel)?.provider;
    if (provider !== this.fact.provider) return undefined;
    // Empty headers are deliberate. The Python broker, not this process,
    // resolves the real auth and performs the provider request.
    return { auth: { headers: {} }, source: "python-broker" };
  }

  hasConfiguredAuth(providerId: string): boolean {
    return providerId === this.fact.provider;
  }

  isUsingOAuth(_providerId: string): boolean {
    return false;
  }

  getProviderAuthStatus(providerId: string): { providerId: string; configured: boolean; source?: string } {
    return {
      providerId,
      configured: providerId === this.fact.provider,
      source: providerId === this.fact.provider ? "python-broker" : undefined,
    };
  }

  getAvailableSnapshot(): readonly Model<Api>[] {
    return this.getModels();
  }

  getError(): undefined {
    return undefined;
  }

  getRegisteredProviderConfig(): undefined {
    return undefined;
  }

  getRegisteredProviderIds(): readonly [] {
    return [];
  }

  getRegisteredNativeProvider(): undefined {
    return undefined;
  }

  getCompatibilityRequestConfig(_model: Model<Api>): Record<string, never> {
    return {};
  }

  stream<T extends Api>(model: Model<T>, context: Context, options?: ApiStreamOptions<T>): AssistantMessageEventStream | Promise<AssistantMessageEventStream> {
    return this.streamSimple(model as Model<Api>, context, options);
  }

  complete<T extends Api>(model: Model<T>, context: Context, options?: ApiStreamOptions<T>): Promise<AssistantMessage> {
    return this.completeSimple(model as Model<Api>, context, options);
  }

  streamSimple(model: Model<Api>, context: Context, options?: SimpleStreamOptions): AssistantMessageEventStream | Promise<AssistantMessageEventStream> {
    if (model.provider !== this.fact.provider || model.id !== this.fact.modelId || model.api !== this.fact.api) {
      throw new Error("platform model rejected a non-authoritative model");
    }
    return this.streamFn(this.model, context, safeStreamOptions(options));
  }

  async completeSimple(model: Model<Api>, context: Context, options?: SimpleStreamOptions): Promise<AssistantMessage> {
    const stream = await this.streamSimple(model, context, options);
    return stream.result();
  }

  async getAuthForModel(model: Model<Api>): Promise<AuthResult | undefined> {
    return this.getAuth(model);
  }

  async listCredentials(): Promise<readonly []> {
    return [];
  }

  setRuntimeApiKey(_providerId: string, _apiKey: string): never {
    return unsupported("setRuntimeApiKey");
  }

  removeRuntimeApiKey(_providerId: string): never {
    return unsupported("removeRuntimeApiKey");
  }

  registerNativeProvider(): never {
    return unsupported("registerNativeProvider");
  }

  registerProvider(): never {
    return unsupported("registerProvider");
  }

  unregisterProvider(): never {
    return unsupported("unregisterProvider");
  }

  login(): never {
    return unsupported("login");
  }

  logout(): never {
    return unsupported("logout");
  }

  async checkAuthForModel(model: Model<Api>): Promise<AuthCheck | undefined> {
    return this.checkAuth(model.provider);
  }
}

export function createPlatformModelRuntime(options: PlatformModelRuntimeOptions): PlatformModelRuntime {
  return new PlatformModelRuntime(options);
}
