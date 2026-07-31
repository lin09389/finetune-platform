/**
 * 共享格式化工具：时间/字节/时长的统一收口。
 * 页面与组件不要再各自定义 formatTime / formatBytes / formatDuration。
 */

/** 格式化为 HH:mm 时钟时间（zh-CN），无值时返回空串。 */
export function formatClockTime(timeStr?: string): string {
  if (!timeStr) return '';
  return new Date(timeStr).toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
  });
}

/** 格式化为完整本地日期时间（zh-CN），无值时返回 fallback。 */
export function formatDateTime(timeStr?: string, fallback = '未知'): string {
  if (!timeStr) return fallback;
  return new Date(timeStr).toLocaleString('zh-CN');
}

/** 格式化为相对时间（刚刚 / N分钟前 / N小时前 / N天前），超过 7 天回退为日期。 */
export function formatRelativeTime(timestamp: number): string {
  const date = new Date(timestamp);
  const diff = Date.now() - date.getTime();
  const minutes = Math.floor(diff / 60000);
  const hours = Math.floor(diff / 3600000);
  const days = Math.floor(diff / 86400000);

  if (minutes < 1) return '刚刚';
  if (minutes < 60) return `${minutes}分钟前`;
  if (hours < 24) return `${hours}小时前`;
  if (days < 7) return `${days}天前`;
  return date.toLocaleDateString('zh-CN');
}

/** 格式化字节数为 B / KB / MB。 */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

/**
 * 格式化秒数为 "Xs" 或 "Xm Ys"。
 * padSeconds 为 true 时秒数补零（如 "3m 05s"）。
 */
export function formatDurationSeconds(seconds: number, padSeconds = false): string {
  const whole = Math.round(seconds);
  if (whole < 60) return `${whole}s`;
  const minutes = Math.floor(whole / 60);
  const rest = whole % 60;
  return `${minutes}m ${padSeconds ? rest.toString().padStart(2, '0') : rest}s`;
}

/** 格式化自 startTime（毫秒时间戳）以来的耗时，无值时返回 "0s"。 */
export function formatElapsedSince(startTime: number | null): string {
  if (!startTime) return '0s';
  return formatDurationSeconds(Math.floor((Date.now() - startTime) / 1000));
}
