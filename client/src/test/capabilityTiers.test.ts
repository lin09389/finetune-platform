import { describe, expect, it } from 'vitest';
import contract from '../capability/capability-contract.json';
import {
  isExperimentalEnabled,
  isExperimentalRoute,
  ROUTE_CAPABILITY,
  tierLabel,
} from '../capability/tiers';

/**
 * Cross-end contract: capability-contract.json is exported from
 * server/apps/capability_registry.py via scripts/export_capability_contract.py.
 * Backend guard: server/tests/test_phase2_capability_tiers.py keeps the export
 * in sync with the registry; here ROUTE_CAPABILITY is validated against it
 * instead of hardcoded self-referential tier expectations.
 */
const CONTRACT_TIER_BY_ID = new Map<string, string>();
for (const [tier, ids] of Object.entries(contract.capability_tiers)) {
  for (const id of ids) {
    CONTRACT_TIER_BY_ID.set(id, tier);
  }
}

/**
 * Backend capabilities intentionally without a dedicated SPA route:
 * - model_center: surfaced inside the unified models/runtime center pages
 * - agent_eval: surfaced inside the Agent Workbench (no standalone route)
 * - ocr_fallbacks: consumed by ImageUpload component, not a page
 * A new registry capability must either get a ROUTE_CAPABILITY entry or be
 * explicitly declared here — silent omission fails the coverage test below.
 */
const ROUTELESS_CAPABILITY_IDS = new Set(['model_center', 'agent_eval', 'ocr_fallbacks']);

describe('cross-end capability contract', () => {
  it('every ROUTE_CAPABILITY id exists in the exported backend contract', () => {
    for (const [route, meta] of Object.entries(ROUTE_CAPABILITY)) {
      expect(
        CONTRACT_TIER_BY_ID.has(meta.id),
        `${route} references capability id "${meta.id}" missing from capability-contract.json`,
      ).toBe(true);
    }
  });

  it('every ROUTE_CAPABILITY tier matches the backend contract tier', () => {
    for (const [route, meta] of Object.entries(ROUTE_CAPABILITY)) {
      expect(
        meta.tier,
        `${route} tier "${meta.tier}" drifted from contract tier for "${meta.id}"`,
      ).toBe(CONTRACT_TIER_BY_ID.get(meta.id));
    }
  });

  it('every contract capability id is either routed or explicitly declared routeless', () => {
    const routedIds = new Set(Object.values(ROUTE_CAPABILITY).map((meta) => meta.id));
    for (const id of CONTRACT_TIER_BY_ID.keys()) {
      expect(
        routedIds.has(id) || ROUTELESS_CAPABILITY_IDS.has(id),
        `backend capability "${id}" has no SPA route and is not declared routeless`,
      ).toBe(true);
    }
  });

  it('routeless declarations stay minimal and valid', () => {
    const routedIds = new Set(Object.values(ROUTE_CAPABILITY).map((meta) => meta.id));
    for (const id of ROUTELESS_CAPABILITY_IDS) {
      expect(
        CONTRACT_TIER_BY_ID.has(id),
        `routeless declaration "${id}" no longer exists in capability-contract.json`,
      ).toBe(true);
      expect(
        routedIds.has(id),
        `routeless declaration "${id}" is stale — a SPA route now maps to it`,
      ).toBe(false);
    }
  });
});

describe('capability tiers helpers', () => {
  it('maps experimental SPA routes', () => {
    expect(isExperimentalRoute('/gateway')).toBe(true);
    expect(isExperimentalRoute('/heartbeat')).toBe(true);
    expect(isExperimentalRoute('/cua-control')).toBe(true);
    expect(isExperimentalRoute('/dashboard')).toBe(false);
    expect(ROUTE_CAPABILITY['/memory']?.tier).toBe(CONTRACT_TIER_BY_ID.get('memory'));
  });

  it('keeps /agent as the GA Agent Workbench entry route', () => {
    expect(ROUTE_CAPABILITY['/agent']?.id).toBe('chat_sessions');
    expect(CONTRACT_TIER_BY_ID.get('chat_sessions')).toBe('ga');
  });

  it('treats legacy /modelhub as GA models (redirect target of unified runtime center)', () => {
    expect(ROUTE_CAPABILITY['/models']?.id).toBe('models');
    expect(ROUTE_CAPABILITY['/modelhub']?.id).toBe('models');
    expect(CONTRACT_TIER_BY_ID.get('models')).toBe('ga');
    expect(isExperimentalRoute('/modelhub')).toBe(false);
  });

  it('does not treat cloud-api as experimental (backend cloud_chat is always-on auxiliary)', () => {
    expect(isExperimentalRoute('/cloud-api')).toBe(false);
    expect(ROUTE_CAPABILITY['/cloud-api']?.id).toBe('cloud_chat');
    expect(CONTRACT_TIER_BY_ID.get('cloud_chat')).not.toBe('experimental');
  });

  it('reads experimental_enabled from /api/info payload', () => {
    expect(isExperimentalEnabled({ experimental_enabled: false })).toBe(false);
    expect(isExperimentalEnabled({ experimental_enabled: true })).toBe(true);
    // offline optimistic default
    expect(isExperimentalEnabled(null)).toBe(true);
  });

  it('tier labels', () => {
    expect(tierLabel('ga')).toBe('GA');
    expect(tierLabel('beta')).toBe('Beta');
    expect(tierLabel('experimental')).toBe('Exp');
  });
});
