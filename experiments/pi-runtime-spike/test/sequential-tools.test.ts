import { afterEach, describe, expect, it } from "vitest";
import {
	FakePythonBroker,
	launchPiWorker,
	type WorkerFrame,
} from "../src/fake-python-broker.ts";

const workers: Array<{ close(): Promise<void> }> = [];

afterEach(async () => {
	while (workers.length > 0) await workers.pop()!.close();
});

describe("Task 0 sequential tool execution", () => {
	it("keeps two calls ordered and ignores duplicate result frames", async () => {
		const broker = new FakePythonBroker("sequential-tools");
		let worker: ReturnType<typeof launchPiWorker>;
		worker = launchPiWorker((frame: WorkerFrame) => broker.handleWorkerFrame(frame));
		workers.push(worker);
		broker.attach((frame) => worker.send(frame));
		await worker.next((frame) => frame.type === "ready");

		worker.send({ type: "start_turn", prompt: "Run both tools in order." });
		await worker.next((frame) => frame.type === "model.request");
		const first = await worker.next((frame) => frame.type === "tool.invoke");
		expect((first.invocation as Record<string, unknown>).toolName).toBe("first_tool");
		await expect(worker.next((frame) => frame.type === "tool.invoke", 250)).rejects.toThrow("Timed out");

		broker.settle("invocation-first");
		broker.sendDuplicateResult("invocation-first");
		const second = await worker.next((frame) => frame.type === "tool.invoke");
		expect((second.invocation as Record<string, unknown>).toolName).toBe("second_tool");
		expect(broker.toolInvocations.map((item) => item.toolName)).toEqual(["first_tool", "second_tool"]);

		broker.settle("invocation-second");
		broker.sendDuplicateResult("invocation-second");
		await worker.next((frame) => frame.type === "turn.complete");

		expect(broker.executedInvocationIds).toEqual(["invocation-first", "invocation-second"]);
		expect(broker.duplicateResultFrames).toEqual(["invocation-first", "invocation-second"]);
		expect(broker.modelRequests).toHaveLength(2);
	});
});
