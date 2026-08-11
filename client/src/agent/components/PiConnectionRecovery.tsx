import {
  CheckCircleOutlined,
  DisconnectOutlined,
  LoadingOutlined,
  StopOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import { Button, Tag } from 'antd';
import styles from './PiConnectionRecovery.module.css';

/**
 * PiConnectionRecovery 是纯展示组件（Task 15C）。
 *
 * 只展示公开、通用、脱敏的连接/恢复状态：不渲染底层 Error.message，
 * ticket 失败只显示通用的 ticket_unavailable 提示；retry/resync/stop
 * 通过回调 props 暴露给组合层（Task 15D）。
 */

export type PiConnectionPhase =
  | 'idle'
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'resyncing'
  | 'recoverable'
  | 'terminal'
  | 'failed';

export type PiConnectionRecoveryReason =
  | 'gap'
  | 'digest_mismatch'
  | 'invalid_cursor'
  | 'queue_overflow'
  | 'backpressure'
  | 'ticket_unavailable'
  | 'transport_error'
  | 'protocol_error'
  | 'non_retryable_backpressure';

export interface PiConnectionRecoveryProps {
  readonly phase: PiConnectionPhase;
  /** 当前重连尝试次数（reconnecting 时展示）。 */
  readonly attempt?: number | null;
  /** 下一次退避重试的等待毫秒数。 */
  readonly nextRetryDelayMs?: number | null;
  readonly reason?: PiConnectionRecoveryReason | null;
  readonly busy?: boolean;
  readonly onRetry?: () => void;
  readonly onResync?: () => void;
  readonly onStop?: () => void;
  readonly className?: string;
}

const PHASE_LABELS: Record<PiConnectionPhase, string> = {
  idle: '待连接',
  connecting: '正在连接',
  connected: '已连接',
  reconnecting: '连接已断开，正在重连',
  resyncing: '正在重新同步会话状态',
  recoverable: '连接出现可恢复问题',
  terminal: '会话已结束',
  failed: '连接失败',
};

const REASON_LABELS: Record<PiConnectionRecoveryReason, string> = {
  gap: '事件流出现间隙，需要重新同步',
  digest_mismatch: '状态校验不一致，需要重新同步',
  invalid_cursor: '同步游标无效，需要重新同步',
  queue_overflow: '事件队列溢出，需要重新同步',
  backpressure: '事件推送过载，正在降速恢复',
  ticket_unavailable: '连接凭据暂不可用，请稍后重试',
  transport_error: '传输层异常',
  protocol_error: '协议数据异常，需要重新同步',
  non_retryable_backpressure: '事件推送过载且不可自动恢复',
};

function phaseIcon(phase: PiConnectionPhase) {
  if (phase === 'connected') return <CheckCircleOutlined aria-hidden />;
  if (phase === 'connecting' || phase === 'reconnecting' || phase === 'resyncing') {
    return <LoadingOutlined spin aria-hidden />;
  }
  if (phase === 'terminal') return <StopOutlined aria-hidden />;
  if (phase === 'failed' || phase === 'recoverable') return <WarningOutlined aria-hidden />;
  return <DisconnectOutlined aria-hidden />;
}

export default function PiConnectionRecovery({
  phase,
  attempt = null,
  nextRetryDelayMs = null,
  reason = null,
  busy = false,
  onRetry,
  onResync,
  onStop,
  className,
}: PiConnectionRecoveryProps) {
  const statusBits: string[] = [PHASE_LABELS[phase] ?? '连接状态未知'];
  if (phase === 'reconnecting' && typeof attempt === 'number' && attempt > 0) {
    statusBits.push(`第 ${attempt} 次`);
  }
  if (
    phase === 'reconnecting'
    && typeof nextRetryDelayMs === 'number'
    && Number.isFinite(nextRetryDelayMs)
    && nextRetryDelayMs >= 0
  ) {
    statusBits.push(`约 ${Math.max(1, Math.ceil(nextRetryDelayMs / 1000))} 秒后重试`);
  }
  const reasonLabel = reason ? REASON_LABELS[reason] ?? null : null;

  const isTerminal = phase === 'terminal';
  const canRetry = !isTerminal && Boolean(onRetry) && (phase === 'recoverable' || phase === 'failed');
  const canResync =
    !isTerminal && Boolean(onResync) && (phase === 'recoverable' || phase === 'resyncing');
  const canStop = !isTerminal && phase !== 'idle' && Boolean(onStop);

  return (
    <section
      className={`${styles.card} ${className || ''}`.trim()}
      aria-label="连接恢复状态"
    >
      <div className={styles.statusRow} role="status" aria-live="polite">
        <span className={styles.icon}>{phaseIcon(phase)}</span>
        <span className={styles.statusText}>{statusBits.join(' · ')}</span>
        {reasonLabel ? <span className={styles.reason}>{reasonLabel}</span> : null}
        {isTerminal ? <Tag>终态</Tag> : null}
      </div>
      {canRetry || canResync || canStop ? (
        <div className={styles.actions}>
          {canRetry ? (
            <Button
              size="small"
              type="primary"
              disabled={busy}
              aria-busy={busy || undefined}
              onClick={() => {
                if (busy) return;
                onRetry?.();
              }}
            >
              重试连接
            </Button>
          ) : null}
          {canResync ? (
            <Button
              size="small"
              disabled={busy}
              aria-busy={busy || undefined}
              onClick={() => {
                if (busy) return;
                onResync?.();
              }}
            >
              重新同步
            </Button>
          ) : null}
          {canStop ? (
            <Button
              size="small"
              danger
              disabled={busy}
              aria-busy={busy || undefined}
              onClick={() => {
                if (busy) return;
                onStop?.();
              }}
            >
              停止
            </Button>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
