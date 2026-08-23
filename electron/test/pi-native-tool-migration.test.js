'use strict';

// Phase D / D3 per-family migration parity tests. Each family section drives
// the REAL native factory definition (from dist/native-tool-definitions)
// through a fake in-process Python Gateway that speaks the exact
// agent.pi.runtime.v1 tool.invoke/tool.result frame protocol. The virtual
// Workspace paths never exist on the local disk, so any regression to local
// filesystem or process execution fails the assertions instead of passing.

const assert = require('node:assert/strict');
const { existsSync } = require('node:fs');
const test = require('node:test');

const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');
const { PlatformToolOperations } = require('../pi-runtime/dist/platform-tool-operations');
const { createNativeToolDefinitions } = require('../pi-runtime/dist/native-tool-definitions');

const NOW = '2026-08-22T00:00:00.000Z';
const VIRTUAL_ROOT = '/workspace';

function assertVirtualRootIsNotOnDisk() {
  assert.equal(existsSync(VIRTUAL_ROOT), false, 'the virtual Workspace root must not exist locally');
}

/**
 * Fake Python Gateway: one canonical handler per test. Handlers receive the
 * decoded invocation arguments and return either an output object, an
 * {error, message} rejection, or a {ref} managed-result fallback (answered
 * through workspace.read_result paging).
 */
function fakeGateway(handlers) {
  const invocations = [];
  const readResultPages = new Map();
  let sequence = 0;
  let operations = null;
  const respond = (invocation, result) => {
    setImmediate(() => {
      operations.handleFrame(decodeFrame(encodeFrame({
        schema_version: 'agent.pi.runtime.v1',
        frame_id: `gateway-frame-${++sequence}`,
        correlation_id: invocation.invocation_id,
        session_id: invocation.session_id,
        operation_id: invocation.operation_id,
        sequence,
        type: result.error ? 'tool.error' : 'tool.result',
        sent_at: NOW,
        payload: { result: { ...result, invocation_id: invocation.invocation_id, tool_call_id: invocation.tool_call_id, operation_id: invocation.operation_id, session_id: invocation.session_id, contract_kind: 'result', completed_at: NOW } },
      })));
    });
  };
  const gateway = {
    invocations,
    storeManagedResult(envelope) {
      const refId = `pi-result-${readResultPages.size + 1}`;
      const text = JSON.stringify(envelope);
      const chunks = [];
      for (let offset = 0; offset < text.length; offset += 32_000) {
        chunks.push(text.slice(offset, offset + 32_000));
      }
      readResultPages.set(refId, { chunks, text });
      return {
        ref_id: refId,
        artifact_kind: 'tool_output',
        byte_length: Buffer.byteLength(text, 'utf8'),
        content_type: 'application/json',
        digest_sha256: null,
      };
    },
    attach(ops) { operations = ops; },
    receive(frame) {
      if (frame.type !== 'tool.invoke') return;
      const invocation = frame.payload.invocation;
      invocations.push(invocation);
      if (invocation.canonical_tool_name === 'workspace.read_result') {
        const stored = readResultPages.get(invocation.arguments.ref_id);
        if (!stored) {
          respond(invocation, { status: 'error', error_code: 'result_gone', error_message: 'managed result missing', inline_text: null, output: null, result_ref: null });
          return;
        }
        const offset = invocation.arguments.offset || 0;
        const chunk = stored.text.slice(offset, offset + invocation.arguments.limit);
        respond(invocation, {
          status: 'success',
          inline_text: 'gateway output',
          output: { content: chunk, offset, next_offset: offset + chunk.length, total_bytes: stored.text.length, eof: offset + chunk.length >= stored.text.length },
          result_ref: null,
        });
        return;
      }
      const handler = handlers[invocation.canonical_tool_name];
      if (!handler) {
        respond(invocation, { status: 'error', error_code: 'handler_missing', error_message: 'no handler', inline_text: null, output: null, result_ref: null });
        return;
      }
      const outcome = handler(invocation.arguments, invocation);
      if (outcome && outcome.error) {
        respond(invocation, { status: 'error', error_code: outcome.error, error_message: outcome.message || 'gateway error', inline_text: null, output: null, result_ref: null });
        return;
      }
      if (outcome && outcome.managed) {
        const ref = gateway.storeManagedResult(outcome.managed);
        respond(invocation, { status: 'success', inline_text: `Large tool result stored as ${ref.ref_id}; use workspace.read_result.`, output: null, result_ref: ref });
        return;
      }
      respond(invocation, { status: 'success', inline_text: 'gateway output', output: outcome, result_ref: null });
    },
  };
  return gateway;
}

