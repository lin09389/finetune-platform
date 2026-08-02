const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const repoRoot = path.resolve(__dirname, '..', '..');
const protocolTs = path.join(repoRoot, 'electron', 'pi-runtime', 'protocol.ts');
const goldenPath = path.join(repoRoot, 'server', 'agent_runtime', 'fixtures', 'agent.pi.runtime.v1.golden.json');
const tscJs = path.join(repoRoot, 'client', 'node_modules', 'typescript', 'lib', 'tsc.js');

function compileProtocolModule() {
  assert.ok(fs.existsSync(tscJs), `TypeScript compiler missing at ${tscJs}`);
  assert.ok(fs.existsSync(protocolTs), `protocol.ts missing at ${protocolTs}`);
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'pi-runtime-protocol-'));
  const srcDir = path.join(tempRoot, 'src');
  const outDir = path.join(tempRoot, 'out');
  fs.mkdirSync(srcDir, { recursive: true });
  fs.copyFileSync(protocolTs, path.join(srcDir, 'protocol.ts'));
  const tsconfigPath = path.join(tempRoot, 'tsconfig.json');
  const typeRoots = path.join(repoRoot, 'client', 'node_modules', '@types');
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
    assert.equal(protocol.MAX_CONTROL_FRAME_BYTES, 1_048_576);

    for (const frame of golden.accepted_frames) {
      const raw = Buffer.from(JSON.stringify(frame), 'utf8');
      const decoded = protocol.decodeFrame(raw);
      assert.equal(decoded.type, frame.type);
      assert.equal(decoded.schema_version, protocol.SCHEMA_VERSION);
      const encoded = protocol.encodeFrame(decoded);
      const roundTrip = protocol.decodeFrame(encoded);
      assert.equal(roundTrip.type, frame.type);
      assert.equal(roundTrip.sequence, frame.sequence);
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

    const publicKeys = protocol.publicEnvelopeKeys();
    assert.ok(!publicKeys.includes('token'));
    assert.ok(!publicKeys.includes('runtime_token'));
    assert.ok(!publicKeys.includes('api_key'));

    const sample = golden.accepted_frames[0];
    const encoded = protocol.encodeFrame(protocol.decodeFrame(Buffer.from(JSON.stringify(sample), 'utf8')));
    const lowered = encoded.toString('utf8').toLowerCase();
    assert.ok(!lowered.includes('runtime_token'));
    assert.ok(!lowered.includes('api_key'));
    assert.ok(!lowered.includes('authorization'));
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  }
});
