import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createRequire } from "node:module";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export type SpikeScenario = "model-text-and-tool" | "approval-restart" | "sequential-tools";

export type ToolInvocation = {
	canonicalInvocationId: string;
	toolCallId: string;
	toolName: string;
	args: Record<string, unknown>;
	idempotencyKey: string;
};

export type WorkerFrame = {
	type: string;
	[key: string]: unknown;
};

type ToolResult = {
	content: string;
	details: Record<string, unknown>;
	isError?: boolean;
	terminate?: boolean;
};

type ModelRequestFrame = WorkerFrame & {
	type: "model.request";
	requestId: string;
	context: Record<string, unknown>;
};

const usage = {
	input: 1,
	output: 1,
	cacheRead: 0,
	cacheWrite: 0,
	totalTokens: 2,
	cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
};

function assistantMessage(
	content: Array<Record<string, unknown>>,
	stopReason: "pending" | "stop" | "toolUse",
): Record<string, unknown> {
	return {
		role: "assistant",
		content,
		api: "python-broker",
		provider: "python-broker",
		model: "python-broker-model",
		usage,
		stopReason,
		timestamp: Date.now(),
	};
}

function textEvents(text: string): Record<string, unknown>[] {
	const initial = assistantMessage([], "pending");
	const withText = assistantMessage([{ type: "text", text }], "pending");
	return [
		{ type: "start", partial: initial },
		{ type: "text_start", contentIndex: 0, partial: initial },
		{ type: "text_delta", contentIndex: 0, delta: text, partial: withText },
		{ type: "text_end", contentIndex: 0, content: text, partial: withText },
		{ type: "done", reason: "stop", message: assistantMessage([{ type: "text", text }], "stop") },
	];
}

function toolCallEvents(
	calls: Array<{ id: string; name: string; value: string }>,
): Record<string, unknown>[] {
	const toolContent = calls.map((call) => ({
		type: "toolCall",
		id: call.id,
		name: call.name,
		arguments: { value: call.value },
	}));
	const withTools = assistantMessage(toolContent, "pending");
	const events: Record<string, unknown>[] = [{ type: "start", partial: assistantMessage([], "pending") }];
	for (let index = 0; index < calls.length; index += 1) {
		const call = calls[index];
		events.push({ type: "toolcall_start", contentIndex: index, partial: withTools });
		events.push({
			type: "toolcall_delta",
			contentIndex: index,
			delta: JSON.stringify({ value: call.value }),
			partial: withTools,
		});
		events.push({
			type: "toolcall_end",
			contentIndex: index,
			toolCall: toolContent[index],
			partial: withTools,
		});
	}
	events.push({
		type: "done",
		reason: "toolUse",
		message: assistantMessage(toolContent, "toolUse"),
	});
	return events;
}

export class FakePythonBroker {
	/** The secret is intentionally private to the broker-side test object. */
	readonly providerSecret = "python-only-provider-secret";
	readonly modelRequests: ModelRequestFrame[] = [];
	readonly toolInvocations: ToolInvocation[] = [];
	readonly duplicateResultFrames: string[] = [];
	readonly executedInvocationIds: string[] = [];
	persistedAssistantMessage?: Record<string, unknown>;

	private sendFrame?: (frame: WorkerFrame) => void;
	private readonly pendingApprovals = new Map<string, ToolInvocation>();
	private readonly results = new Map<string, ToolResult>();

	constructor(readonly scenario: SpikeScenario) {}

	attach(sendFrame: (frame: WorkerFrame) => void): void {
		this.sendFrame = sendFrame;
	}

	handleWorkerFrame(frame: WorkerFrame): void {
		if (frame.type === "model.request") {
			this.handleModelRequest(frame as ModelRequestFrame);
			return;
		}
		if (frame.type === "tool.invoke") {
			this.handleToolInvocation(frame.invocation as ToolInvocation);
			return;
		}
	}

	approve(canonicalInvocationId: string): ToolResult {
		if (!this.pendingApprovals.has(canonicalInvocationId) && !this.results.has(canonicalInvocationId)) {
			throw new Error(`No pending approval for ${canonicalInvocationId}`);
		}
		return this.executeOnce(canonicalInvocationId);
	}

	settle(canonicalInvocationId: string): ToolResult {
		return this.executeOnce(canonicalInvocationId);
	}

	sendDuplicateResult(canonicalInvocationId: string): void {
		const result = this.results.get(canonicalInvocationId);
		if (!result) throw new Error(`No result for ${canonicalInvocationId}`);
		this.duplicateResultFrames.push(canonicalInvocationId);
		this.send({ type: "tool.result", invocationId: canonicalInvocationId, result });
	}

	private handleModelRequest(frame: ModelRequestFrame): void {
		this.modelRequests.push(frame);
		const requestNumber = this.modelRequests.length;
		let events: Record<string, unknown>[];

		if (this.scenario === "model-text-and-tool" && requestNumber === 1) {
			events = toolCallEvents([{ id: "invocation-echo", name: "echo_tool", value: "from-python-broker" }]);
		} else if (this.scenario === "approval-restart" && requestNumber === 1) {
			events = toolCallEvents([{ id: "invocation-approval", name: "approval_tool", value: "approved" }]);
		} else if (this.scenario === "sequential-tools" && requestNumber === 1) {
			events = toolCallEvents([
				{ id: "invocation-first", name: "first_tool", value: "first" },
				{ id: "invocation-second", name: "second_tool", value: "second" },
			]);
		} else {
			events = textEvents(
				this.scenario === "sequential-tools" ? "both-tools-complete" : "tool-result-accepted",
			);
		}
		if (this.scenario === "approval-restart" && requestNumber === 1) {
			const completedEvent = events.find((event) => event.type === "done");
			this.persistedAssistantMessage = completedEvent?.message as Record<string, unknown> | undefined;
		}

		this.send({ type: "model.response", requestId: frame.requestId, events });
	}

