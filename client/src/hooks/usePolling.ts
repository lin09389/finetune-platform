import { useEffect } from 'react';

interface UsePollingOptions {
  /** 为 false 时不启动轮询（含 immediate 首次调用）。默认 true。 */
  enabled?: boolean;
  /** 轮询启动时是否立即执行一次。默认 true。 */
  immediate?: boolean;
  /** 标签页不可见时暂停轮询，恢复可见时立即刷新一次并重启。默认 true。 */
  pauseWhenHidden?: boolean;
}

/**
 * 统一的后端轮询 hook，收口"立即拉取 + setInterval + 清理"三段式重复逻辑。
 * fn 必须是稳定引用（useCallback），fn 变化时轮询会重启（与原手写 effect 语义一致）。
 */
export function usePolling(
  fn: () => void | Promise<unknown>,
  intervalMs: number,
  options: UsePollingOptions = {},
): void {
  const { enabled = true, immediate = true, pauseWhenHidden = true } = options;

  useEffect(() => {
    if (!enabled || intervalMs <= 0) return undefined;

    let timer: ReturnType<typeof setInterval> | null = null;
    const tick = () => {
      void fn();
    };
    const start = () => {
      if (timer === null) timer = setInterval(tick, intervalMs);
    };
    const stop = () => {
      if (timer !== null) {
        clearInterval(timer);
        timer = null;
      }
    };

    if (immediate) tick();
    if (!pauseWhenHidden || document.visibilityState === 'visible') start();

    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        tick();
        start();
      } else {
        stop();
      }
    };
    if (pauseWhenHidden) {
      document.addEventListener('visibilitychange', onVisibilityChange);
    }

    return () => {
      stop();
      if (pauseWhenHidden) {
        document.removeEventListener('visibilitychange', onVisibilityChange);
      }
    };
  }, [fn, intervalMs, enabled, immediate, pauseWhenHidden]);
}
