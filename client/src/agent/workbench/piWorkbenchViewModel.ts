import {
  PI_WORKBENCH_PROJECTION_VERSION,
  type PiWorkbenchProjection,
  type PiWorkbenchTimelineItem,
} from '../protocol/piClientProtocol';
import type {
  PiConnectionPhase,
  PiConnectionRecoveryReason,
} from '../components/PiConnectionRecovery';
import type {
  PiTimelineEntry,
  PiTimelineEntryKind,
  PiTimelineEntryStatus,
} from '../components/PiSessionTimeline';
import type { PiContextStatusProps, PiProjectionFreshness } from '../components/PiContextStatus';
import type { PiSessionTreeNode } from '../components/PiSessionTree';
import type { PiWorkbenchControllerState } from '../runtime/piWorkbenchController';

const TIMELINE_KINDS: Record<string, PiTimelineEntryKind> = {
  prompt: 'prompt',
  provenance: 'provenance',
  turn_progress: 'turn_progress',
  tool: 'tool',
  approval: 'approval',
  permission_asked: 'approval',
  steering: 'steering',
  follow_up: 'follow_up',
  mutation: 'mutation',
  command_receipt: 'command_receipt',
  compaction: 'compaction',
  branch: 'branch',
  terminal: 'terminal',
  'turn.started': 'turn_progress',
  'turn.completed': 'terminal',
  'turn.failed': 'terminal',
  'runtime.cancellation.applied': 'terminal',
  'tool.started': 'tool',
  'tool.completed': 'tool',
  'tool.failed': 'tool',
  'session.branch': 'branch',
  'session.compaction': 'compaction',
  permission_decided: 'approval',
};

const PRODUCTION_EVENT_TYPES = new Set([
  'turn.started',
  'turn.completed',
  'turn.failed',
  'runtime.cancellation.applied',
  'tool.started',
  'tool.completed',
  'tool.failed',
  'session.branch',
  'session.compaction',
  'permission_decided',
]);

const PRODUCTION_EVENT_STATUSES: Record<string, PiTimelineEntryStatus> = {
  'turn.started': 'running',
  'turn.completed': 'completed',
  'turn.failed': 'failed',
  'runtime.cancellation.applied': 'cancelled',
  'tool.started': 'running',
  'tool.completed': 'completed',
  'tool.failed': 'failed',
  permission_decided: 'completed',
};

export function isPiWorkbenchProjection(value: unknown): value is PiWorkbenchProjection {
  return Boolean(
    value
    && typeof value === 'object'
    && (value as { schema_version?: unknown }).schema_version === PI_WORKBENCH_PROJECTION_VERSION,
  );
}

export function timelineEntriesFromProjection(projection: PiWorkbenchProjection): PiTimelineEntry[] {
  const pendingPartId = projection.pending_approval?.part_id?.trim() || null;
  const entries = projection.timeline.items.map((item) => timelineEntryFromItem(item, pendingPartId));
  if (
    pendingPartId
    && projection.pending_approval
    && !entries.some((entry) => entry.approvalPartId === pendingPartId)
  ) {
    entries.push(pendingApprovalEntry(projection.pending_approval, pendingPartId));
  }
  return entries;
}

function timelineEntryFromItem(
  item: PiWorkbenchTimelineItem,
  pendingPartId: string | null,
): PiTimelineEntry {
  const kind = TIMELINE_KINDS[item.event_type] ?? 'unknown';
  const itemPendingPartId = item.event_type === 'permission_asked'
    ? pendingPartIdFromPayload(item.payload)
    : null;
  const pendingApproval = kind === 'approval'
    && item.event_type === 'permission_asked'
    && Boolean(pendingPartId)
    && itemPendingPartId === pendingPartId;
  return {
    id: String(item.sequence),
    kind,
    status: statusForEntry(kind, pendingApproval, projectionStatus(item, kind)),
    title: item.message,
    ...(pendingApproval ? { approvalPartId: pendingPartId! } : {}),
  };
}

function pendingApprovalEntry(
  pending: NonNullable<PiWorkbenchProjection['pending_approval']>,
  partId: string,
): PiTimelineEntry {
  const toolName = pending.tool.name.trim();
  const summary = pending.tool.summary.trim();
  return {
    id: `pending-approval:${partId}`,
    kind: 'approval',
    status: 'pending',
    title: summary || (toolName ? `确认 ${toolName}` : '等待确认'),
    ...(toolName ? { detail: `工具：${toolName}` } : {}),
    approvalPartId: partId,
  };
}

