import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import * as readline from "node:readline";

import { Agent } from "@earendil-works/pi-agent-core";
import { AssistantMessageEventStream, Type } from "@earendil-works/pi-ai";

type WorkerFrame = {
	type: string;
	[key: string]: any;
};

type PendingModel = {
	stream: AssistantMessageEventStream;
	};

type PendingTool = {
	resolve: (result: Record<string, unknown>) => void;
	};

const require = createRequire(import.meta.url);
const piPackageJsonPath = require.resolve("@earendil-works/pi-agent-core/package.json");
const piPackageVersion = JSON.parse(readFileSync(piPackageJsonPath, "utf8")).version as string;

function modelDescriptor(): Record<string, unknown> {
	return {
		id: "python-broker-model",
		name: "Python broker model",
		api: "python-broker",
		provider: "python-broker",
		baseUrl: "",
		reasoning: false,
		input: ["text"],
		cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
		contextWindow: 16_000,
		maxTokens: 1_024,
	};
}

function errorAssistantMessage(errorMessage: string): Record<string, unknown> {
	return {
		role: "assistant",
		content: [{ type: "text", text: "" }],
		api: "python-broker",
		provider: "python-broker",
		model: "python-broker-model",
		usage: {
			input: 0,
			output: 0,
			cacheRead: 0,
			cacheWrite: 0,
			totalTokens: 0,
			cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
		},
		stopReason: "aborted",
		errorMessage,
		timestamp: Date.now(),
	};
}

function hasProviderSecretInNode(): boolean {
	return [
		"PI_PROVIDER_API_KEY",
		"PROVIDER_API_KEY",
		"PROVIDER_SECRET",
		"OPENAI_API_KEY",
		"ANTHROPIC_API_KEY",
		"INFERENCE_INTERNAL_API_KEY",
	].some((key) => Boolean(process.env[key]));
}

class PiWorkerRuntime {
	private readonly pendingModels = new Map<string, PendingModel>();
	private readonly pendingTools = new Map<string, PendingTool>();
	private readonly settledToolFrames = new Set<string>();
	private readonly agent: InstanceType<typeof Agent>;
	private requestCounter = 0;
	private runningPrompt?: Promise<void>;

	constructor(private readonly send: (frame: WorkerFrame) => void) {
		const tools = ["echo_tool", "approval_tool", "first_tool", "second_tool"].map((name) => ({
			name,
			label: name,
			description: `Remote canonical tool ${name}`,
			parameters: Type.Object({ value: Type.String() }),
			execute: (toolCallId: string, args: Record<string, unknown>, signal?: AbortSignal) =>
				this.invokeCanonicalTool(toolCallId, name, args, signal),
		}));

		this.agent = new Agent({
			initialState: {
				model: modelDescriptor() as any,
				tools,
			},
			streamFn: (model: any, context: any, options: any) => this.requestModel(model, context, options),
			toolExecution: "sequential",
		});

		this.agent.subscribe(async (event: any) => {
			this.send({ type: "pi.event", event });
			if (event.type === "agent_end") {
				this.send({ type: "turn.complete", messages: event.messages });
			}
		});
	}

	startTurn(prompt: string): void {
		if (this.runningPrompt) throw new Error("worker already has an active turn");
		this.runningPrompt = this.agent.prompt(prompt).catch((error: unknown) => {
			this.send({ type: "worker.error", message: error instanceof Error ? error.message : String(error) });
		}).finally(() => {
			this.runningPrompt = undefined;
		});
	}

	restoreInvocation(invocation: Record<string, unknown>): void {
		this.send({
			type: "canonical_invocation.restored",
			canonicalInvocationId: invocation.canonicalInvocationId,
			modelRegenerationRequested: false,
		});
	}

	resolveModel(requestId: string, events: any[]): void {
		const pending = this.pendingModels.get(requestId);
		if (!pending) {
			this.send({ type: "duplicate_frame_ignored", frameType: "model.response", requestId });
			return;
		}
		for (const event of events) pending.stream.push(event);
		if (events.some((event) => event.type === "done" || event.type === "error")) {
			this.pendingModels.delete(requestId);
		}
	}

