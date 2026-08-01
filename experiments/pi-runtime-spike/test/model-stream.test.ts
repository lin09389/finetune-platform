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

describe("Task 0 model broker stream", () => {
	it("drives Pi text and a canonical tool call without a provider secret in Node", async () => {
		const broker = new FakePythonBroker("model-text-and-tool");
		let worker: ReturnType<typeof launchPiWorker>;
		worker = launchPiWorker((frame: WorkerFrame) => broker.handleWorkerFrame(frame));
		workers.push(worker);
		broker.attach((frame) => worker.send(frame));

		const ready = await worker.next((frame) => frame.type === "ready");
		expect(ready.piPackage).toBe("@earendil-works/pi-agent-core");
		expect(ready.piPackageVersion).toBe("0.83.0");
		expect(ready.nodeProviderSecretPresent).toBe(false);
		expect(ready.toolExecution).toBe("sequential");

		worker.send({ type: "start_turn", prompt: "Use the broker tool." });
		const modelRequest = await worker.next((frame) => frame.type === "model.request");
		const modelRequestOptions = modelRequest.options as Record<string, unknown>;
		expect(modelRequestOptions.apiKeyPresent).toBe(false);
		expect(modelRequestOptions.nodeProviderSecretPresent).toBe(false);
		expect(JSON.stringify(modelRequest)).not.toContain(broker.providerSecret);

		const streamedText = await worker.next(
			(frame) => frame.type === "pi.event" && (frame.event as Record<string, unknown>).type === "message_update",
		);
		expect(JSON.stringify(streamedText)).toContain("from-python-broker");

		const invocation = await worker.next((frame) => frame.type === "tool.invoke");
		expect((invocation.invocation as Record<string, unknown>).canonicalInvocationId).toBe("invocation-echo");
		const complete = await worker.next((frame) => frame.type === "turn.complete");
		expect(JSON.stringify(complete)).toContain("tool-result-accepted");
		expect(broker.modelRequests).toHaveLength(2);
		expect(broker.toolInvocations.map((item) => item.toolName)).toEqual(["echo_tool"]);
		expect(broker.executedInvocationIds).toEqual(["invocation-echo"]);
	});
});
