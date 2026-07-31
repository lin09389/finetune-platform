import React from 'react';
import styles from './SectionTitle.module.css';

export type SectionTitleVariant = 'body' | 'eyebrow';

interface SectionTitleProps {
  children: React.ReactNode;
  /** body：卡片内 14px 正文标题；eyebrow：大写小字距导航式分区标题 */
  variant?: SectionTitleVariant;
  /** 渲染的语义标签，默认 div */
  as?: 'div' | 'span' | 'h3';
  style?: React.CSSProperties;
  className?: string;
}

/**
 * 分区标题共享组件。
 * 收敛 MemoryPage / ProjectContext（body 档）与 Dashboard（eyebrow 档）
 * 三处重复的 sectionTitle 样式，样式值全部来自 variables.css 令牌。
 */
const SectionTitle: React.FC<SectionTitleProps> = ({
  children,
  variant = 'body',
  as: Tag = 'div',
  style,
  className = '',
}) => (
  <Tag className={`${styles.title} ${styles[variant]} ${className}`} style={style}>
    {children}
  </Tag>
);

export default SectionTitle;
