/**
 * Native Pi model runtime built from a Python-issued model grant (Task 16F).
 *
 * The grant arrives over the private runtime WebSocket and is the only path a
 * provider credential may enter this process. It lives in memory only: this
 * module never reads auth.json / models.json, never reads credential
 * environment variables, never writes the grant to disk, and never logs the
 * api key. Provider registration is data-only (registerProvider with a
 * config object); executable provider loaders stay forbidden.
 */

import type {
  Api,
  AssistantMessageEventStream,
  Context,
  Credential,
  CredentialInfo,
  CredentialStore,
  Model,
  SimpleStreamOptions,
} from "@earendil-works/pi-ai";
import type { ModelRuntime } from "@earendil-works/pi-coding-agent";
import type { JsonObject } from "./protocol";

type PiCodingAgentModule = typeof import("@earendil-works/pi-coding-agent");

let piCodingAgentPromise: Promise<PiCodingAgentModule> | undefined;

function loadPiCodingAgentModule(): Promise<PiCodingAgentModule> {
  piCodingAgentPromise ??= new Function("moduleName", "return import(moduleName);")(
    "@earendil-works/pi-coding-agent",
  ) as Promise<PiCodingAgentModule>;
  return piCodingAgentPromise;
}

export interface ModelGrant {
  readonly providerId: string;
  readonly modelId: string;
  readonly api: Api;
  readonly baseUrl: string | null;
  readonly apiKey: string;
  readonly name: string;
  readonly reasoning: boolean;
  readonly input: readonly ("text" | "image")[];
  readonly contextWindow: number;
  readonly maxTokens: number;
}

/**
 * Secret-free model identity persisted by Python and journaled with the
 * session (moved here from the deleted platform-model-runtime adapter; the
 * fact stays the wire contract between the grant and the adapter facts).
 */
export const PLATFORM_MODEL_SCHEMA_VERSION = "platform.model.v1" as const;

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

/** Extract a grant from the protocol-validated payload.grant object. */
export function modelGrantFromPayload(value: unknown): ModelGrant {
  const record = value as Record<string, unknown> | null;
  if (!record || typeof record !== "object") throw new Error("coding-agent model grant is invalid");
  const str = (key: string): string => {
    const item = record[key];
    if (typeof item !== "string" || item.length === 0) throw new Error(`coding-agent model grant ${key} is invalid`);
    return item;
  };
  const num = (key: string): number => {
    const item = record[key];
    if (typeof item !== "number" || !Number.isSafeInteger(item) || item < 1) {
      throw new Error(`coding-agent model grant ${key} is invalid`);
    }
    return item;
  };
  if (!Array.isArray(record.input) || record.input.length === 0
    || record.input.some((item) => item !== "text" && item !== "image")) {
    throw new Error("coding-agent model grant input is invalid");
  }
  if (typeof record.reasoning !== "boolean") throw new Error("coding-agent model grant reasoning is invalid");
  const baseUrl = typeof record.base_url === "string" && record.base_url.length > 0 ? record.base_url : null;
  return Object.freeze({
    providerId: str("provider_id"),
    modelId: str("model_id"),
    api: str("api") as Api,
    baseUrl,
    apiKey: str("api_key"),
    name: str("name"),
    reasoning: record.reasoning,
    input: Object.freeze([...record.input]) as readonly ("text" | "image")[],
    contextWindow: num("context_window"),
    maxTokens: num("max_tokens"),
  });
}

/** Diagnostic-safe projection of a grant: the api key never survives this. */
export function redactModelGrant(grant: ModelGrant): JsonObject {
  return {
    provider_id: grant.providerId,
    model_id: grant.modelId,
    api: grant.api,
    base_url: grant.baseUrl,
    api_key: "[redacted]",
    name: grant.name,
    reasoning: grant.reasoning,
    input: [...grant.input],
    context_window: grant.contextWindow,
    max_tokens: grant.maxTokens,
  };
}

/**
 * App-owned in-memory credential store. The native ModelRuntime reads
 * credentials only through this seam, so no auth file is ever touched.
 */
class InMemoryCredentialStore implements CredentialStore {
  private readonly entries = new Map<string, Credential>();

  async read(providerId: string): Promise<Credential | undefined> {
    return this.entries.get(providerId);
  }

  async list(): Promise<readonly CredentialInfo[]> {
    return [...this.entries.entries()].map(([providerId, credential]) => ({
      providerId,
      type: credential.type,
    }));
  }

  async modify(
    providerId: string,
    fn: (current: Credential | undefined) => Promise<Credential | undefined>,
  ): Promise<Credential | undefined> {
    const next = await fn(this.entries.get(providerId));
    if (next) this.entries.set(providerId, next);
    return this.entries.get(providerId);
  }

  async delete(providerId: string): Promise<void> {
    this.entries.delete(providerId);
  }
}

export interface NativeModelRuntimeOptions {
  /** Test seam: in-process stream implementation instead of provider HTTP. */
  readonly streamSimple?: (model: Model<Api>, context: Context, options?: SimpleStreamOptions) => AssistantMessageEventStream;
}

export interface NativeModelRuntimeHandle {
  readonly runtime: ModelRuntime;
  readonly model: Model<Api>;
}

export async function createNativeModelRuntime(
  grant: ModelGrant,
  options: NativeModelRuntimeOptions = {},
): Promise<NativeModelRuntimeHandle> {
  const sdk = await loadPiCodingAgentModule();
  const runtime = await sdk.ModelRuntime.create({
    credentials: new InMemoryCredentialStore(),
    modelsPath: null,
    allowModelNetwork: false,
  });
  runtime.registerProvider(grant.providerId, {
    // A null base_url defers to the SDK builtin provider's canonical endpoint.
    ...(grant.baseUrl ? { baseUrl: grant.baseUrl } : {}),
    apiKey: grant.apiKey,
    api: grant.api,
    ...(options.streamSimple ? { streamSimple: options.streamSimple } : {}),
    models: [{
      id: grant.modelId,
      name: grant.name,
      api: grant.api,
      reasoning: grant.reasoning,
      input: [...grant.input],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: grant.contextWindow,
      maxTokens: grant.maxTokens,
    }],
  });
  const model = runtime.getModel(grant.providerId, grant.modelId);
  if (!model) throw new Error("coding-agent native model registration failed");
  return { runtime, model };
}
