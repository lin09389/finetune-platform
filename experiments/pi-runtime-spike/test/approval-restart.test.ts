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
		expect(invocation.canonicalInvocationId).toBe("invocation-approval");
		expect(invocation.idempotencyKey).toBe("pi:invocation-approval");
		expect(broker.executedInvocationIds).toEqual([]);

		await worker.terminate();
		const modelRequestsBeforeRestart = broker.modelRequests.length;

		worker = launchPiWorker((frame: WorkerFrame) => broker.handleWorkerFrame(frame));
		workers.push(worker);
		await worker.next((frame) => frame.type === "ready");
		worker.send({ type: "restore_invocation", invocation });
		const restored = await worker.next((frame) => frame.type === "canonical_invocation.restored");
		expect(restored.canonicalInvocationId).toBe("invocation-approval");
		expect(restored.modelRegenerationRequested).toBe(false);

		broker.approve("invocation-approval");
		broker.approve("invocation-approval");
		expect(broker.executedInvocationIds).toEqual(["invocation-approval"]);
		expect(broker.modelRequests).toHaveLength(modelRequestsBeforeRestart);
		await expect(worker.next((frame) => frame.type === "model.request", 250)).rejects.toThrow("Timed out");
	});
});
