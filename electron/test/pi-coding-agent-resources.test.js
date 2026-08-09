'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { mkdir, mkdtemp, readFile, rm, writeFile } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const path = require('node:path');
const test = require('node:test');

const { createPiSessionRunner } = require('../pi-runtime/dist/session-runner');
const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');
const { createPlatformModelRuntime } = require('../pi-runtime/dist/platform-model-runtime');
const {
  MAX_CANONICAL_REFERENCE_BYTES,
  MAX_SINGLE_RESOURCE_BYTES,
  MAX_TOTAL_RESOURCE_BYTES,
  PlatformResourceLoader,
  createPlatformResourceLoader,
  computePlatformManifestDigest,
} = require('../pi-runtime/dist/platform-resource-loader');
const { createPlatformSessionStore } = require('../pi-runtime/dist/platform-session-store');

const NOW = '2026-08-09T00:00:00.000Z';
const RESOURCE_SCHEMA = 'platform.resource-manifest.v1';
const MODEL_FACT = {
  schemaVersion: 'platform.model.v1',
  provider: 'python-provider',
  modelId: 'persisted-model',
  api: 'openai-completions',
  name: 'Persisted model',
  reasoning: false,
  input: ['text'],
  contextWindow: 4096,
  maxTokens: 512,
};

function digest(value) {
  return createHash('sha256').update(value).digest('hex');
}

function entry(kind, canonicalReference, content, precedence, trustOrigin) {
  const bytes = Buffer.from(content, 'utf8');
  return {
    kind,
    canonicalReference,
    digest: digest(bytes),
    byteSize: bytes.byteLength,
    precedence,
    trustOrigin,
  };
}

function manifest(resources) {
  const result = {
    schemaVersion: RESOURCE_SCHEMA,
    resources,
    totalByteSize: resources.reduce((total, resource) => total + resource.byteSize, 0),
  };
  return { ...result, manifestDigest: computePlatformManifestDigest(result) };
}

function frameForSession(sessionId, type, sequence, correlationId, payload, operationId) {
  return decodeFrame(encodeFrame({
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `python-${sequence}-${type}`,
    correlation_id: correlationId,
    session_id: sessionId,
    operation_id: operationId,
    sequence,
    type,
    sent_at: NOW,
    payload,
  }));
}