function nativeHarness({ canonicalTools, handlers }) {
  assertVirtualRootIsNotOnDisk();
  const gateway = fakeGateway(handlers);
  const operations = new PlatformToolOperations({
    sessionId: 'session-native',
    operationId: 'operation-native',
    turnId: 'turn-native',
    projection: {
      schemaVersion: 'platform.tool-projection.v1',
      tools: canonicalTools.map((name) => ({
        name,
        label: name,
        description: `${name} through the Canonical Tool Gateway`,
        parameters: { type: 'object', properties: {}, additionalProperties: false },
      })),
    },
    workspace: { workspaceId: 'workspace-native' },
    approval: { policyVersion: 'approval.v1' },
    sendFrame: (frame) => { setImmediate(() => gateway.receive(frame)); },
  });
  gateway.attach(operations);
  return {
    gateway,
    operations,
    async definitions() {
      return createNativeToolDefinitions({
        dispatch: {
          invoke: (canonicalName, args, signal, options) => operations.invokeGatewayTool(canonicalName, args, signal, options),
        },
        projectionTools: canonicalTools,
      });
    },
  };
}

function invokeOf(gateway, index = 0) {
  return gateway.invocations[index];
}

// --- read family -------------------------------------------------------------

test('native read family is migrated with the canonical Gateway name', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.read_file'],
    handlers: {
      'workspace.read_file': () => ({ content: 'one\n', line_count: 1 }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.read_file');
  assert.ok(definition, 'the read family must be migrated to a native definition');
  assert.equal(definition.name, 'read');
  const result = await definition.execute('call-1', { path: 'a.txt' });
  assert.match(result.content[0].text, /one/);
  // Invocation 0 is the native access probe (one-line read); invocation 1
  // is the content read the native truncation consumes.
  assert.equal(invokeOf(harness.gateway, 0).canonical_tool_name, 'workspace.read_file');
  assert.equal(invokeOf(harness.gateway, 0).tool_call_id, 'call-1');
  assert.equal(invokeOf(harness.gateway, 0).arguments.limit, 1);
  assert.equal(invokeOf(harness.gateway, 1).canonical_tool_name, 'workspace.read_file');
  assert.equal(invokeOf(harness.gateway, 1).tool_call_id, 'call-1');
  assert.equal(invokeOf(harness.gateway, 1).arguments.file_path, '/workspace/a.txt');
  assert.equal(invokeOf(harness.gateway, 1).arguments.offset, 0);
  assert.equal(invokeOf(harness.gateway, 1).arguments.limit, 100_000);
});

test('native read keeps native truncation and offset windowing over Gateway content', async () => {
  const lines = Array.from({ length: 3000 }, (_unused, index) => `MARKER_${index + 1}_END`);
  const harness = nativeHarness({
    canonicalTools: ['workspace.read_file'],
    handlers: {
      'workspace.read_file': (args) => {
        assert.equal(args.file_path, '/workspace/big.txt');
        const selected = lines.slice(args.offset, args.offset + args.limit);
        return { content: selected.join('\n'), line_count: selected.length };
      },
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.read_file');
  assert.ok(definition);

  const truncated = await definition.execute('call-1', { path: 'big.txt' });
  const text = truncated.content[0].text;
  assert.match(text, /MARKER_2000_END/);
  assert.doesNotMatch(text, /MARKER_2001_END/);
  assert.match(text, /Showing lines 1-2000 of 3000\. Use offset=2001 to continue\./);
  assert.equal(truncated.details.truncation.truncated, true);

  const windowed = await definition.execute('call-2', { path: 'big.txt', offset: 10, limit: 5 });
  const windowText = windowed.content[0].text;
  assert.match(windowText, /MARKER_10_END/);
  assert.match(windowText, /MARKER_14_END/);
  assert.doesNotMatch(windowText, /MARKER_15_END/);
  assert.match(windowText, /\[\d+ more lines in file\. Use offset=15 to continue\.\]/);
});

test('native read fails closed on path escapes and Gateway errors', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.read_file'],
    handlers: {
      'workspace.read_file': () => ({ error: 'handler_error', message: 'the file is unavailable' }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.read_file');
  assert.ok(definition);

  await assert.rejects(
    definition.execute('call-1', { path: '../outside.txt' }),
    /escapes the virtual Workspace/,
  );
  await assert.rejects(
    definition.execute('call-2', { path: 'C:/Windows/win.ini' }),
    /escapes the virtual Workspace/,
  );
  await assert.rejects(
    definition.execute('call-3', { path: 'missing.txt' }),
    (error) => {
      assert.match(error.message, /handler_error/);
      return true;
    },
  );
  // Escapes failed before any Gateway call; only the readable probe reached it.
  assert.equal(harness.gateway.invocations.length, 1);
  assert.equal(invokeOf(harness.gateway).arguments.file_path, '/workspace/missing.txt');
});

test('native read reassembles managed result refs through workspace.read_result paging', async () => {  const payload = Array.from({ length: 20_000 }, (_unused, index) => `PAGE_${index + 1}_END`).join('\n');
  const harness = nativeHarness({
    canonicalTools: ['workspace.read_file', 'workspace.read_result'],
    handlers: {
      'workspace.read_file': () => ({ managed: { content: payload, line_count: 20_000 } }),
    },
  });
  const gateway = harness.gateway;
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.read_file');
  assert.ok(definition);
  const result = await definition.execute('call-1', { path: 'large.txt', limit: 3 });
  assert.match(result.content[0].text, /PAGE_1_END/);
  assert.match(result.content[0].text, /PAGE_3_END/);
  assert.doesNotMatch(result.content[0].text, /PAGE_4_END/);
  const names = gateway.invocations.map((invocation) => invocation.canonical_tool_name);
  // access probe + content read, then every paging call through the managed
  // result reader.
  assert.equal(names[0], 'workspace.read_file');
  assert.equal(names[1], 'workspace.read_file');
  assert.ok(names.length > 2);
  assert.ok(names.slice(2).every((name) => name === 'workspace.read_result'));
  assert.ok(gateway.invocations.slice(2).every((invocation) => invocation.tool_call_id.startsWith('native-op-')));
});

test('native read surfaces unprojected tools fail closed', async () => {
  // The projection does not include workspace.read_file, so the dispatch
  // itself must fail closed before the Gateway ever sees an invocation.
  const harness = nativeHarness({
    canonicalTools: ['workspace.ls'],
    handlers: { 'workspace.ls': () => ({ entries: [] }) },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.read_file');
  if (!definition) return; // family not migrated yet: nothing to assert
  await assert.rejects(
    definition.execute('call-1', { path: 'a.txt' }),
    /tool_not_projected/,
  );
});

test('platform-internal reader paging works without projection and other tools stay gated', async () => {
  const payload = Array.from({ length: 500 }, (_unused, index) => `REF_${index + 1}_END`).join('\n');
  // Controlled projection WITHOUT workspace.read_result: the adapter's
  // reassembly is platform machinery and must not depend on the turn's
  // model-facing projection.
  const harness = nativeHarness({
    canonicalTools: ['workspace.read_file'],
    handlers: {
      'workspace.read_file': () => ({ managed: { content: payload, line_count: 500 } }),
    },
  });
  const gateway = harness.gateway;
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.read_file');
  assert.ok(definition);
  const result = await definition.execute('call-1', { path: 'large.txt', limit: 2 });
  assert.match(result.content[0].text, /REF_1_END/);
  assert.match(result.content[0].text, /REF_2_END/);
  assert.ok(gateway.invocations.some((invocation) => invocation.canonical_tool_name === 'workspace.read_result'));

  // The platformInternal flag can never widen the model-facing gate: a
  // non-reader tool stays unprojected and fails closed even when the flag is
  // (erroneously) passed.
  const denied = await harness.operations.invokeGatewayTool(
    'workspace.write_file',
    { file_path: '/workspace/x.txt', content: 'no' },
    undefined,
    { platformInternal: true },
  );
  assert.equal(denied.status, 'error');
  assert.equal(denied.code, 'tool_not_projected');
});

// --- ls family ---------------------------------------------------------------

test('native ls family is migrated with the canonical Gateway name', async () => {
  // glob matches are workspace-root-relative file paths; alpha.ts and
  // zeta.ts are files, so only Beta renders as a directory.
  const files = new Set(['src/alpha.ts', 'src/zeta.ts']);
  const harness = nativeHarness({
    canonicalTools: ['workspace.ls', 'workspace.glob'],
    handlers: {
      'workspace.ls': (args) => {
        if (args.path === '/workspace/src') return { entries: ['zeta.ts', 'Beta', 'alpha.ts'] };
        if (args.path === '/workspace/') return { entries: ['src'] };
        return { error: 'handler_error', message: 'not found' };
      },
      'workspace.glob': (args) => {
        // Probes ask whether <parent>/<pattern> is a file, root-relative.
        const trimmed = args.path.replace(/\/+$/, '').slice('/workspace/'.length);
        const prefix = trimmed === '' ? '' : `${trimmed}/`;
        return { matches: [...files].filter((match) => match === `${prefix}${args.pattern}`) };
      },
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.ls');
  assert.ok(definition, 'the ls family must be migrated to a native definition');
  assert.equal(definition.name, 'ls');
  const result = await definition.execute('call-1', { path: 'src' });
  const text = result.content[0].text;
  // Native sorting is case-insensitive alphabetical; the files-only glob
  // probe marks directories with '/' and files without.
  assert.match(text, /^Beta\/$/m);
  assert.match(text, /^alpha\.ts$/m);
  assert.match(text, /^zeta\.ts$/m);
  const invoked = harness.gateway.invocations.map((invocation) => invocation.canonical_tool_name);
  // exists + target stat (glob) + readdir + one stat per entry (glob).
  assert.deepEqual(invoked, [
    'workspace.ls',
    'workspace.glob',
    'workspace.ls',
    'workspace.glob',
    'workspace.glob',
    'workspace.glob',
  ]);
  assert.ok(harness.gateway.invocations.every((invocation) => invocation.tool_call_id === 'call-1'));
});

test('native ls fails closed on escapes and missing paths', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.ls', 'workspace.glob'],
    handlers: {
      'workspace.ls': () => ({ error: 'handler_error', message: 'not found' }),
      'workspace.glob': () => ({ matches: [] }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.ls');
  assert.ok(definition);
  await assert.rejects(definition.execute('call-1', { path: '../outside' }), /escapes the virtual Workspace/);
  await assert.rejects(definition.execute('call-2', { path: 'missing' }), /Path not found/);
});

// --- find family -------------------------------------------------------------

test('native find family is migrated with the canonical Gateway name', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.glob', 'workspace.ls'],
    handlers: {
      'workspace.glob': (args) => {
        assert.equal(args.path, '/workspace/');
        return {
          matches: [
            'src/one.ts',
            'node_modules/pkg/evil.ts',
            '.git/config',
            'src/deep/two.ts',
          ],
        };
      },
      'workspace.ls': () => ({ entries: ['src'] }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.glob');
  assert.ok(definition, 'the find family must be migrated to a native definition');
  assert.equal(definition.name, 'find');
  const result = await definition.execute('call-1', { pattern: '**/*.ts' });
  const text = result.content[0].text;
  assert.match(text, /src\/one\.ts/);
  assert.match(text, /src\/deep\/two\.ts/);
  assert.doesNotMatch(text, /node_modules/);
  assert.doesNotMatch(text, /\.git/);
  const invoked = harness.gateway.invocations.map((invocation) => invocation.canonical_tool_name);
  assert.deepEqual(invoked, ['workspace.ls', 'workspace.glob']);
  assert.ok(harness.gateway.invocations.every((invocation) => invocation.tool_call_id === 'call-1'));
});

test('native find honors limits and fails closed on escapes', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.glob', 'workspace.ls'],
    handlers: {
      'workspace.glob': () => ({ matches: ['a.ts', 'b.ts', 'c.ts', 'd.ts'] }),
      'workspace.ls': () => ({ entries: [] }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.glob');
  assert.ok(definition);
  const limited = await definition.execute('call-1', { pattern: '*.ts', limit: 3 });
  assert.match(limited.content[0].text, /a\.ts/);
  assert.match(limited.content[0].text, /c\.ts/);
  assert.doesNotMatch(limited.content[0].text, /d\.ts/);
  assert.equal(limited.details.resultLimitReached, 3);
  await assert.rejects(definition.execute('call-2', { pattern: '*', path: '../outside' }), /escapes the virtual Workspace/);
});

// --- write family ------------------------------------------------------------

test('native write family is migrated with the canonical Gateway name', async () => {
  const writes = [];
  const harness = nativeHarness({
    canonicalTools: ['workspace.write_file'],
    handlers: {
      'workspace.write_file': (args) => {
        writes.push(args);
        return { bytes_written: Buffer.byteLength(args.content, 'utf8'), path: args.file_path };
      },
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.write_file');
  assert.ok(definition, 'the write family must be migrated to a native definition');
  assert.equal(definition.name, 'write');
  const result = await definition.execute('call-1', {
    path: 'deep/dir/new.txt',
    content: 'written through the gateway\n',
  });
  // Parent creation is owned by the Gateway write handler; the mkdir seam
  // only validates the virtual path (no extra invocation).
  assert.equal(harness.gateway.invocations.length, 1);
  assert.equal(harness.gateway.invocations[0].canonical_tool_name, 'workspace.write_file');
  assert.equal(harness.gateway.invocations[0].tool_call_id, 'call-1');
  assert.deepEqual(writes, [{
    file_path: '/workspace/deep/dir/new.txt',
    content: 'written through the gateway\n',
  }]);
  assert.match(result.content[0].text, /deep\/dir\/new\.txt/);
});

test('native tool-call identity stays isolated across queued executions', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.write_file'],
    handlers: {
      'workspace.write_file': (args) => ({ file_path: args.file_path }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.write_file');
  assert.ok(definition);
  await Promise.all([
    definition.execute('call-a', { path: 'a.txt', content: 'a' }),
    definition.execute('call-b', { path: 'b.txt', content: 'b' }),
  ]);
  assert.deepEqual(
    harness.gateway.invocations.map((invocation) => invocation.tool_call_id),
    ['call-a', 'call-b'],
  );
});

test('native write preserves approval errors and fails closed on escapes', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.write_file'],
    handlers: {
      'workspace.write_file': () => ({ error: 'approval_required', message: 'approval is required by the Python Gateway' }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.write_file');
  assert.ok(definition);
  await assert.rejects(
    definition.execute('call-1', { path: 'a.txt', content: 'x' }),
    (error) => {
      assert.match(error.message, /approval_required/);
      return true;
    },
  );
  await assert.rejects(
    definition.execute('call-2', { path: '../escape.txt', content: 'x' }),
    /escapes the virtual Workspace/,
  );
  // The escape never reached the Gateway.
  assert.equal(harness.gateway.invocations.length, 1);
});

// --- edit family ------------------------------------------------------------

test('native edit family preserves the model tool call through Gateway whole-file mutation', async () => {
  const writes = [];
  const original = 'L1\nL2\nL3\nL4\n';
  const harness = nativeHarness({
    // The native edit definition is model-facing as workspace.edit_file, but
    // its operations seam reads through the projected reader and commits the
    // SDK-computed complete file through workspace.write_file.
    canonicalTools: ['workspace.edit_file', 'workspace.read_file', 'workspace.write_file'],
    handlers: {
      'workspace.read_file': () => ({ content: original, line_count: 4 }),
      'workspace.write_file': (args) => {
        writes.push(args);
        return { bytes_written: Buffer.byteLength(args.content, 'utf8'), path: args.file_path };
      },
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.edit_file');
  assert.ok(definition, 'the edit family must be migrated to a native definition');
  assert.equal(definition.name, 'edit');

  const result = await definition.execute('edit-call-1', {
    path: 'src/file.txt',
    edits: [
      { oldText: 'L2', newText: 'L2-EDITED' },
      { oldText: 'L4', newText: 'L4-EDITED' },
    ],
  });
  assert.equal(writes.length, 1, 'edit must commit one complete file through workspace.write_file');
  assert.deepEqual(writes[0], {
    file_path: '/workspace/src/file.txt',
    content: 'L1\nL2-EDITED\nL3\nL4-EDITED\n',
  });
  assert.equal(typeof result.details.diff, 'string');
  assert.ok(result.details.diff.length > 0);
  assert.match(result.details.patch, /-L2/);
  assert.match(result.details.patch, /\+L2-EDITED/);
  assert.equal(result.details.firstChangedLine, 2);
  assert.ok(harness.gateway.invocations.length >= 3, 'edit must probe, read, and write via the Gateway');
  assert.ok(harness.gateway.invocations.every((invocation) => invocation.tool_call_id === 'edit-call-1'));
  assert.deepEqual(
    harness.gateway.invocations.map((invocation) => invocation.canonical_tool_name),
    ['workspace.read_file', 'workspace.read_file', 'workspace.write_file'],
  );

  const countBeforeEscape = harness.gateway.invocations.length;
  await assert.rejects(
    definition.execute('edit-call-escape', {
      path: '../outside.txt',
      edits: [{ oldText: 'L1', newText: 'nope' }],
    }),
    /escapes the virtual Workspace/,
  );
  assert.equal(harness.gateway.invocations.length, countBeforeEscape, 'path escape must fail before Gateway I/O');

  const countBeforeNoMatch = harness.gateway.invocations.length;
  await assert.rejects(
    definition.execute('edit-call-no-match', {
      path: 'src/file.txt',
      edits: [{ oldText: 'NOT-PRESENT', newText: 'nope' }],
    }),
    Error,
  );
  assert.equal(writes.length, 1, 'no-match must not write a file');
  assert.equal(harness.gateway.invocations.length, countBeforeNoMatch + 2);
  assert.ok(harness.gateway.invocations.slice(countBeforeNoMatch).every((invocation) => invocation.tool_call_id === 'edit-call-no-match'));
});

test('native edit preserves Gateway approval and abort failures without local effects', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.edit_file', 'workspace.read_file', 'workspace.write_file'],
    handlers: {
      'workspace.read_file': () => ({ content: 'before\n', line_count: 1 }),
      'workspace.write_file': () => ({ error: 'approval_required', message: 'approval is required by the Python Gateway' }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.edit_file');
  assert.ok(definition);
  await assert.rejects(
    definition.execute('edit-call-approval', {
      path: 'approval.txt',
      edits: [{ oldText: 'before', newText: 'after' }],
    }),
    /approval_required/,
  );
  const beforeAbort = harness.gateway.invocations.length;
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(
    definition.execute('edit-call-abort', {
      path: 'aborted.txt',
      edits: [{ oldText: 'before', newText: 'after' }],
    }, controller.signal),
    /abort/i,
  );
  assert.equal(harness.gateway.invocations.length, beforeAbort, 'pre-aborted edit must not invoke the Gateway');
  assert.ok(harness.gateway.invocations.every((invocation) => invocation.tool_call_id === 'edit-call-approval'));
});

// --- bash family ------------------------------------------------------------

test('native bash family delegates bounded execution to Python Gateway with no session env', async () => {
  const calls = [];
  const harness = nativeHarness({
    canonicalTools: ['workspace.execute'],
    handlers: {
      'workspace.execute': (args, invocation) => {
        calls.push({ args, invocation });
        return { output: 'gateway execution\n', exit_code: 0 };
      },
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.execute');
  assert.ok(definition, 'the bash family must be migrated to a native definition');
  assert.equal(definition.name, 'bash');
  assert.equal(definition.promptGuidelines, undefined, 'session environment must stay hidden');

  const first = await definition.execute('bash-call-1', { command: 'echo through gateway', timeout: 0.25 });
  const second = await definition.execute('bash-call-2', { command: 'echo clamped', timeout: 9_999 });
  assert.match(first.content[0].text, /gateway execution/);
  assert.match(second.content[0].text, /gateway execution/);
  assert.deepEqual(calls.map(({ args }) => args), [
    { command: 'echo through gateway', timeout: 1 },
    { command: 'echo clamped', timeout: 3_600 },
  ]);
  assert.ok(calls.every(({ invocation }) => invocation.tool_call_id === 'bash-call-1' || invocation.tool_call_id === 'bash-call-2'));
  assert.ok(calls.every(({ args }) => !Object.hasOwn(args, 'env') && !Object.hasOwn(args, 'cwd')));
  assert.equal(harness.gateway.invocations.length, 2);
  assert.equal(harness.gateway.invocations[0].canonical_tool_name, 'workspace.execute');
  assert.equal(harness.gateway.invocations[1].canonical_tool_name, 'workspace.execute');
});

test('native bash pre-bounds output before the SDK accumulator without host temp paths', async () => {
  // Stay below the v1 inline frame bound while exceeding the native 50 KiB
  // pre-bound budget; a real oversized Gateway response would use result_ref.
  const largeOutput = Array.from({ length: 1_200 }, (_unused, index) => `gateway-line-${index}-${'x'.repeat(32)}`).join('\n');
  const harness = nativeHarness({
    canonicalTools: ['workspace.execute'],
    handlers: {
      'workspace.execute': () => ({ output: largeOutput, exit_code: 0 }),
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.execute');
  assert.ok(definition);
  const result = await definition.execute('bash-call-large', { command: 'produce output' });
  const text = result.content[0].text;
  assert.match(text, /pi-bash: gateway output pre-bounded/);
  assert.match(text, /gateway-line-1199/);
  assert.doesNotMatch(text, /Full output:/);
  assert.doesNotMatch(text, /[A-Za-z]:\\|\/tmp\/|\/var\/tmp\//);
  assert.equal(result.details, undefined, 'the SDK accumulator must not create a local truncation artifact');
  assert.equal(harness.gateway.invocations[0].tool_call_id, 'bash-call-large');
});

test('native bash preserves Gateway approval and nonzero failures, and aborts before execution', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.execute'],
    handlers: {
      'workspace.execute': (args) => {
        if (args.command === 'approval') return { error: 'approval_required', message: 'approval is required by the Python Gateway' };
        if (args.command === 'failure') return { output: 'partial failure output\n', exit_code: 7 };
        return { output: 'unexpected', exit_code: 0 };
      },
    },
  });
  const definitions = await harness.definitions();
  const definition = definitions.get('workspace.execute');
  assert.ok(definition);
  await assert.rejects(
    definition.execute('bash-call-approval', { command: 'approval' }),
    /approval_required/,
  );
  await assert.rejects(
    definition.execute('bash-call-failure', { command: 'failure' }),
    (error) => {
      assert.match(error.message, /partial failure output/);
      assert.match(error.message, /Command exited with code 7/);
      return true;
    },
  );
  const beforeAbort = harness.gateway.invocations.length;
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(
    definition.execute('bash-call-abort', { command: 'must-not-run' }, controller.signal),
    /Command aborted/,
  );
  assert.equal(harness.gateway.invocations.length, beforeAbort, 'pre-aborted bash must not execute through the Gateway');
  assert.deepEqual(
    harness.gateway.invocations.map((invocation) => invocation.tool_call_id),
    ['bash-call-approval', 'bash-call-failure'],
  );
});

test('workspace.grep remains projection-driven and is never emitted by the native adapter', async () => {
  const harness = nativeHarness({
    canonicalTools: ['workspace.grep'],
    handlers: {
      'workspace.grep': () => ({ matches: [], count: 0 }),
    },
  });
  const nativeDefinitions = await harness.definitions();
  assert.equal(nativeDefinitions.get('workspace.grep'), undefined);
  assert.deepEqual(
    harness.operations.getToolDefinitions().map((definition) => definition.name),
    ['workspace.grep'],
    'the canonical grep definition must remain projection-driven',
  );
});