	private handleToolInvocation(invocation: ToolInvocation): void {
		this.toolInvocations.push(invocation);
		if (this.results.has(invocation.canonicalInvocationId)) {
			this.sendDuplicateResult(invocation.canonicalInvocationId);
			return;
		}

		if (this.scenario === "approval-restart") {
			this.pendingApprovals.set(invocation.canonicalInvocationId, invocation);
			return;
		}

		if (this.scenario === "sequential-tools") {
			this.pendingApprovals.set(invocation.canonicalInvocationId, invocation);
			return;
		}

		this.executeOnce(invocation.canonicalInvocationId);
	}

	private executeOnce(canonicalInvocationId: string): ToolResult {
		const existing = this.results.get(canonicalInvocationId);
		if (existing) {
			this.send({ type: "tool.result", invocationId: canonicalInvocationId, result: existing });
			return existing;
		}

		const invocation = this.pendingApprovals.get(canonicalInvocationId);
		if (!invocation && this.scenario !== "model-text-and-tool") {
			throw new Error(`Unknown canonical invocation ${canonicalInvocationId}`);
		}
		const result: ToolResult = {
			content: `executed:${canonicalInvocationId}`,
			details: { canonicalInvocationId, executionCount: 1 },
		};
		this.results.set(canonicalInvocationId, result);
		this.executedInvocationIds.push(canonicalInvocationId);
		this.pendingApprovals.delete(canonicalInvocationId);
		this.send({ type: "tool.result", invocationId: canonicalInvocationId, result });
		return result;
	}

	private send(frame: WorkerFrame): void {
		if (!this.sendFrame) throw new Error("FakePythonBroker is not attached to a worker");
		this.sendFrame(frame);
	}
}

type WorkerHandle = {
	child: ChildProcessWithoutNullStreams;
	send(frame: WorkerFrame): void;
	next(predicate: (frame: WorkerFrame) => boolean, timeoutMs?: number): Promise<WorkerFrame>;
	terminate(): Promise<void>;
	close(): Promise<void>;
};

const require = createRequire(import.meta.url);
const packageRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const workerPath = resolve(packageRoot, "src", "worker.ts");

export function launchPiWorker(onFrame: (frame: WorkerFrame) => void): WorkerHandle {
	const childEnv = { ...process.env };
	for (const key of [
		"PI_PROVIDER_API_KEY",
		"PROVIDER_API_KEY",
		"PROVIDER_SECRET",
		"OPENAI_API_KEY",
		"ANTHROPIC_API_KEY",
		"INFERENCE_INTERNAL_API_KEY",
	]) {
		delete childEnv[key];
	}

	const tsxLoader = pathToFileURL(require.resolve("tsx/esm")).href;
	const child = spawn(process.execPath, ["--import", tsxLoader, workerPath], {
		cwd: packageRoot,
		env: childEnv,
		stdio: ["pipe", "pipe", "pipe"],
		windowsHide: true,
	});

	const frames: WorkerFrame[] = [];
	const waiters: Array<{
		predicate: (frame: WorkerFrame) => boolean;
		resolve: (frame: WorkerFrame) => void;
		reject: (error: Error) => void;
		timer: NodeJS.Timeout;
	}> = [];
	let buffer = "";
	let stderrBuffer = "";
	child.stderr.setEncoding("utf8");
	child.stderr.on("data", (chunk: string) => {
		stderrBuffer += chunk;
	});
	child.stdout.setEncoding("utf8");
	child.stdout.on("data", (chunk: string) => {
		buffer += chunk;
		while (true) {
			const newline = buffer.indexOf("\n");
			if (newline < 0) break;
			const line = buffer.slice(0, newline).trim();
			buffer = buffer.slice(newline + 1);
			if (!line) continue;
			const frame = JSON.parse(line) as WorkerFrame;
			onFrame(frame);
			const waiterIndex = waiters.findIndex((waiter) => waiter.predicate(frame));
			if (waiterIndex >= 0) {
				const waiter = waiters.splice(waiterIndex, 1)[0];
				clearTimeout(waiter.timer);
				waiter.resolve(frame);
			} else {
				frames.push(frame);
			}
		}
	});

	return {
		child,
		send(frame) {
			child.stdin.write(`${JSON.stringify(frame)}\n`);
		},
		next(predicate, timeoutMs = 5000) {
			const queuedIndex = frames.findIndex(predicate);
			if (queuedIndex >= 0) {
				return Promise.resolve(frames.splice(queuedIndex, 1)[0]);
			}
			return new Promise<WorkerFrame>((resolvePromise, rejectPromise) => {
				const timer = setTimeout(() => {
					const index = waiters.findIndex((waiter) => waiter.timer === timer);
					if (index >= 0) waiters.splice(index, 1);
					rejectPromise(new Error(`Timed out waiting for worker frame after ${timeoutMs}ms. stderr=${stderrBuffer}`));
				}, timeoutMs);
				waiters.push({ predicate, resolve: resolvePromise, reject: rejectPromise, timer });
			});
		},
		terminate() {
			return new Promise<void>((resolvePromise) => {
				if (child.exitCode !== null || child.signalCode !== null) {
					resolvePromise();
					return;
				}
				child.once("exit", () => resolvePromise());
				child.kill();
			});
		},
		async close() {
			if (child.exitCode !== null || child.signalCode !== null) return;
			this.send({ type: "shutdown" });
			await new Promise<void>((resolvePromise) => child.once("exit", () => resolvePromise()));
		},
	};
}
