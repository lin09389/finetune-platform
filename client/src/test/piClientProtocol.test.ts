import { describe, expect, it } from 'vitest';
import golden from '../../../server/agent_runtime/fixtures/agent.client.v2.golden.json';
import {
  MAX_PI_CLIENT_FRAME_BYTES,
  PI_CLIENT_COMMAND_KINDS,
  decodePiClientFrame,
  encodePiClientFrame,
  type PiClientFrame,
} from '../agent/protocol/piClientProtocol';

describe('agent.client.v2 shared contract', () => {
  it('accepts and normalizes every shared valid frame', () => {
    expect(new Set(golden.commands)).toEqual(new Set(PI_CLIENT_COMMAND_KINDS));
    for (const testCase of golden.valid) {
      const decoded = decodePiClientFrame(JSON.stringify(testCase.frame));
      expect(JSON.parse(encodePiClientFrame(decoded))).toEqual(testCase.frame);
    }
  });

  it('rejects every shared invalid frame', () => {
    for (const testCase of golden.invalid) {
      if ('raw' in testCase) {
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

  it('fails closed on unknown command fields, unsafe numbers, credentials, and paths', () => {
    const frame = structuredClone(golden.valid[4]!.frame) as unknown as PiClientFrame;
    const payload = frame.payload as Record<string, unknown>;
    const data = payload.data as Record<string, unknown>;
    data.future_field = true;
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
    delete data.future_field;
    data.content = 'C:/Users/private/.env';
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
    data.content = 'inspect';
    data.runtime_token = 'private';
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
    delete data.runtime_token;
    data.count = Number.MAX_SAFE_INTEGER + 1;
    expect(() => decodePiClientFrame(JSON.stringify(frame))).toThrow();
  });
});
