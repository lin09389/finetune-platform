import { afterEach, describe, expect, it } from "vitest";
import {
	FakePythonBroker,
	launchPiWorker,
	type WorkerFrame,
} from "../src/fake-python-broker.ts";

const workers: Array<{ terminate(): Promise<void> }> = [];

afterEach(async () => {
	while (workers.length > 0) await workers.pop()!.terminate();
});

describe("Task 0 durable canonical invocation", () => {
	it("approves the same invocation after Node restart exactly once without model regeneration", async () => {
		const broker = new FakePythonBroker("approval-restart");
		let worker: ReturnType<typeof launchPiWorker>;
		worker = launchPiWorker((frame: WorkerFrame) => broker.handleWorkerFrame(frame));
		workers.push(worker);
		broker.attach((frame) => worker.send(frame));
		await worker.next((frame) => frame.type === "ready");

		worker.send({ type: "start_turn", prompt: "Ask before executing." });
		await worker.next((frame) => frame.type === "model.request");
		const invocationFrame = await worker.next((frame) => frame.type === "tool.invoke");
		const invocation = invocationFrame.invocation as Record<string, unknown>;
		const firstRequest = broker.modelRequests[0];
		const persistedAssistantMessage = broker.persistedAssistantMessage;
		expect(invocation.canonicalInvocationId).toBe("invocation-approval");
		expect(invocation.idempotencyKey).toBe("pi:invocation-approval");
		expect(firstRequest).toBeDefined();
		expect(persistedAssistantMessage).toBeDefined();
		expect(broker.executedInvocationIds).toEqual([]);

		await worker.terminate();

		worker = launchPiWorker((frame: WorkerFrame) => broker.handleWorkerFrame(frame));
		workers.push(worker);
		broker.attach((frame) => worker.send(frame));
		await worker.next((frame) => frame.type === "ready");
		worker.send({
			type: "restore_invocation",
			invocation,
			context: {
				systemPrompt: firstRequest.context.systemPrompt,
				messages: [
					...(firstRequest.context.messages as unknown[]),
					persistedAssistantMessage,
				],
			},
		});
		const restored = await worker.next((frame) => frame.type === "canonical_invocation.restored");
		expect(restored.canonicalInvocationId).toBe("invocation-approval");
		expect(restored.contextMessageRoles).toEqual(["user", "assistant"]);
		expect(restored.modelRegenerationRequested).toBe(false);

		broker.approve("invocation-approval");
		broker.approve("invocation-approval");
		expect(broker.executedInvocationIds).toEqual(["invocation-approval"]);

		const applied = await worker.next((frame) => frame.type === "canonical_invocation.applied");
		expect(applied.toolCallId).toBe(invocation.toolCallId);
		expect(applied.continuation).toBe("Agent.continue");
		const resumedRequest = await worker.next((frame) => frame.type === "model.request");
		const resumedMessages = resumedRequest.context.messages as Array<Record<string, any>>;
		const assistantToolCalls = resumedMessages.flatMap((message) =>
			message.role === "assistant" ? message.content.filter((block: any) => block.type === "toolCall") : [],
		);
		const toolResults = resumedMessages.filter((message) => message.role === "toolResult");
		expect(assistantToolCalls).toHaveLength(1);
		expect(assistantToolCalls[0].id).toBe(invocation.toolCallId);
		expect(toolResults).toHaveLength(1);
		expect(toolResults[0].toolCallId).toBe(invocation.toolCallId);
		expect(toolResults[0].toolName).toBe("approval_tool");
		expect(broker.toolInvocations).toHaveLength(1);
		expect(broker.modelRequests).toHaveLength(2);

		const complete = await worker.next((frame) => frame.type === "turn.complete");
		expect(JSON.stringify(complete.messages)).toContain("tool-result-accepted");
	});
});
