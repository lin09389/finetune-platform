'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const rootPackage = require('../../package.json');

const inspectorPromise = import(pathToFileURL(path.resolve(__dirname, '../../scripts/desktop/inspect-package.mjs')).href);

function pathToFileURL(filePath) {
  return require('node:url').pathToFileURL(filePath);
}

const PRODUCT_FILES = [
  'electron/main.js',
  'electron/preload.js',
  'client/dist/index.html',
  'server/main.py',
  'package.json',
  'node_modules/@earendil-works/pi-agent-core/dist/index.js',
  'node_modules/@earendil-works/pi-agent-core/package.json',
  'node_modules/@earendil-works/pi-ai/dist/index.js',
  'node_modules/@earendil-works/pi-ai/package.json',
  'node_modules/@earendil-works/pi-coding-agent/dist/index.js',
  'node_modules/@earendil-works/pi-coding-agent/package.json',
  'electron/pi-runtime/dist/platform-model-runtime.js',
  'electron/pi-runtime/dist/platform-resource-loader.js',
  'electron/pi-runtime/dist/platform-session-store.js',
  'electron/pi-runtime/dist/platform-tool-operations.js',
  'electron/pi-runtime/dist/protocol.js',
  'electron/pi-runtime/dist/session-runner.js',
  'electron/pi-runtime/dist/turn-host.js',
  'electron/pi-runtime/dist/worker.js',
  'node_modules/ws/index.js',
  'node_modules/ws/package.json',
];

test('package policy accepts the desktop application code and runtime metadata', async () => {
  const { inspectPackageFiles } = await inspectorPromise;
  const result = inspectPackageFiles(PRODUCT_FILES);
  assert.deepEqual(result.files, [
    'client/dist/index.html',
    'electron/main.js',
    'electron/pi-runtime/dist/platform-model-runtime.js',
    'electron/pi-runtime/dist/platform-resource-loader.js',
    'electron/pi-runtime/dist/platform-session-store.js',
    'electron/pi-runtime/dist/platform-tool-operations.js',
    'electron/pi-runtime/dist/protocol.js',
    'electron/pi-runtime/dist/session-runner.js',
    'electron/pi-runtime/dist/turn-host.js',
    'electron/pi-runtime/dist/worker.js',
    'electron/preload.js',
    'node_modules/@earendil-works/pi-agent-core/dist/index.js',
    'node_modules/@earendil-works/pi-agent-core/package.json',
    'node_modules/@earendil-works/pi-ai/dist/index.js',
    'node_modules/@earendil-works/pi-ai/package.json',
    'node_modules/@earendil-works/pi-coding-agent/dist/index.js',
    'node_modules/@earendil-works/pi-coding-agent/package.json',
    'node_modules/ws/index.js',
    'node_modules/ws/package.json',
    'package.json',
    'server/main.py',
  ]);
});

test('package policy rejects mutable data and developer material', async () => {
  const { inspectPackageFiles } = await inspectorPromise;
  for (const filePath of [
    'server/data/app.db',
    'server/data/.inference-service-key',
    'server/models/model.safetensors',
    'server/assets/downloaded-model.gguf',
    'server/datasets/train.jsonl',
    'server/outputs/result.json',
    'server/workspaces/project/.workspace.json',
    'server/modelscope_cache/index.json',
    'server/logs/runtime.log',
    'electron/test/main.test.js',
    'electron/pi-runtime/worker.ts',
    'electron/pi-runtime/protocol.ts',
    'electron/pi-runtime/session-runner.ts',
    'electron/pi-runtime/turn-host.ts',
    'electron/pi-runtime/sdk-probe.ts',
    'electron/pi-runtime/dist/sdk-probe.js',
    'electron/pi-runtime/tsconfig.json',
    'experiments/pi-runtime-spike/node_modules/@earendil-works/pi-agent-core/dist/index.js',
    'pi/packages/agent/src/agent-loop.ts',
    '.venv/Scripts/python.exe',
  ]) {
    assert.throws(
      () => inspectPackageFiles([...PRODUCT_FILES, filePath]),
      (error) => error.code === 'PACKAGE_POLICY_FORBIDDEN_FILE',
      filePath,
    );
  }
});

test('desktop packaging excludes the SDK feasibility probe', () => {
  assert.ok(rootPackage.build.files.includes('!electron/pi-runtime/dist/sdk-probe.js'));
});

test('package policy requires the root production Pi dependencies', async () => {
  const { inspectPackageFiles } = await inspectorPromise;
  for (const requiredPiFile of PRODUCT_FILES.filter((filePath) => filePath.startsWith('node_modules/@earendil-works/'))) {
    assert.throws(
      () => inspectPackageFiles(PRODUCT_FILES.filter((filePath) => filePath !== requiredPiFile)),
      (error) => error.code === 'PACKAGE_POLICY_REQUIRED_FILE_MISSING',
      requiredPiFile,
    );
  }
});

test('package policy treats production dependency source directories as code', async () => {
  const { inspectPackageFiles } = await inspectorPromise;
  const result = inspectPackageFiles([
    ...PRODUCT_FILES,
    'node_modules/@aws-sdk/client-bedrock-runtime/dist-cjs/models/BedrockRuntimeServiceException.js',
    'node_modules/@earendil-works/pi-ai/dist/auth/credential-store.d.ts.map',
  ]);
  assert.ok(result.files.includes('node_modules/@aws-sdk/client-bedrock-runtime/dist-cjs/models/BedrockRuntimeServiceException.js'));
  assert.ok(result.files.includes('node_modules/@earendil-works/pi-ai/dist/auth/credential-store.d.ts.map'));
});

test('package policy still rejects secret and mutable value files inside production dependencies', async () => {
  const { inspectPackageFiles } = await inspectorPromise;
  for (const filePath of [
    'node_modules/vendor/.env',
    'node_modules/vendor/private.key',
    'node_modules/vendor/cache.sqlite',
    'node_modules/vendor/model.safetensors',
    'node_modules/vendor/client-secret.json',
  ]) {
    assert.throws(
      () => inspectPackageFiles([...PRODUCT_FILES, filePath]),
      (error) => error.code === 'PACKAGE_POLICY_FORBIDDEN_FILE',
      filePath,
    );
  }
});

test('package policy reports missing application components', async () => {
  const { inspectPackageFiles } = await inspectorPromise;
  assert.throws(
    () => inspectPackageFiles(['electron/main.js', 'package.json']),
    (error) => error.code === 'PACKAGE_POLICY_REQUIRED_FILE_MISSING',
  );
});

test('package inspector can collect a supplied unpacked directory', async (t) => {
  const { collectPackageFiles, inspectPackageFiles } = await inspectorPromise;
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'finetune-package-policy-test-'));
  t.after(async () => fs.rm(root, { recursive: true, force: true }));
  for (const filePath of PRODUCT_FILES) {
    const absolute = path.join(root, filePath);
    await fs.mkdir(path.dirname(absolute), { recursive: true });
    await fs.writeFile(absolute, 'fixture');
  }
  const result = inspectPackageFiles(await collectPackageFiles(root));
  assert.equal(result.files.length, PRODUCT_FILES.length);
});