	resolveTool(invocationId: string, result: Record<string, unknown>): void {
		if (this.settledToolFrames.has(invocationId)) {
			this.send({ type: "duplicate_frame_ignored", frameType: "tool.result", invocationId });
			return;
		}
		const pending = this.pendingTools.get(invocationId);
		if (!pending) {
			this.send({ type: "duplicate_frame_ignored", frameType: "tool.result", invocationId });
			return;
		}
		this.settledToolFrames.add(invocationId);
		this.pendingTools.delete(invocationId);
		pending.resolve(result);
	}

	async shutdown(): Promise<void> {
		this.agent.abort();
		if (this.runningPrompt) await this.runningPrompt;
	}

	private requestModel(_model: any, context: any, options: any): AssistantMessageEventStream {
		const requestId = `model-request-${++this.requestCounter}`;
		const stream = new AssistantMessageEventStream();
		this.pendingModels.set(requestId, { stream });
		this.send({
			type: "model.request",
			requestId,
			context: {
				systemPrompt: context.systemPrompt,
				messages: context.messages,
				tools: context.tools?.map((tool: any) => ({ name: tool.name, description: tool.description })),
			},
			options: {
				apiKeyPresent: Boolean(options?.apiKey),
				nodeProviderSecretPresent: hasProviderSecretInNode(),
			},
		});

		if (options?.signal) {
			const signal = options.signal as AbortSignal;
			if (signal.aborted) {
				stream.push({ type: "error", reason: "aborted", error: errorAssistantMessage("aborted") } as any);
			} else {
				signal.addEventListener("abort", () => {
					if (!this.pendingModels.has(requestId)) return;
					this.pendingModels.delete(requestId);
					stream.push({ type: "error", reason: "aborted", error: errorAssistantMessage("aborted") } as any);
				}, { once: true });
			}
		}
		return stream;
	}

	private invokeCanonicalTool(
		toolCallId: string,
		toolName: string,
		args: Record<string, unknown>,
		signal?: AbortSignal,
	): Promise<Record<string, unknown>> {
		const canonicalInvocationId = toolCallId;
		const resultPromise = new Promise<Record<string, unknown>>((resolvePromise) => {
			this.pendingTools.set(canonicalInvocationId, { resolve: resolvePromise });
		});
		this.send({
			type: "tool.invoke",
			invocation: {
				canonicalInvocationId,
				toolCallId,
				toolName,
				args,
				idempotencyKey: `pi:${canonicalInvocationId}`,
			},
		});

		if (signal) {
			signal.addEventListener("abort", () => {
				if (!this.pendingTools.has(canonicalInvocationId)) return;
				this.pendingTools.delete(canonicalInvocationId);
				this.settledToolFrames.add(canonicalInvocationId);
				this.send({ type: "duplicate_frame_ignored", frameType: "tool.result", invocationId: canonicalInvocationId });
			}, { once: true });
		}
		return resultPromise;
	}
}

async function main(): Promise<void> {
	const send = (frame: WorkerFrame) => process.stdout.write(`${JSON.stringify(frame)}\n`);
	const runtime = new PiWorkerRuntime(send);
	send({
		type: "ready",
		piPackage: "@earendil-works/pi-agent-core",
		piPackageVersion,
		toolExecution: "sequential",
		nodeProviderSecretPresent: hasProviderSecretInNode(),
	});

	const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
	for await (const line of input) {
		if (!line.trim()) continue;
		const frame = JSON.parse(line) as WorkerFrame;
		try {
			switch (frame.type) {
				case "start_turn":
					runtime.startTurn(String(frame.prompt));
					break;
				case "model.response":
					runtime.resolveModel(String(frame.requestId), frame.events as any[]);
					break;
				case "tool.result":
					runtime.resolveTool(String(frame.invocationId), frame.result as Record<string, unknown>);
					break;
				case "restore_invocation":
					runtime.restoreInvocation(frame.invocation as Record<string, unknown>);
					break;
				case "shutdown":
					await runtime.shutdown();
					send({ type: "stopped" });
					input.close();
					break;
				default:
					send({ type: "worker.error", message: `unknown frame: ${frame.type}` });
			}
		} catch (error) {
			send({ type: "worker.error", message: error instanceof Error ? error.message : String(error) });
		}
	}
}

if (process.argv[1]?.endsWith("worker.ts")) {
	void main();
}
