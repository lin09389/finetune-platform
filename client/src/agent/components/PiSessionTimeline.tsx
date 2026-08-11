import {
  BranchesOutlined,
  CheckCircleOutlined,
  ClockCircleOutlined,
  CodeOutlined,
  CommentOutlined,
  CompressOutlined,
  FileDoneOutlined,
  FolderOpenOutlined,
  LoadingOutlined,
  MessageOutlined,
  SafetyCertificateOutlined,
  StopOutlined,
  ToolOutlined,
  UserOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import { Button, Input, Segmented, Tag } from 'antd';
import { memo, useMemo, useState } from 'react';
import styles from './PiSessionTimeline.module.css';

/**
 * PiSessionTimeline 是纯展示组件（Task 15C）。
 *
 * 组件只消费组合层（Task 15D）准备好的 presentation view model：
 * 不创建连接、不请求 ticket、不调用 REST、不读取旧 SSE Store，
 * 也不解析 Record<string, unknown> 形式的原始 projection。
 */

export type PiTimelineEntryKind =
  | 'prompt'
  | 'provenance'
  | 'turn_progress'
  | 'tool'
  | 'approval'
  | 'steering'
  | 'follow_up'
  | 'mutation'
  | 'command_receipt'
  | 'compaction'
  | 'branch'
  | 'terminal'
  | 'unknown';

export type PiTimelineEntryStatus =
  | 'pending'
  | 'running'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'unknown';

export interface PiTimelineEntry {
  /** 服务端稳定身份（事件 sequence 或 part id），由组合层提供。 */
  readonly id: string;
  readonly kind: PiTimelineEntryKind;
  readonly status: PiTimelineEntryStatus;
  /** 公开、已脱敏的标题；为空时组件使用安全通用文案。 */
  readonly title: string;
  /** 公开、已脱敏的摘要文本；组件按 maxDetailLength 做有界截断。 */
  readonly detail?: string;
  /** 短状态徽标（如“已批准”）。 */
  readonly badge?: string;
  /** approval 条目的协议 part_id；与时间线渲染身份 id 严格分离。 */
  readonly approvalPartId?: string;
}

export interface PiQueuedIntervention {
  /** 组合层提供的稳定 command-facing key，组件不重建。 */
  readonly id: string;
  readonly text: string;
}

export interface PiTerminalSummary {
  readonly status: 'completed' | 'failed' | 'cancelled' | 'closed';
  readonly reasonLabel?: string;
}

export interface PiCommandBusy {
  readonly steer?: boolean;
  readonly followUp?: boolean;
  readonly cancel?: boolean;
}

export interface PiSessionTimelineProps {
  readonly entries: readonly PiTimelineEntry[];
  readonly terminal?: PiTerminalSummary | null;
  readonly queuedSteering?: readonly PiQueuedIntervention[];
  readonly queuedFollowUps?: readonly PiQueuedIntervention[];
  /** reconnect/resync 进行中：队列不是最终状态，不得显示为已完成。 */
  readonly queueSyncing?: boolean;
  /** terminal 或会话不可操作时禁用全部命令。 */
  readonly commandsDisabled?: boolean;
  readonly commandBusy?: PiCommandBusy;
  readonly approvalBusy?: boolean;
  /** 有界渲染：最多展示的最新条数。 */
  readonly maxEntries?: number;
  /** 有界渲染：单条 detail 最大字符数。 */
  readonly maxDetailLength?: number;
  readonly onApprove?: (partId: string, approved: boolean) => void;
  readonly onSteer?: (text: string) => void;
  readonly onFollowUp?: (text: string) => void;
  readonly onCancel?: () => void;
  readonly className?: string;
}

const DEFAULT_MAX_ENTRIES = 200;
const DEFAULT_MAX_DETAIL_LENGTH = 480;

const STATUS_LABELS: Record<PiTimelineEntryStatus, string> = {
  pending: '等待中',
  running: '进行中',
  completed: '完成',
  failed: '失败',
  cancelled: '已取消',
  unknown: '状态未知',
};

const STATUS_TAG_COLORS: Record<PiTimelineEntryStatus, string> = {
  pending: 'warning',
  running: 'processing',
  completed: 'success',
  failed: 'error',
  cancelled: 'default',
  unknown: 'default',
};

function entryIcon(entry: PiTimelineEntry) {
  if (entry.status === 'running') return <LoadingOutlined spin aria-hidden />;
  switch (entry.kind) {
    case 'prompt':
      return <UserOutlined aria-hidden />;
    case 'provenance':
      return <FolderOpenOutlined aria-hidden />;
    case 'tool':
      return <ToolOutlined aria-hidden />;
    case 'approval':
      return <SafetyCertificateOutlined aria-hidden />;
    case 'steering':
      return <CommentOutlined aria-hidden />;
    case 'follow_up':
      return <MessageOutlined aria-hidden />;
    case 'mutation':
      return <FileDoneOutlined aria-hidden />;
    case 'command_receipt':
      return <CodeOutlined aria-hidden />;
    case 'compaction':
      return <CompressOutlined aria-hidden />;
    case 'branch':
      return <BranchesOutlined aria-hidden />;
    case 'terminal':
      return <StopOutlined aria-hidden />;
    default:
      return <ClockCircleOutlined aria-hidden />;
  }
}

function clampText(value: string, maxLength: number): string {
  if (value.length <= maxLength) return value;
  return `${value.slice(0, maxLength)}…`;
}

function ApprovalBlock({
  entry,
  busy,
  onApprove,
}: {
  entry: PiTimelineEntry;
  busy?: boolean;
  onApprove?: (partId: string, approved: boolean) => void;
}) {
  const [decided, setDecided] = useState<boolean | null>(null);
  const [submissionFailed, setSubmissionFailed] = useState(false);
  const title = entry.title.trim() || '等待审批';
  const approvalPartId = entry.approvalPartId?.trim() || null;

  if (entry.status === 'unknown') {
    return (
      <div className={styles.approval}>
        <strong>{title}</strong>
        <span className={styles.approvalUnknown}>审批状态未知，请等待状态恢复后再操作</span>
      </div>
    );
  }

  if (entry.status !== 'pending') {
    return (
      <div className={styles.approval}>
        <strong>{title}</strong>
        {entry.badge ? <Tag color="success">{entry.badge}</Tag> : null}
      </div>
    );
  }

  if (!approvalPartId) {
    return (
      <div className={styles.approval}>
        <strong>{title}</strong>
        <span className={styles.approvalUnknown}>审批目标缺失，请等待状态恢复后再操作</span>
      </div>
    );
  }

  if (decided !== null) {
    return (
      <div className={styles.approval}>
        <strong>{title}</strong>
        <span className={styles.approvalDecided}>
          已提交审批决定（{decided ? '批准' : '拒绝'}），等待会话继续
        </span>
      </div>
    );
  }

  return (
    <div className={styles.approval}>
      <strong>{title}</strong>
      {entry.detail ? <p className={styles.approvalDetail}>{entry.detail}</p> : null}
      {submissionFailed ? (
        <span className={styles.approvalUnknown} role="alert">
          审批决定未能提交，请重试
        </span>
      ) : null}
      {onApprove ? (
        <div className={styles.approvalActions}>
          <Button
            size="small"
            type="primary"
            disabled={busy}
            onClick={() => {
              if (busy) return;
              try {
                onApprove(approvalPartId, true);
                setSubmissionFailed(false);
                setDecided(true);
              } catch {
                setSubmissionFailed(true);
              }
            }}
          >
            批准
          </Button>
          <Button
            size="small"
            danger
            disabled={busy}
            onClick={() => {
              if (busy) return;
              try {
                onApprove(approvalPartId, false);
                setSubmissionFailed(false);
                setDecided(false);
              } catch {
                setSubmissionFailed(true);
              }
            }}
          >
            拒绝
          </Button>
        </div>
      ) : null}
    </div>
  );
}

const TimelineRow = memo(function TimelineRow({
  entry,
  maxDetailLength,
  approvalBusy,
  onApprove,
}: {
  entry: PiTimelineEntry;
  maxDetailLength: number;
  approvalBusy?: boolean;
  onApprove?: (partId: string, approved: boolean) => void;
}) {
  return (
    <li className={styles.item} data-entry-id={entry.id} data-kind={entry.kind}>
      <span className={styles.icon}>{entryIcon(entry)}</span>
      <div className={styles.body}>
        {entry.kind === 'approval' ? (
          <ApprovalBlock entry={entry} busy={approvalBusy} onApprove={onApprove} />
        ) : (
          <>
            <div className={styles.heading}>
              <strong>{entry.title.trim() || '会话事件'}</strong>
              {entry.status !== 'unknown' ? (
                <Tag color={STATUS_TAG_COLORS[entry.status]}>{STATUS_LABELS[entry.status]}</Tag>
              ) : null}
              {entry.badge ? <Tag>{entry.badge}</Tag> : null}
            </div>
            {entry.detail ? (
              <div className={styles.detail} data-testid={`timeline-detail-${entry.id}`}>
                {clampText(entry.detail, maxDetailLength)}
              </div>
            ) : null}
          </>
        )}
      </div>
    </li>
  );
});

const TERMINAL_LABELS: Record<PiTerminalSummary['status'], string> = {
  completed: '会话已完成',
  failed: '会话执行失败',
  cancelled: '会话已取消',
  closed: '会话已关闭',
};

function terminalIcon(status: PiTerminalSummary['status']) {
  if (status === 'completed') return <CheckCircleOutlined aria-hidden />;
  if (status === 'failed') return <WarningOutlined aria-hidden />;
  return <StopOutlined aria-hidden />;
}

function QueueGroup({
  group,
  label,
  items,
  maxDetailLength,
}: {
  group: 'steering' | 'follow_up';
  label: string;
  items: readonly PiQueuedIntervention[];
  maxDetailLength: number;
}) {
  if (items.length === 0) return null;
  return (
    <div className={styles.queue} data-queue-group={group}>
      <div className={styles.queueHeader}>{label}</div>
      <ul className={styles.queueList}>
        {items.map((item) => (
          <li key={item.id} data-queue-id={item.id}>
            {clampText(item.text, maxDetailLength)}
          </li>
        ))}
      </ul>
    </div>
  );
}

export default function PiSessionTimeline({
  entries,
  terminal = null,
  queuedSteering = [],
  queuedFollowUps = [],
  queueSyncing = false,
  commandsDisabled = false,
  commandBusy,
  approvalBusy = false,
  maxEntries = DEFAULT_MAX_ENTRIES,
  maxDetailLength = DEFAULT_MAX_DETAIL_LENGTH,
  onApprove,
  onSteer,
  onFollowUp,
  onCancel,
  className,
}: PiSessionTimelineProps) {
  // 稳定身份去重（receipt/event 重放不产生重复 UI），保持组合层给定顺序，不重排。
  const deduped = useMemo(() => {
    const seen = new Set<string>();
    const result: PiTimelineEntry[] = [];
    for (const item of entries) {
      if (seen.has(item.id)) continue;
      seen.add(item.id);
      result.push(item);
    }
    return result;
  }, [entries]);

  const boundedMaxEntries = Math.max(1, maxEntries);
  const collapsed = Math.max(0, deduped.length - boundedMaxEntries);
  const visible = collapsed > 0 ? deduped.slice(collapsed) : deduped;

  const [mode, setMode] = useState<'steering' | 'follow_up'>('steering');
  const [draft, setDraft] = useState('');
  const effectiveCommandsDisabled = commandsDisabled || terminal !== null;
  const activeHandler = mode === 'steering' ? onSteer : onFollowUp;
  const modeBusy = mode === 'steering' ? commandBusy?.steer : commandBusy?.followUp;
  const submitDisabled = effectiveCommandsDisabled || Boolean(modeBusy) || !activeHandler;

  const submit = () => {
    const text = draft.trim();
    if (!text || submitDisabled || !activeHandler) return;
    activeHandler(text);
    setDraft('');
  };

  const showComposer = Boolean(onSteer || onFollowUp || onCancel);
  const hasQueues = queuedSteering.length > 0 || queuedFollowUps.length > 0;

  return (
    <section
      className={`${styles.timeline} ${className || ''}`.trim()}
      aria-label="Pi 会话时间线"
    >
      {collapsed > 0 ? (
        <div className={styles.collapsedNotice}>已折叠 {collapsed} 条较早事件</div>
      ) : null}

      {visible.length > 0 ? (
        <ul className={styles.list} aria-label="会话事件">
          {visible.map((item) => (
            <TimelineRow
              key={item.id}
              entry={item}
              maxDetailLength={maxDetailLength}
              approvalBusy={approvalBusy || effectiveCommandsDisabled}
              onApprove={onApprove}
            />
          ))}
        </ul>
      ) : (
        <p className={styles.empty}>暂无会话事件</p>
      )}

      {hasQueues ? (
        <div className={styles.queues}>
          {queueSyncing ? (
            <div className={styles.queueSyncing}>队列同步中，以恢复后的最新快照为准</div>
          ) : null}
          <QueueGroup
            group="steering"
            label="已排队引导"
            items={queuedSteering}
            maxDetailLength={maxDetailLength}
          />
          <QueueGroup
            group="follow_up"
            label="已排队追问"
            items={queuedFollowUps}
            maxDetailLength={maxDetailLength}
          />
        </div>
      ) : null}

      {terminal ? (
        <div className={styles.terminal} role="status" data-terminal-status={terminal.status}>
          {terminalIcon(terminal.status)}
          {TERMINAL_LABELS[terminal.status]}
          {terminal.reasonLabel ? `：${terminal.reasonLabel}` : ''}
        </div>
      ) : null}

      {showComposer ? (
        <div className={styles.composer}>
          <Segmented
            size="small"
            value={mode}
            disabled={effectiveCommandsDisabled}
            onChange={(value) => setMode(value as 'steering' | 'follow_up')}
            options={[
              { value: 'steering', label: '插入引导' },
              { value: 'follow_up', label: '追加追问' },
            ]}
          />
          <div className={styles.composerRow}>
            <Input
              size="small"
              aria-label="插入引导或追问"
              placeholder={mode === 'steering' ? '引导当前执行方向' : '排队一条追问'}
              value={draft}
              disabled={effectiveCommandsDisabled}
              maxLength={2_000}
              onChange={(event) => setDraft(event.target.value)}
              onPressEnter={submit}
            />
            <Button size="small" type="primary" disabled={submitDisabled} onClick={submit}>
              发送
            </Button>
            {onCancel ? (
              <Button
                size="small"
                danger
                disabled={effectiveCommandsDisabled || Boolean(commandBusy?.cancel)}
                onClick={() => {
                  if (effectiveCommandsDisabled || commandBusy?.cancel) return;
                  onCancel();
                }}
              >
                停止当前任务
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}
    </section>
  );
}
