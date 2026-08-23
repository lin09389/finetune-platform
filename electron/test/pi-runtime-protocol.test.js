const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const repoRoot = path.resolve(__dirname, '..', '..');
const protocolTs = path.join(repoRoot, 'electron', 'pi-runtime', 'protocol.ts');
const goldenPath = path.join(repoRoot, 'server', 'agent_runtime', 'fixtures', 'agent.pi.runtime.v1.golden.json');
const configuredNodeModulesRoot = process.env.PI_RUNTIME_NODE_MODULES;
const nodeModulesCandidates = configuredNodeModulesRoot
  ? [configuredNodeModulesRoot]
  : [path.join(repoRoot, 'node_modules'), path.join(repoRoot, 'client', 'node_modules')];
const nodeModulesRoot = nodeModulesCandidates.find((root) => fs.existsSync(path.join(root, 'typescript', 'lib', 'tsc.js')))
  || nodeModulesCandidates[0];
const tscJs = path.join(nodeModulesRoot, 'typescript', 'lib', 'tsc.js');

function jsonPathParts(pathText) {
  const parts = [];
  let token = '';
  for (let index = 0; index < pathText.length; index += 1) {
    const char = pathText[index];
    if (char === '.') {
      if (token) {
        parts.push(token);
        token = '';
      }
    } else if (char === '[') {
      if (token) {
        parts.push(token);
        token = '';
      }
      const end = pathText.indexOf(']', index);
      parts.push(Number(pathText.slice(index + 1, end)));
      index = end;
    } else {
      token += char;
    }
  }
  if (token) {
    parts.push(token);
  }
  return parts;
}

function setJsonPath(root, pathText, value) {
  const parts = jsonPathParts(pathText);
  let cursor = root;
  for (const part of parts.slice(0, -1)) {
    cursor = cursor[part];
  }
  cursor[parts.at(-1)] = value;
}

function getJsonPath(root, pathText) {
  let cursor = root;
  for (const part of jsonPathParts(pathText)) {
    cursor = cursor[part];
  }
  return cursor;
}

function compileProtocolModule() {
  assert.ok(fs.existsSync(tscJs), `TypeScript compiler missing at ${tscJs}`);
  assert.ok(fs.existsSync(protocolTs), `protocol.ts missing at ${protocolTs}`);
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'pi-runtime-protocol-'));
  const srcDir = path.join(tempRoot, 'src');
  const outDir = path.join(tempRoot, 'out');
  fs.mkdirSync(srcDir, { recursive: true });
  fs.copyFileSync(protocolTs, path.join(srcDir, 'protocol.ts'));
  // protocol.ts imports the frozen native-name golden from a zero-import
  // leaf module; the parity compile needs it next to the protocol source.
  fs.copyFileSync(
    path.join(path.dirname(protocolTs), 'native-tool-names.ts'),
    path.join(srcDir, 'native-tool-names.ts'),
  );
  const tsconfigPath = path.join(tempRoot, 'tsconfig.json');
  const typeRoots = path.join(nodeModulesRoot, '@types');
  fs.writeFileSync(
    tsconfigPath,
    JSON.stringify(
      {
        compilerOptions: {
          target: 'ES2020',
          module: 'CommonJS',
          moduleResolution: 'node',
          strict: true,
          esModuleInterop: true,
          skipLibCheck: true,
          rootDir: 'src',
          outDir: 'out',
          types: ['node'],
          typeRoots: [typeRoots],
        },
        include: ['src/protocol.ts'],
      },
      null,
      2,
    ),
  );
  const compiled = spawnSync(process.execPath, [tscJs, '-p', tsconfigPath], {
    cwd: tempRoot,
    encoding: 'utf8',
  });
  if (compiled.status !== 0) {
    fs.rmSync(tempRoot, { recursive: true, force: true });
    assert.fail(`tsc failed:\n${compiled.stdout}\n${compiled.stderr}`);
  }
  const modulePath = path.join(outDir, 'protocol.js');
  assert.ok(fs.existsSync(modulePath), 'compiled protocol.js missing');
  return { tempRoot, protocol: require(modulePath) };
}