function pendingPartIdFromPayload(payload: Record<string, unknown>): string | null {
  const pending = payload.pending_approval;
  if (!pending || typeof pending !== 'object' || Array.isArray(pending)) return null;
  const partId = (pending as { part_id?: unknown }).part_id;
  return typeof partId === 'string' && partId.trim() ? partId.trim() : null;
}

function projectionStatus(
  item: PiWorkbenchTimelineItem,
  kind: PiTimelineEntryKind,
): PiTimelineEntryStatus {
  const explicitStatus = PRODUCTION_EVENT_STATUSES[item.event_type];
  if (explicitStatus) return explicitStatus;
  if (PRODUCTION_EVENT_TYPES.has(item.event_type)) return statusFromPayload(item.payload);
  return kind === 'unknown' ? 'unknown' : 'completed';
}

function statusFromPayload(payload: Record<string, unknown>): PiTimelineEntryStatus {
  const status = payload.status;
  if (
    status === 'pending'
    || status === 'running'
    || status === 'completed'
    || status === 'failed'
    || status === 'cancelled'
    || status === 'unknown'
  ) {
    return status;
  }
  return 'unknown';
}

function statusForEntry(
  kind: PiTimelineEntryKind,
  pendingApproval: boolean,
  fallback: PiTimelineEntryStatus,
): PiTimelineEntryStatus {
  if (kind === 'approval') return pendingApproval ? 'pending' : fallback;
  if (kind === 'unknown') return 'unknown';
  return fallback;
}

export function sessionTreeFromProjection(_projection: PiWorkbenchProjection): {
  nodes: readonly PiSessionTreeNode[];
  currentNodeId: string | null;
  available: boolean;
} {
  return { nodes: [], currentNodeId: null, available: false };
}

export function contextStatusFromProjection(
  projection: PiWorkbenchProjection,
  freshness: PiProjectionFreshness,
): PiContextStatusProps {
  return {
    freshness,
    goal: projection.goal.availability === 'available' ? { title: '' } : null,
    provenance: projection.provenance.availability === 'available' ? {} : null,
    contextUsage: projection.context.availability === 'available' ? { usedTokens: null, limitTokens: null } : null,
    compaction: projection.compaction.availability === 'available' ? { count: null } : null,
  };
}

export function connectionPresentation(state: PiWorkbenchControllerState): {
  phase: PiConnectionPhase;
  reason: PiConnectionRecoveryReason | null;
  attempt: number;
} {
  const { connection, runtime } = state;
  if (runtime.phase === 'terminal' || runtime.terminal) {
    return { phase: 'terminal', reason: null, attempt: connection.attempt };
  }
  if (runtime.phase === 'failed' || connection.status === 'failed') {
    return {
      phase: 'failed',
      reason: connection.errorCode === 'non_retryable_backpressure'
        ? 'non_retryable_backpressure'
        : connection.errorCode,
      attempt: connection.attempt,
    };
  }
  if (runtime.phase === 'resyncing' || connection.recovery === 'resyncing') {
    const reason = runtime.resync?.reason;
    return {
      phase: 'resyncing',
      reason: reason && reason !== 'initial' ? reason : 'invalid_cursor',
      attempt: connection.attempt,
    };
  }
  if (connection.recovery === 'backpressure') {
    return { phase: 'recoverable', reason: 'backpressure', attempt: connection.attempt };
  }
  if (connection.status === 'reconnecting') {
    return { phase: 'reconnecting', reason: connection.errorCode, attempt: connection.attempt };
  }
  if (connection.status === 'connecting') {
    return { phase: 'connecting', reason: null, attempt: connection.attempt };
  }
  if (connection.status === 'error' || connection.status === 'recoverable') {
    return {
      phase: connection.status === 'recoverable' ? 'recoverable' : 'failed',
      reason: connection.errorCode,
      attempt: connection.attempt,
    };
  }
  if (connection.status === 'open' && runtime.snapshotApplied) {
    return { phase: 'connected', reason: null, attempt: connection.attempt };
  }
  if (connection.status === 'idle') {
    return { phase: 'idle', reason: null, attempt: connection.attempt };
  }
  return { phase: 'connecting', reason: connection.errorCode, attempt: connection.attempt };
}

export function projectionFreshness(state: PiWorkbenchControllerState): PiProjectionFreshness {
  if (state.runtime.phase === 'resyncing' || state.connection.recovery === 'resyncing') return 'resyncing';
  if (state.runtime.snapshotApplied && state.runtime.phase === 'live') return 'authoritative';
  if (state.runtime.snapshotApplied && state.runtime.phase === 'terminal') return 'authoritative';
  return 'stale';
}
