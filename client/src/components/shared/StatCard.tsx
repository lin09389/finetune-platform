import React from 'react';
import styles from './StatCard.module.css';

export type StatCardTone = 'default' | 'success' | 'warning' | 'error' | 'purple' | 'cyan';

interface StatCardProps {
  icon: React.ReactNode;
  label: React.ReactNode;
  value: React.ReactNode;
  suffix?: React.ReactNode;
  tone?: StatCardTone;
  valueStyle?: React.CSSProperties;
  className?: string;
}

/**
 * StatCard — 页面顶部统计卡的统一实现。
 *
 * 收敛自 HeartbeatPage / CUAControl / MCPTools / GatewayPage 各自的
 * statCard 样式副本：纸质卡片 + 左侧色块图标 + label/value（可选 suffix）。
 * 布局列数由页面侧的 statsRow 栅格控制，本组件只负责单卡。
 */
const StatCard: React.FC<StatCardProps> = ({
  icon,
  label,
  value,
  suffix,
  tone = 'default',
  valueStyle,
  className = '',
}) => (
  <div className={`${styles.statCard} ${className}`}>
    <div className={`${styles.statIcon} ${styles[`tone-${tone}`]}`}>{icon}</div>
    <div className={styles.statInfo}>
      <div className={styles.statLabel}>{label}</div>
      <div className={styles.statValue} style={valueStyle}>
        {value}
        {suffix != null && <span className={styles.statSuffix}>{suffix}</span>}
      </div>
    </div>
  </div>
);

export default StatCard;