test('TypeScript agent.pi.runtime.v1 decoder executes with Python golden parity', () => {
  const { tempRoot, protocol } = compileProtocolModule();
  try {
    const golden = JSON.parse(fs.readFileSync(goldenPath, 'utf8'));
    assert.equal(protocol.SCHEMA_VERSION, golden.schema_version);
    assert.equal(protocol.SCHEMA_VERSION, 'agent.pi.runtime.v1');
    assert.deepEqual([...protocol.FRAME_TYPES].sort(), [...golden.frame_types].sort());
    assert.equal(protocol.FRAME_TYPES.length, 32);
    assert.equal(golden.accepted_frames.length, 32);
    assert.equal(protocol.MAX_CONTROL_FRAME_BYTES, 1_048_576);

    const acceptedTypes = new Set(golden.accepted_frames.map((frame) => frame.type));
    assert.deepEqual([...acceptedTypes].sort(), [...golden.frame_types].sort());

    for (const frame of golden.accepted_frames) {
      const raw = Buffer.from(JSON.stringify(frame), 'utf8');
      const decoded = protocol.decodeFrame(raw);
      assert.equal(decoded.type, frame.type);
      assert.equal(decoded.schema_version, protocol.SCHEMA_VERSION);
      const encoded = protocol.encodeFrame(decoded);
      const roundTrip = protocol.decodeFrame(encoded);
      assert.equal(roundTrip.type, frame.type);
      assert.equal(roundTrip.sequence, frame.sequence);
      // encodeFrame must reject incomplete objects instead of trusting callers.
      assert.throws(() => protocol.encodeFrame({ ...frame, payload: {} }), (error) => error.name === 'ProtocolError');
    }

    for (const caseItem of golden.rejected_cases) {
      const raw = Buffer.from(JSON.stringify(caseItem.frame), 'utf8');
      assert.throws(() => protocol.decodeFrame(raw), (error) => {
        assert.equal(error.name, 'ProtocolError');
        if (caseItem.reason_contains) {
          assert.match(String(error.message), new RegExp(caseItem.reason_contains, 'i'));
        }
        return true;
      });
    }

    const overBytes = Buffer.alloc(protocol.MAX_CONTROL_FRAME_BYTES + 1, 0x61);
    assert.throws(() => protocol.decodeFrame(overBytes), /before JSON decode/);

    const charsNeeded = Math.floor(protocol.MAX_CONTROL_FRAME_BYTES / 3) + 1;
    const multibyte = Buffer.from(`{${'你'.repeat(charsNeeded)}}`, 'utf8');
    assert.ok(multibyte.byteLength > protocol.MAX_CONTROL_FRAME_BYTES);
    assert.ok(charsNeeded < protocol.MAX_CONTROL_FRAME_BYTES);
    assert.throws(() => protocol.decodeFrame(multibyte), /before JSON decode/);

    // Illegal UTF-8 must fail closed (fatal TextDecoder), not be replaced with U+FFFD.
    const illegalUtf8 = Buffer.from([0x7b, 0xff, 0x7d]);
    assert.throws(() => protocol.decodeFrame(illegalUtf8), /UTF-8/i);

    const publicKeys = protocol.publicEnvelopeKeys();
    assert.ok(!publicKeys.includes('token'));
    assert.ok(!publicKeys.includes('runtime_token'));
    assert.ok(!publicKeys.includes('api_key'));
    assert.ok(protocol.FORBIDDEN_SECRET_FIELD_NAMES.has('api_key'));
    assert.ok(!protocol.FORBIDDEN_SECRET_FIELD_NAMES.has('completion_tokens'));

    const startTurn = golden.accepted_frames.find((frame) => frame.type === 'runtime.start_turn');
    assert.ok(startTurn);
    assert.match(startTurn.payload.turn.prompt_text, /NaN/);
    assert.match(startTurn.payload.turn.prompt_text, /Infinity/);
    assert.match(startTurn.payload.turn.prompt_text, /Authorization: Bearer/);
    protocol.decodeFrame(Buffer.from(JSON.stringify(startTurn), 'utf8'));

    const usageFrame = golden.accepted_frames.find((frame) => frame.type === 'model.delta');
    assert.equal(usageFrame.payload.delta.usage.completion_tokens, 2);

    const invoke = golden.accepted_frames.find((frame) => frame.type === 'tool.invoke');
    assert.equal(invoke.payload.invocation.arguments.operation_id, 'domain-operation');
    protocol.decodeFrame(Buffer.from(JSON.stringify(invoke), 'utf8'));

    // Incomplete nested payloads rejected by both decode and encode.
    assert.throws(
      () => protocol.decodeFrame(Buffer.from(JSON.stringify({ ...startTurn, payload: {} }), 'utf8')),
      /missing required field|payload/i,
    );
    assert.throws(
      () => protocol.decodeFrame(Buffer.from(JSON.stringify({ ...startTurn, payload: { turn: {} } }), 'utf8')),
      /missing required field|payload\.turn/i,
    );

    const missingKind = JSON.parse(JSON.stringify(startTurn));
    delete missingKind.payload.turn.contract_kind;
    assert.throws(() => protocol.decodeFrame(Buffer.from(JSON.stringify(missingKind), 'utf8')), /contract_kind/i);

    const close = golden.accepted_frames.find((frame) => frame.type === 'runtime.close_session');
    const missingReason = JSON.parse(JSON.stringify(close));
    delete missingReason.payload.reason;
    assert.throws(() => protocol.decodeFrame(Buffer.from(JSON.stringify(missingReason), 'utf8')), /reason/i);

    const unsafe = JSON.parse(JSON.stringify(close));
    unsafe.sequence = Number.MAX_SAFE_INTEGER + 2;
    assert.throws(() => protocol.decodeFrame(Buffer.from(JSON.stringify(unsafe), 'utf8')), /MAX_SAFE_INTEGER|integer/i);

    const acceptedByType = new Map(golden.accepted_frames.map((frame) => [frame.type, frame]));
    for (const caseItem of golden.value_parity_cases) {
      const frame = JSON.parse(JSON.stringify(acceptedByType.get(caseItem.base_type)));
      setJsonPath(frame, caseItem.path, caseItem.value);
      let decoded;
      let accepted = true;
      try {
        decoded = protocol.decodeFrame(Buffer.from(JSON.stringify(frame), 'utf8'));
      } catch {
        accepted = false;
      }
      assert.equal(accepted, caseItem.accepted, caseItem.name);
      if (accepted) {
        const normalized = JSON.parse(protocol.encodeFrame(decoded).toString('utf8'));
        if (Object.hasOwn(caseItem, 'expected_value')) {
          assert.deepEqual(getJsonPath(normalized, caseItem.path), caseItem.expected_value, caseItem.name);
        }
      }
    }

    for (const [value, accepted] of [
      ['a'.repeat(200), true],
      ['你'.repeat(200), true],
      ['😀'.repeat(101), true],
      ['a'.repeat(201), false],
      ['你'.repeat(201), false],
      ['😀'.repeat(201), false],
    ]) {
      const frame = { ...close, frame_id: value };
      if (accepted) {
        assert.equal(protocol.decodeFrame(Buffer.from(JSON.stringify(frame), 'utf8')).frame_id, value);
      } else {
        assert.throws(() => protocol.decodeFrame(Buffer.from(JSON.stringify(frame), 'utf8')), /chars|string/i);
      }
    }
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  }
});
