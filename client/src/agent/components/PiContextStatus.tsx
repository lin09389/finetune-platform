import {
  AimOutlined,
  BookOutlined,
  CompressOutlined,
  DatabaseOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import { Button, Progress, Tag } from 'antd';
import styles from './PiContextStatus.module.css';

/**
 * PiContextStatus 是纯展示组件（Task 15C）。
 *
 * 所有事实由组合层（Task 15D）以显式 view model 传入；组件不解析
 * Record<string, unknown> 的 projection，不调用 hook/controller，
 * 不展示 provider secret、Runtime Token、ticket 或私有绝对路径。
 */

export type PiProjectionFreshness = 'authoritative' | 'resyncing' | 'stale';

export interface PiContextGoal {
  readonly title: string;
  readonly detail?: string;
}

export interface PiContextProvenance {
  /** 工作区的公开显示名（非绝对路径）。 */
  readonly workspaceLabel?: string | null;
  readonly resources?: readonly string[];
  readonly skills?: readonly string[];
}

export interface PiContextUsage {
  /** 缺失时为 null；组件显示“未知”，不伪造 0。 */
  readonly usedTokens: number | null;
  readonly limitTokens: number | null;
}

export interface PiCompactionSummary {
  readonly count: number | null;
  readonly lastLabel?: string | null;
}

export interface PiContextStatusProps {
  readonly goal?: PiContextGoal | null;
  readonly provenance?: PiContextProvenance | null;
  readonly contextUsage?: PiContextUsage | null;
  readonly compaction?: PiCompactionSummary | null;
  readonly freshness: PiProjectionFreshness;
  readonly compactBusy?: boolean;
  readonly compactDisabled?: boolean;
  readonly onCompact?: (customInstructions?: string) => void;
  readonly className?: string;
}

const NEAR_LIMIT_RATIO = 0.8;

const FRESHNESS: Record<PiProjectionFreshness, { label: string; color: string }> = {
  authoritative: { label: '权威快照', color: 'success' },
  resyncing: { label: '重新同步中', color: 'processing' },
  stale: { label: '状态待恢复', color: 'warning' },
};

export default function PiContextStatus({
  goal = null,
  provenance = null,
  contextUsage = null,
  compaction = null,
  freshness,
  compactBusy = false,
  compactDisabled = false,
  onCompact,
  className,
}: PiContextStatusProps) {
  const freshnessInfo = FRESHNESS[freshness] ?? FRESHNESS.stale;
  const used = contextUsage?.usedTokens ?? null;
  const limit = contextUsage?.limitTokens ?? null;
  const hasUsage =
    typeof used === 'number'
    && Number.isFinite(used)
    && typeof limit === 'number'
    && Number.isFinite(limit)
    && limit > 0;
  const ratio = hasUsage ? Math.min(1, Math.max(0, used / limit)) : null;
  const nearLimit = ratio !== null && ratio >= NEAR_LIMIT_RATIO;

  const resources = provenance?.resources ?? [];
  const skills = provenance?.skills ?? [];

  return (
    <section
      className={`${styles.card} ${className || ''}`.trim()}
      aria-label="Pi 上下文状态"
    >
      <div className={styles.row}>
        <DatabaseOutlined aria-hidden />
        <span>投影状态</span>
        <Tag color={freshnessInfo.color}>{freshnessInfo.label}</Tag>
      </div>

      <div className={styles.row}>
        <AimOutlined aria-hidden />
        <span>当前目标</span>
        <strong className={styles.value}>{goal?.title?.trim() || '目标未提供'}</strong>
      </div>
      {goal?.detail ? <p className={styles.goalDetail}>{goal.detail}</p> : null}

      <div className={styles.row}>
        <BookOutlined aria-hidden />
        <span>来源</span>
        <span className={styles.chips}>
          {provenance?.workspaceLabel ? <Tag>{provenance.workspaceLabel}</Tag> : null}
          {resources.map((resource) => (
            <Tag key={`resource-${resource}`}>{resource}</Tag>
          ))}
          {skills.map((skill) => (
            <Tag key={`skill-${skill}`} color="blue">
              {skill}
            </Tag>
          ))}
          {!provenance?.workspaceLabel && resources.length === 0 && skills.length === 0 ? (
            <span className={styles.unknown}>未知</span>
          ) : null}
        </span>
      </div>

      <div className={styles.row}>
        <WarningOutlined aria-hidden />
        <span>上下文用量</span>
        {hasUsage && ratio !== null ? (
          <span className={styles.usage}>
            <Progress
              percent={Math.round(ratio * 100)}
              size="small"
              status={nearLimit ? 'exception' : 'normal'}
              aria-label="上下文用量"
            />
            <span className={styles.usageText}>
              {used} / {limit}
            </span>
            {nearLimit ? <Tag color="warning">接近上下文上限</Tag> : null}
          </span>
        ) : (
          <span className={styles.unknown}>未知</span>
        )}
      </div>

      <div className={styles.row}>
        <CompressOutlined aria-hidden />
        <span>上下文压缩</span>
        <span className={styles.compaction}>
          <strong className={styles.value}>
            {compaction && typeof compaction.count === 'number'
              ? `已完成 ${compaction.count} 次`
              : '未知'}
          </strong>
          {compaction?.lastLabel ? (
            <span className={styles.unknown}>{compaction.lastLabel}</span>
          ) : null}
          {onCompact ? (
            <Button
              size="small"
              disabled={compactDisabled || compactBusy}
              aria-busy={compactBusy || undefined}
              onClick={() => {
                if (compactDisabled || compactBusy) return;
                onCompact();
              }}
            >
              压缩上下文
            </Button>
          ) : null}
        </span>
      </div>
    </section>
  );
}
