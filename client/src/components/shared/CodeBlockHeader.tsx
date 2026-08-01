import React, { memo } from 'react';

interface CodeBlockHeaderProps {
  /** 代码语言标签，展示为大写角标 */
  language?: string;
}

/**
 * 代码块头部：三圆点窗口装饰 + 语言标签。
 * 供 ChatMessage 等流式/静态代码块复用，样式与设计令牌对齐。
 */
const CodeBlockHeader: React.FC<CodeBlockHeaderProps> = memo(({ language }) => (
  <div
    style={{
      display: 'flex',
      justifyContent: 'space-between',
      alignItems: 'center',
      padding: '6px 12px',
      color: 'var(--text-secondary)',
      fontSize: 11,
      fontFamily: 'var(--font-mono)',
      borderBottom: '1px solid var(--border-color)',
    }}
  >
    <div style={{ display: 'flex', gap: 4 }}>
      <div style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--border-color)' }} />
      <div style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--border-color)' }} />
      <div style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--border-color)' }} />
    </div>
    <span style={{ fontSize: 9, opacity: 0.6, textTransform: 'uppercase' }}>{language}</span>
  </div>
));

CodeBlockHeader.displayName = 'CodeBlockHeader';

export default CodeBlockHeader;