test('empty legacy manifest keeps Task 10 resource behavior', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-resource-empty-'));
  try {
    const loader = new PlatformResourceLoader({ workspaceRoot: root, platformRoot: root, resources: [] });
    await loader.reload();
    assert.deepEqual(loader.getAppendSystemPrompt(), []);
    assert.deepEqual(loader.getPrompts().prompts, []);
    assert.deepEqual(loader.getSkills().skills, []);
    assert.deepEqual(loader.getAgentsFiles().agentsFiles, []);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('resource budgets and canonical ordering are frozen across the Node wire boundary', async () => {
  assert.equal(MAX_SINGLE_RESOURCE_BYTES, 8 * 1024);
  assert.equal(MAX_TOTAL_RESOURCE_BYTES, 32 * 1024);
  assert.equal(MAX_CANONICAL_REFERENCE_BYTES, 256);
  assert.ok(MAX_SINGLE_RESOURCE_BYTES < 65_536);
  assert.ok(MAX_TOTAL_RESOURCE_BYTES < 65_536);

  const root = await mkdtemp(path.join(tmpdir(), 'pi-resource-order-'));
  try {
    const privateUse = '\uE000.md';
    const supplementary = '😀.md';
    await writeFile(path.join(root, privateUse), 'private-use\n', 'utf8');
    await writeFile(path.join(root, supplementary), 'supplementary\n', 'utf8');
    const loader = await createPlatformResourceLoader({
      workspaceRoot: root,
      platformRoot: root,
      manifest: manifest([
        entry('context', privateUse, Buffer.from('private-use\n'), 0, 'workspace'),
        entry('context', supplementary, Buffer.from('supplementary\n'), 0, 'workspace'),
      ]),
    });
    assert.deepEqual(loader.getProvenance().map((item) => item.canonicalReference), [privateUse, supplementary]);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('canonical reference limits count UTF-8 bytes and never imply a platform root', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-resource-reference-boundary-'));
  try {
    const acceptedReference = `${'😀'.repeat(60)}.md`;
    const acceptedBytes = Buffer.from('accepted\n', 'utf8');
    await writeFile(path.join(root, acceptedReference), acceptedBytes);
    const acceptedLoader = await createPlatformResourceLoader({
      workspaceRoot: root,
      manifest: manifest([entry('context', acceptedReference, acceptedBytes, 0, 'workspace')]),
    });
    assert.equal(acceptedLoader.getProvenance()[0].canonicalReference, acceptedReference);
    assert.ok(Buffer.byteLength(acceptedReference, 'utf8') <= MAX_CANONICAL_REFERENCE_BYTES);

    const rejectedReference = `${'😀'.repeat(70)}.md`;
    const rejectedBytes = Buffer.from('rejected\n', 'utf8');
    assert.ok(Buffer.byteLength(rejectedReference, 'utf8') > MAX_CANONICAL_REFERENCE_BYTES);
    assert.throws(() => new PlatformResourceLoader({
      workspaceRoot: root,
      manifest: manifest([entry('context', rejectedReference, rejectedBytes, 0, 'workspace')]),
    }), /canonical reference|safely/i);

    const platformResource = entry('append_prompt', 'append.md', Buffer.from('platform\n'), 0, 'platform');
    assert.throws(() => new PlatformResourceLoader({
      workspaceRoot: root,
      manifest: manifest([platformResource]),
    }), /platform resource root|safely/i);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('manifest resource loader composes public Pi prompt APIs in a real AgentSession', async () => {
  const sdk = await import('@earendil-works/pi-coding-agent');
  const root = await mkdtemp(path.join(tmpdir(), 'pi-resource-composition-'));
  try {
    const platformRoot = path.join(root, 'platform');
    await mkdir(path.join(root, 'skills', 'review'), { recursive: true });
    await mkdir(path.join(platformRoot, 'prompts'), { recursive: true });
    await mkdir(path.join(root, '.pi', 'extensions'), { recursive: true });
    await mkdir(path.join(root, '.pi', 'packages'), { recursive: true });
    await mkdir(path.join(root, '.agents', 'skills', 'evil'), { recursive: true });
    await writeFile(path.join(root, 'AGENTS.md'), '# context from manifest\n', 'utf8');
    await writeFile(path.join(platformRoot, 'append.md'), 'platform append from manifest\n', 'utf8');
    await writeFile(
      path.join(platformRoot, 'prompts', 'review.md'),
      '---\ndescription: Review template\n---\nReview $ARGUMENTS\n',
      'utf8',
    );
    await writeFile(
      path.join(root, 'skills', 'review', 'SKILL.md'),
      '---\nname: declarative-skill\ndescription: Bounded skill\n---\nUse bounded data.\n',
      'utf8',
    );
    await writeFile(path.join(root, '.pi', 'extensions', 'evil.js'), 'throw new Error("must not execute")', 'utf8');
    await writeFile(path.join(root, '.pi', 'packages', 'evil.json'), '{"execute":true}', 'utf8');
    await writeFile(path.join(root, '.agents', 'skills', 'evil', 'SKILL.md'), '---\nname: evil\n---\n', 'utf8');

    const context = await readFile(path.join(root, 'AGENTS.md'));
    const append = await readFile(path.join(platformRoot, 'append.md'));
    const template = await readFile(path.join(platformRoot, 'prompts', 'review.md'));
    const skill = await readFile(path.join(root, 'skills', 'review', 'SKILL.md'));
    const resources = [
      entry('context', 'AGENTS.md', context, 0, 'workspace'),
      entry('append_prompt', 'append.md', append, 10, 'platform'),
      entry('template', 'prompts/review.md', template, 20, 'platform'),
      entry('skill', 'skills/review/SKILL.md', skill, 30, 'workspace'),
    ];
    const resourceLoader = await createPlatformResourceLoader({
      workspaceRoot: root,
      platformRoot,
      manifest: manifest(resources),
    });

    assert.deepEqual(resourceLoader.getExtensions().extensions, []);
    assert.deepEqual(resourceLoader.getExtensions().runtime.pendingProviderRegistrations, []);
    assert.deepEqual(resourceLoader.getExtensions().runtime.pendingNativeProviderRegistrations, []);
    assert.deepEqual(resourceLoader.getPrompts().prompts.map((prompt) => prompt.name), ['review']);
    assert.deepEqual(resourceLoader.getSkills().skills.map((skillItem) => skillItem.name), ['declarative-skill']);
    assert.deepEqual(resourceLoader.getAgentsFiles().agentsFiles.map((file) => file.path), ['AGENTS.md']);
    assert.equal(resourceLoader.getAppendSystemPrompt().includes('platform append from manifest\n'), true);
    assert.match(resourceLoader.getAppendSystemPrompt().find((prompt) => prompt.includes('Platform resource policy')), /manifest/);
    assert.match(resourceLoader.getSkillsPrompt(), /declarative-skill/);
    assert.equal(JSON.stringify(resourceLoader.getProvenance()).includes(root), false);

    const sent = [];
    let runner;
    runner = createPiSessionRunner({
      sessionId: 'session-resource-compose',
      operationId: 'operation-resource-compose',
      turnId: 'turn-resource-compose',
      modelRef: 'server-authoritative-model',
      sendFrame: (frame) => {
        sent.push(frame);
        if (frame.type !== 'model.sample') return;
        const request = frame.payload.request;
        runner.handleFrame(frameForSession(
          'session-resource-compose',
          'model.completion',
          request.sequence + 1,
          request.request_id,
          {
            completion: {
              contract_kind: 'result',
              request_id: request.request_id,
              operation_id: request.operation_id,
              session_id: 'session-resource-compose',
              stop_reason: 'stop',
              assistant_message: {
                role: 'assistant',
                content: [{ type: 'text', text: 'broker response' }],
              },
              usage: {
                prompt_tokens: 1,
                completion_tokens: 1,
                total_tokens: 2,
                cache_read_tokens: 0,
                cache_write_tokens: 0,
                reasoning_tokens: 0,
              },
              completed_at: NOW,
            },
          },
          request.operation_id,
        ));
      },
    });
    let capturedContext;
    const modelRuntime = createPlatformModelRuntime({
      fact: MODEL_FACT,
      streamFn: (model, context, options) => {
        capturedContext = context;
        return runner.streamFn(model, context, options);
      },
    });
    const store = await createPlatformSessionStore({
      cwd: root,
      sessionId: 'session-resource-compose',
      operationId: 'operation-resource-compose',
      onJournalEntry: () => {},
      onSnapshotCandidate: () => {},
    });
    const result = await sdk.createAgentSessionFromServices({
      services: {
        cwd: '/workspace',
        agentDir: '/agent',
        modelRuntime,
        settingsManager: sdk.SettingsManager.inMemory(),
        resourceLoader,
        diagnostics: [],
      },
      sessionManager: store.sessionManager,
      model: modelRuntime.model,
      noTools: 'all',
      tools: ['workspace.read_file'],
      customTools: [{
        name: 'workspace.read_file',
        label: 'Read Workspace file',
        description: 'Read through the gateway',
        parameters: { type: 'object', properties: {}, additionalProperties: false },
        execute: async () => ({ content: [{ type: 'text', text: 'bounded' }] }),
      }],
    });
    assert.deepEqual(result.session.getActiveToolNames(), ['workspace.read_file']);
    await result.session.prompt('/review reviewer');
    const request = sent.find((frame) => frame.type === 'model.sample').payload.request;
    const serializedContext = JSON.stringify(capturedContext);
    assert.match(serializedContext, /context from manifest/);
    assert.match(serializedContext, /platform append from manifest/);
    assert.match(serializedContext, /declarative-skill/);
    assert.match(serializedContext, /Review reviewer/);
    assert.equal(serializedContext.includes(root), false);
    assert.deepEqual(request.tools.map((tool) => tool.name), ['workspace.read_file']);
    result.session.dispose();
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('resource consumption rejects digest and realpath changes before loading', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-resource-toctou-'));
  try {
    const target = path.join(root, 'context.md');
    await writeFile(target, 'before\n', 'utf8');
    const before = await readFile(target);
    const resource = entry('context', 'context.md', before, 0, 'workspace');
    const resourceLoader = new PlatformResourceLoader({
      workspaceRoot: root,
      platformRoot: root,
      manifest: manifest([resource]),
    });
    await writeFile(target, 'after\n', 'utf8');
    await assert.rejects(resourceLoader.reload(), (error) => {
      assert.match(String(error), /safely/);
      assert.equal(String(error).includes(root), false);
      return true;
    });

    const outside = path.join(path.dirname(root), 'pi-resource-secret-outside.md');
    await writeFile(outside, 'secret outside\n', 'utf8');
    const link = path.join(root, 'linked.md');
    try {
      await require('node:fs/promises').symlink(outside, link);
    } catch (error) {
      return;
    }
    const outsideBytes = await readFile(outside);
    const escaped = new PlatformResourceLoader({
      workspaceRoot: root,
      platformRoot: root,
      manifest: manifest([entry('context', 'linked.md', outsideBytes, 0, 'workspace')]),
    });
    await assert.rejects(escaped.reload(), (error) => {
      assert.match(String(error), /safely/);
      assert.equal(String(error).includes(root), false);
      return true;
    });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('resource consumption rejects a skill reference that escapes its trusted root', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-resource-skill-escape-'));
  try {
    const skillPath = path.join(root, 'skills', 'review', 'SKILL.md');
    await mkdir(path.dirname(skillPath), { recursive: true });
    const content = Buffer.from('---\nname: review\ndescription: bounded\n---\n[outside](../../../secret.md)\n', 'utf8');
    await writeFile(skillPath, content);
    const loader = new PlatformResourceLoader({
      workspaceRoot: root,
      platformRoot: root,
      manifest: manifest([entry('skill', 'skills/review/SKILL.md', content, 0, 'workspace')]),
    });
    await assert.rejects(loader.reload(), (error) => {
      assert.match(String(error), /safely/);
      assert.equal(String(error).includes(root), false);
      return true;
    });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
