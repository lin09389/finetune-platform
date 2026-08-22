import { describe, expect, it } from 'vitest';
import golden from '../../../server/agent_runtime/fixtures/agent.client.v2.golden.json';
import * as piClientProtocol from '../agent/protocol/piClientProtocol';
import {
  MAX_PI_CLIENT_FRAME_BYTES,
  PI_CLIENT_COMMAND_KINDS,
  decodePiClientFrame,
  encodePiClientFrame,
  type PiClientFrame,
} from '../agent/protocol/piClientProtocol';

describe('agent.client.v2 shared contract', () => {
  it('decodes exact versioned coding-workbench event payloads', () => {
    const decoder = (piClientProtocol as Record<string, unknown>).decodeCodingWorkbenchEvent;
    expect(decoder).toBeTypeOf('function');

    expect(
      (decoder as (eventType: string, payload: unknown) => unknown)(
        'conversation.assistant.delta.v1',
        {
          message_id: 'message-1',
          turn_id: 'turn-1',
          chunk_index: 0,
          text: 'Visible answer',
          completed: false,
        },
      ),
    ).toEqual({
      type: 'conversation.assistant.delta.v1',
      payload: {
        message_id: 'message-1',
        turn_id: 'turn-1',
        chunk_index: 0,
        text: 'Visible answer',
        completed: false,
      },
    });

    expect(() =>
      (decoder as (eventType: string, payload: unknown) => unknown)(
        'conversation.assistant.delta.v1',
        {
          message_id: 'message-1',
          turn_id: 'turn-1',
          chunk_index: 0,
          text: 'Visible answer',
          completed: false,
          reasoning: 'must never cross the public boundary',
        },
      ),
    ).toThrow();
    expect(() =>
      (decoder as (eventType: string, payload: unknown) => unknown)(
        'workflow.plan.updated.v1',
        {
          plan_id: 'plan-too-large',
          steps: Array.from({ length: 13 }, (_, index) => ({
            step_id: `step-${index}`, text: 'Bounded', status: 'pending',
          })),
        },
      ),
    ).toThrow();
  });

  it('accepts and normalizes every shared valid frame', () => {
    expect(new Set(golden.commands)).toEqual(new Set(PI_CLIENT_COMMAND_KINDS));
    const commandCases = golden.valid
      .filter((testCase) => testCase.frame.type === 'client.command')
      .map((testCase) => (testCase.frame.payload as { kind: string }).kind);
    expect(new Set(commandCases)).toEqual(new Set(PI_CLIENT_COMMAND_KINDS));
    for (const testCase of golden.valid) {
      const decoded = decodePiClientFrame(JSON.stringify(testCase.frame));
      expect(JSON.parse(encodePiClientFrame(decoded))).toEqual(testCase.frame);
    }
  });

  it('rejects every shared invalid frame', () => {
    for (const testCase of golden.invalid) {
      if ('raw' in testCase && typeof testCase.raw === 'string') {
        expect(() => decodePiClientFrame(testCase.raw)).toThrow();
        continue;
      }
      const frame = structuredClone(golden.valid[0]!.frame) as unknown as Record<string, unknown>;
      Object.assign(frame, testCase.mutate ?? {});
      Object.assign(frame.payload as Record<string, unknown>, testCase.mutate_payload ?? {});
      expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
    }
  });

  it('rejects invalid UTF-8 and the byte limit before parsing', () => {
    expect(() => decodePiClientFrame(new Uint8Array([0xff]))).toThrow();
    expect(() => decodePiClientFrame(new Uint8Array(MAX_PI_CLIENT_FRAME_BYTES + 1))).toThrow();
  });

  it('allows normal auth/path discussion but rejects structural secret fields', () => {
    const frame = structuredClone(golden.valid[4]!.frame) as unknown as PiClientFrame;
    const payload = frame.payload as Record<string, unknown>;
    const data = payload.data as Record<string, unknown>;
    data.future_field = true;
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
    delete data.future_field;
    data.content = 'Explain Authorization: Bearer authentication and C:/Users/example/project paths';
    expect(() => decodePiClientFrame(JSON.stringify(frame))).not.toThrow();
    data.runtime_token = 'private';
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
    delete data.runtime_token;
    data.count = Number.MAX_SAFE_INTEGER + 1;
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
  });

  it('applies the public event message limit in UTF-8 bytes', () => {
    const event = structuredClone(golden.valid.find((testCase) => testCase.name === 'event_batch')!.frame);
    ((event.payload as { events: Array<{ message: string }> }).events[0]!).message = '界'.repeat(3_334);
    expect(() => decodePiClientFrame(JSON.stringify(event))).toThrow();
  });

  it('enforces the exact versioned Workbench projection contract', () => {
    const snapshot = structuredClone(golden.valid.find((testCase) => testCase.name === 'snapshot')!.frame);
    const state = (snapshot.payload as { state: Record<string, unknown> }).state;
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).not.toThrow();
    state.unknown = true;
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).toThrow();
    delete state.unknown;
    state.runtime_token = 'private';
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).toThrow();
    delete state.runtime_token;
    (snapshot.payload as Record<string, unknown>).projection_schema_version = 'agent.pi.workbench.projection.v1';
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).toThrow();
    (snapshot.payload as Record<string, unknown>).projection_schema_version = 'agent.pi.workbench.projection.v2';
    ((state.timeline as Record<string, unknown>).cursor) = 1;
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).toThrow();
  });

  it('requires strict bounded public payloads on authoritative timeline items', () => {
    const snapshot = structuredClone(golden.valid.find((testCase) => testCase.name === 'snapshot')!.frame);
    const timeline = ((snapshot.payload as { state: { timeline: Record<string, unknown> } }).state.timeline);
    timeline.items = [{
      sequence: 6,
      event_type: 'diff.updated',
      message: 'Diff ready',
      payload: { diff: { relative_path: 'src/main.ts', additions: 2 } },
      payload_digest: 'f'.repeat(64),
      projection_sequence: 6,
    }];
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).not.toThrow();
    delete (timeline.items as Array<Record<string, unknown>>)[0]!.payload;
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).toThrow();
    (timeline.items as Array<Record<string, unknown>>)[0]!.payload = { runtime_token: 'private' };
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).toThrow();
    (timeline.items as Array<Record<string, unknown>>)[0]!.payload = { diff: '界'.repeat(16_385) };
    expect(() => decodePiClientFrame(JSON.stringify(snapshot))).toThrow();
  });

  it.each([
    ['receipt', 'error_code'],
    ['terminal', 'reason_code'],
  ] as const)('applies UTF-8 byte limits to %s status codes', (caseName, field) => {
    const frame = structuredClone(golden.valid.find((testCase) => testCase.name === caseName)!.frame);
    (frame.payload as Record<string, unknown>)[field] = '界'.repeat(34);
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
  });
});
