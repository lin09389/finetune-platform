'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { pathToFileURL } = require('node:url');
const path = require('node:path');

const SDK_VERSION = '0.83.0';
const SDK_PACKAGE = '@earendil-works/pi-coding-agent';

async function loadProbe() {
  return import(pathToFileURL(path.resolve(__dirname, '../pi-runtime/dist/sdk-probe.js')).href);
}

function packageJson(packageName) {
  return require(path.resolve(__dirname, '..', '..', 'node_modules', ...packageName.split('/'), 'package.json'));
}

test('published Pi Coding Agent SDK is exact, compatible, and exposes the required public surface', async () => {
  const [sdk, core, ai] = await Promise.all([
    import(SDK_PACKAGE),
    import('@earendil-works/pi-agent-core'),
    import('@earendil-works/pi-ai'),
  ]);
  const sdkPackage = packageJson(SDK_PACKAGE);
  const corePackage = packageJson('@earendil-works/pi-agent-core');
  const aiPackage = packageJson('@earendil-works/pi-ai');

  assert.equal(sdkPackage.version, SDK_VERSION);
  assert.equal(corePackage.version, SDK_VERSION);
  assert.equal(aiPackage.version, SDK_VERSION);
  const [nodeMajor, nodeMinor] = process.versions.node.split('.').map(Number);
  assert.ok(nodeMajor > 22 || (nodeMajor === 22 && nodeMinor >= 19), `unsupported Node ${process.versions.node}`);
  assert.equal(sdkPackage.engines.node, '>=22.19.0');

  for (const exportName of [
    'AgentSession',
    'createAgentSessionFromServices',
    'SessionManager',
    'DefaultResourceLoader',
    'loadSkills',
    'formatSkillsForPrompt',
    'compact',
    'createReadTool',
    'createWriteTool',
    'createEditTool',
    'createBashTool',
  ]) {
    assert.ok(exportName in sdk, `missing public export ${exportName}`);
  }
  assert.ok('Agent' in core, 'Pi Core Agent public API must remain available');
  assert.ok('AssistantMessageEventStream' in ai, 'Pi AI stream public API must remain available');
});

test('SDK probe proves model, tool, resource, and session boundaries through public APIs', async () => {
  const { runSdkBoundaryProbe } = await loadProbe();
  const result = await runSdkBoundaryProbe();

  assert.deepEqual(result.model.forbiddenReads, []);
  assert.equal(result.model.receivedCredential, false);
  assert.equal(result.model.brokerRequests, 1);
  assert.equal(result.model.streamedText, 'broker response');

  assert.equal(result.tools.noToolsAll, true);
  assert.deepEqual(result.tools.exposedNames, ['gateway_read']);
  assert.deepEqual(result.tools.localToolNames, []);
  assert.equal(result.tools.gatewayCalls, 1);

  assert.equal(result.resources.promptAssemblyUsed, true);
  assert.deepEqual(result.resources.contextFiles, ['AGENTS.md']);
  assert.deepEqual(result.resources.templates, ['review']);
  assert.deepEqual(result.resources.skills, ['declarative-skill']);
  assert.deepEqual(result.resources.executableExtensions, []);
  assert.deepEqual(result.resources.packages, []);
  assert.deepEqual(result.resources.providerRegistrations, []);
  assert.deepEqual(result.resources.forbiddenReads, []);
  assert.equal(result.resources.maliciousExecutableIgnored, true);

  assert.equal(result.session.inMemory, true);
  assert.equal(result.session.compactionObserved, true);
  assert.equal(result.session.treeObserved, true);
  assert.equal(result.session.jsonlWrites, 0);
  assert.deepEqual(result.session.normalizedFacts.entryTypes, [
    'message',
    'message',
    'compaction',
    'message',
  ]);
  assert.deepEqual(result.session.normalizedFacts.activeBranchTypes, ['message', 'message', 'message']);
  assert.equal(result.session.normalizedFacts.treeRoots, 1);
  assert.equal(result.session.normalizedFacts.treeRootChildren, 1);
  assert.equal(result.session.normalizedFacts.compaction.type, 'compaction');
  assert.equal(result.session.normalizedFacts.compaction.summary, 'sdk compaction summary');
  assert.equal(result.session.normalizedFacts.compaction.tokensBefore, 5);
  assert.equal(typeof result.session.normalizedFacts.activeLeafId, 'string');
  assert.ok(result.session.normalizedFacts.activeLeafId.length > 0);
  assert.equal(result.session.normalizedFacts.treeRootChildren, 1);
  assert.equal(result.session.normalizedFacts.treeBranchChildren, 2);
  assert.equal(result.session.normalizedFacts.entries.length, 4);
  assert.deepEqual(result.session.normalizedFacts.entries.map((entry) => entry.type), [
    'message',
    'message',
    'compaction',
    'message',
  ]);
  for (const entry of result.session.normalizedFacts.entries) {
    assert.equal(typeof entry.id, 'string');
    assert.ok(entry.id.length > 0);
  }
  const compactionEntry = result.session.normalizedFacts.entries.find((entry) => entry.type === 'compaction');
  assert.ok(compactionEntry);
  assert.equal(compactionEntry.firstKeptEntryId, result.session.normalizedFacts.entries[1].id);
  assert.equal(compactionEntry.tokensBefore, 5);
});
