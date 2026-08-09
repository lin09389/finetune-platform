import {
  BgColorsOutlined,
  BlockOutlined,
  CheckCircleOutlined,
  FieldTimeOutlined,
  FontSizeOutlined,
  HighlightOutlined,
  InboxOutlined,
  LayoutOutlined,
  PlayCircleOutlined,
  RocketOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons';
import { Alert, Button, Input, Progress, Segmented, Switch, Tag, Tooltip } from 'antd';
import React from 'react';
import AnimatedLayout from '../components/shared/AnimatedLayout';
import EmptyState from '../components/shared/EmptyState';
import GlassCard from '../components/shared/GlassCard';
import LoadingState from '../components/shared/LoadingState';
import SectionTitle from '../components/shared/SectionTitle';
import StatCard from '../components/shared/StatCard';
import StatusBadge from '../components/shared/StatusBadge';

/* ---------- 展示数据 ---------- */

const primaryScale = [
  { token: '--primary-50', var: 'var(--primary-50)' },
  { token: '--primary-100', var: 'var(--primary-100)' },
  { token: '--primary-200', var: 'var(--primary-200)' },
  { token: '--primary-300', var: 'var(--primary-300)' },
  { token: '--primary-400', var: 'var(--primary-400)' },
  { token: '--primary-500', var: 'var(--primary-500)' },
  { token: '--primary-600', var: 'var(--primary-600)' },
  { token: '--primary-700', var: 'var(--primary-700)' },
  { token: '--primary-800', var: 'var(--primary-800)' },
  { token: '--primary-900', var: 'var(--primary-900)' },
];

const neutralScale = [
  { token: '--neutral-50', var: 'var(--neutral-50)' },
  { token: '--neutral-100', var: 'var(--neutral-100)' },
  { token: '--neutral-200', var: 'var(--neutral-200)' },
  { token: '--neutral-300', var: 'var(--neutral-300)' },
  { token: '--neutral-400', var: 'var(--neutral-400)' },
  { token: '--neutral-500', var: 'var(--neutral-500)' },
  { token: '--neutral-600', var: 'var(--neutral-600)' },
  { token: '--neutral-700', var: 'var(--neutral-700)' },
  { token: '--neutral-800', var: 'var(--neutral-800)' },
  { token: '--neutral-900', var: 'var(--neutral-900)' },
];

const semanticColors = [
  { label: 'Accent', token: '--accent-primary', var: 'var(--accent-primary)' },
  { label: 'Accent Hover', token: '--accent-secondary', var: 'var(--accent-secondary)' },
  { label: 'Success', token: '--success', var: 'var(--success)' },
  { label: 'Warning', token: '--warning', var: 'var(--warning)' },
  { label: 'Error', token: '--error', var: 'var(--error)' },
  { label: 'Info', token: '--info', var: 'var(--info)' },
];

const bgScale = [
  { label: 'Primary', token: '--bg-primary', var: 'var(--bg-primary)' },
  { label: 'Secondary', token: '--bg-secondary', var: 'var(--bg-secondary)' },
  { label: 'Elevated', token: '--bg-elevated', var: 'var(--bg-elevated)' },
  { label: 'Hover', token: '--bg-hover', var: 'var(--bg-hover)' },
  { label: 'Active', token: '--bg-active', var: 'var(--bg-active)' },
];

const textScale = [
  { label: 'Primary', token: '--text-primary', var: 'var(--text-primary)' },
  { label: 'Secondary', token: '--text-secondary', var: 'var(--text-secondary)' },
  { label: 'Tertiary', token: '--text-tertiary', var: 'var(--text-tertiary)' },
  { label: 'Disabled', token: '--text-disabled', var: 'var(--text-disabled)' },
];

const spacingScale = [0, 1, 2, 3, 4, 5, 6, 8, 10, 12, 16];

const radiusScale = [
  { label: 'sm', token: '--radius-sm', value: '8px' },
  { label: 'md', token: '--radius-md', value: '12px' },
  { label: 'base', token: '--radius', value: '16px' },
  { label: 'lg', token: '--radius-lg', value: '16px' },
  { label: 'xl', token: '--radius-xl', value: '20px' },
  { label: '2xl', token: '--radius-2xl', value: '24px' },
];

const shadowScale = [
  { label: '2xs', token: '--shadow-2xs' },
  { label: 'xs', token: '--shadow-xs' },
  { label: 'sm', token: '--shadow-sm' },
  { label: 'md', token: '--shadow-md' },
  { label: 'lg', token: '--shadow-lg' },
  { label: 'xl', token: '--shadow-xl' },
  { label: '2xl', token: '--shadow-2xl' },
];

const typeScale = [
  { label: 'xs', token: '--text-xs', cls: 'text-xs' },
  { label: 'sm', token: '--text-sm', cls: 'text-sm' },
  { label: 'base', token: '--text-base', cls: 'text-base' },
  { label: 'lg', token: '--text-lg', cls: 'text-lg' },
  { label: 'xl', token: '--text-xl', cls: 'text-xl' },
  { label: '2xl', token: '--text-2xl', cls: 'text-2xl' },
  { label: '3xl', token: '--text-3xl', cls: 'text-3xl' },
  { label: '4xl', token: '--text-4xl', cls: 'text-4xl' },
];

const motionDurations = [
  { label: 'fast', value: '0.1s', use: '微交互即时反馈' },
  { label: 'base', value: '0.16s', use: '默认过渡（颜色/阴影/位移）' },
  { label: 'slow', value: '0.24s', use: '卡片悬停、表面抬升' },
  { label: 'slower', value: '0.4s', use: '主题切换、面板展开' },
];

/* ---------- 展示用小组件 ---------- */

const SectionHeading: React.FC<{
  icon: React.ReactNode;
  title: string;
  en?: string;
}> = ({ icon, title, en }) => (
  <div className="flex items-center gap-3 mb-6">
    <div
      className="w-9 h-9 rounded-lg flex items-center justify-center text-[18px]"
      style={{
        background: 'color-mix(in srgb, var(--accent-primary) 12%, transparent)',
        color: 'var(--accent-primary)',
        border: '1px solid color-mix(in srgb, var(--accent-primary) 20%, transparent)',
      }}
    >
      {icon}
    </div>
    <div>
      <h2
        className="text-2xl font-semibold text-text-primary m-0"
        style={{ fontFamily: 'var(--font-display)', letterSpacing: 'var(--tracking-tight)' }}
      >
        {title}
      </h2>
      {en && <span className="text-xs text-text-tertiary uppercase tracking-wider">{en}</span>}
    </div>
  </div>
);

const Swatch: React.FC<{
  token: string;
  varValue: string;
  label?: string;
}> = ({ token, varValue, label }) => (
  <Tooltip title={token}>
    <div
      className="rounded-lg overflow-hidden border"
      style={{
        borderColor: 'color-mix(in srgb, var(--border-color) 60%, transparent)',
        background: 'var(--bg-secondary)',
      }}
    >
      <div style={{ background: varValue, height: 56 }} />
      <div className="px-2 py-1.5">
        <div className="text-[11px] font-semibold text-text-primary truncate">
          {label || token.replace('--', '').replace('primary-', 'p').replace('neutral-', 'n')}
        </div>
        <div className="text-[10px] text-text-tertiary truncate font-mono">{token}</div>
      </div>
    </div>
  </Tooltip>
);

/* ---------- 主页面 ---------- */

const DesignSystem: React.FC = () => {
  return (
    <AnimatedLayout>
      <div className="max-w-6xl mx-auto px-6 py-12 space-y-16">
        {/* Header */}
        <section className="space-y-4">
          <div
            className="inline-flex items-center gap-2 px-3 py-1 rounded-full text-xs font-bold uppercase tracking-wider"
            style={{
              background: 'color-mix(in srgb, var(--accent-primary) 10%, transparent)',
              color: 'var(--accent-primary)',
              border: '1px solid color-mix(in srgb, var(--accent-primary) 22%, transparent)',
            }}
          >
            <ThunderboltOutlined /> Design System
          </div>
          <h1
            className="text-4xl md:text-5xl font-semibold text-text-primary tracking-tight m-0"
            style={{ fontFamily: 'var(--font-display)' }}
          >
            视觉语言与交互规范
          </h1>
          <p className="text-lg text-text-secondary max-w-2xl m-0 leading-relaxed">
            基于「纸质编辑感」(Paper Editorial) 的暖色设计系统 —— 以衬线展示字体、terra-cotta
            强调色与分层暖阴影， 营造如精美排印书页般的安静、可读、高级的界面质感。
          </p>
          <div className="flex flex-wrap gap-2 pt-2">
            <Tag color="green">WCAG AA 对比度</Tag>
            <Tag color="blue">双主题（浅 / 深）</Tag>
            <Tag color="orange">流体字号</Tag>
            <Tag>4px 间距节奏</Tag>
            <Tag>reduced-motion 支持</Tag>
          </div>
        </section>

        {/* 排版系统 */}
        <section>
          <SectionHeading icon={<FontSizeOutlined />} title="排版系统" en="Typography" />
          <GlassCard noHover>
            <div className="space-y-8">
              {/* 字体族 */}
              <div>
                <SectionTitle variant="eyebrow">字体族 · Font Families</SectionTitle>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mt-3">
                  <div
                    className="p-4 rounded-lg border"
                    style={{ borderColor: 'var(--border-color)', background: 'var(--bg-elevated)' }}
                  >
                    <div className="text-xs text-text-tertiary mb-1 font-mono">--font-display</div>
                    <div
                      className="text-2xl"
                      style={{ fontFamily: 'var(--font-display)', fontWeight: 600 }}
                    >
                      Newsreader 展示标题 Aa
                    </div>
                  </div>
                  <div
                    className="p-4 rounded-lg border"
                    style={{ borderColor: 'var(--border-color)', background: 'var(--bg-elevated)' }}
                  >
                    <div className="text-xs text-text-tertiary mb-1 font-mono">--font-serif</div>
                    <div
                      className="text-xl"
                      style={{ fontFamily: 'var(--font-serif)', lineHeight: 1.6 }}
                    >
                      Lora 阅读正文，宽松行距以提升长文可读性。
                    </div>
                  </div>
                  <div
                    className="p-4 rounded-lg border"
                    style={{ borderColor: 'var(--border-color)', background: 'var(--bg-elevated)' }}
                  >
                    <div className="text-xs text-text-tertiary mb-1 font-mono">--font-sans</div>
                    <div
                      className="text-xl"
                      style={{ fontFamily: 'var(--font-sans)', fontWeight: 500 }}
                    >
                      Poppins UI 控件与正文 Aa
                    </div>
                  </div>
                  <div
                    className="p-4 rounded-lg border"
                    style={{ borderColor: 'var(--border-color)', background: 'var(--bg-elevated)' }}
                  >
                    <div className="text-xs text-text-tertiary mb-1 font-mono">--font-mono</div>
                    <div className="text-xl font-mono">{'Geist Mono code 0123 {}'}</div>
                  </div>
                </div>
              </div>

              {/* 流体字号阶梯 */}
              <div>
                <SectionTitle variant="eyebrow">流体字号阶梯 · Fluid Type Scale</SectionTitle>
                <div className="mt-3 space-y-2">
                  {typeScale.map((item) => (
                    <div
                      key={item.label}
                      className="flex items-baseline gap-4 py-2 border-b"
                      style={{
                        borderColor: 'color-mix(in srgb, var(--border-color) 50%, transparent)',
                      }}
                    >
                      <span className="text-xs font-mono text-text-tertiary w-16 shrink-0">
                        {item.label}
                      </span>
                      <span className={`text-text-primary ${item.cls}`} style={{ fontWeight: 600 }}>
                        排印之美 The quick brown
                      </span>
                      <span className="text-[10px] text-text-tertiary font-mono ml-auto hidden md:inline">
                        {item.token}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          </GlassCard>
        </section>

        {/* 色彩体系 */}
        <section>
          <SectionHeading icon={<BgColorsOutlined />} title="色彩体系" en="Color System" />
          <div className="space-y-6">
            {/* 强调色 + 功能色 */}
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">强调色与功能色 · Accent & Semantic</SectionTitle>
              <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3 mt-3">
                {semanticColors.map((c) => (
                  <Swatch key={c.token} token={c.token} varValue={c.var} label={c.label} />
                ))}
              </div>
            </GlassCard>

            {/* 主色阶 */}
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">Terra-cotta 主色阶 · Primary Scale</SectionTitle>
              <div className="grid grid-cols-5 md:grid-cols-10 gap-2 mt-3">
                {primaryScale.map((c) => (
                  <Swatch key={c.token} token={c.token} varValue={c.var} />
                ))}
              </div>
            </GlassCard>

            {/* 中性色阶 */}
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">暖灰中性色阶 · Neutral Scale</SectionTitle>
              <div className="grid grid-cols-5 md:grid-cols-10 gap-2 mt-3">
                {neutralScale.map((c) => (
                  <Swatch key={c.token} token={c.token} varValue={c.var} />
                ))}
              </div>
            </GlassCard>

            {/* 背景与文字色阶 */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
              <GlassCard noHover>
                <SectionTitle variant="eyebrow">背景色阶 · Background</SectionTitle>
                <div className="space-y-2 mt-3">
                  {bgScale.map((c) => (
                    <div
                      key={c.token}
                      className="flex items-center gap-3 p-2 rounded-md"
                      style={{ background: c.var, border: '1px solid var(--border-color)' }}
                    >
                      <span className="text-xs font-mono text-text-primary">{c.label}</span>
                      <span className="text-[10px] font-mono text-text-tertiary ml-auto">
                        {c.token}
                      </span>
                    </div>
                  ))}
                </div>
              </GlassCard>
              <GlassCard noHover>
                <SectionTitle variant="eyebrow">文字色阶 · Text</SectionTitle>
                <div className="space-y-2 mt-3">
                  {textScale.map((c) => (
                    <div
                      key={c.token}
                      className="flex items-center gap-3 p-2 rounded-md"
                      style={{
                        background: 'var(--bg-elevated)',
                        border: '1px solid var(--border-color)',
                      }}
                    >
                      <span className="text-sm font-medium" style={{ color: c.var }}>
                        {c.label} 文字示例
                      </span>
                      <span className="text-[10px] font-mono text-text-tertiary ml-auto">
                        {c.token}
                      </span>
                    </div>
                  ))}
                </div>
              </GlassCard>
            </div>
          </div>
        </section>

        {/* 间距与圆角 */}
        <section>
          <SectionHeading icon={<BlockOutlined />} title="间距与圆角" en="Spacing & Radius" />
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">间距节奏（4px 基准）· Spacing</SectionTitle>
              <div className="mt-3 space-y-2">
                {spacingScale.map((s) => (
                  <div key={s} className="flex items-center gap-3">
                    <span className="text-xs font-mono text-text-tertiary w-16 shrink-0">
                      --space-{s}
                    </span>
                    <div
                      className="rounded-sm"
                      style={{
                        width: `var(--space-${s})`,
                        height: 16,
                        background: 'var(--accent-primary)',
                        minWidth: 2,
                      }}
                    />
                    <span className="text-xs text-text-secondary">{`${s * 4}px`}</span>
                  </div>
                ))}
              </div>
            </GlassCard>
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">圆角阶梯 · Radius</SectionTitle>
              <div className="mt-3 grid grid-cols-2 gap-3">
                {radiusScale.map((r) => (
                  <div
                    key={r.label}
                    className="p-4 flex flex-col items-center gap-2"
                    style={{
                      background: 'var(--bg-elevated)',
                      borderRadius: r.token === '--radius' ? 'var(--radius)' : `var(${r.token})`,
                      border: '1px solid var(--border-color)',
                    }}
                  >
                    <div
                      className="w-12 h-12"
                      style={{
                        background: 'var(--accent-primary)',
                        borderRadius: r.token === '--radius' ? 'var(--radius)' : `var(${r.token})`,
                      }}
                    />
                    <span className="text-xs font-semibold text-text-primary">{r.label}</span>
                    <span className="text-[10px] font-mono text-text-tertiary">{r.value}</span>
                  </div>
                ))}
              </div>
            </GlassCard>
          </div>
        </section>

        {/* 阴影与表面 */}
        <section>
          <SectionHeading icon={<HighlightOutlined />} title="阴影与表面" en="Shadows & Surfaces" />
          <div className="space-y-6">
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">分层暖阴影 · Shadow Elevation</SectionTitle>
              <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-7 gap-4 mt-4">
                {shadowScale.map((s) => (
                  <div key={s.label} className="flex flex-col items-center gap-2">
                    <div
                      className="w-full h-16 rounded-lg"
                      style={{
                        background: 'var(--bg-secondary)',
                        boxShadow: `var(${s.token})`,
                        border: '1px solid var(--border-color)',
                      }}
                    />
                    <span className="text-xs font-semibold text-text-primary">{s.label}</span>
                    <span className="text-[10px] font-mono text-text-tertiary text-center break-all">
                      {s.token}
                    </span>
                  </div>
                ))}
              </div>
            </GlassCard>

            <GlassCard noHover>
              <SectionTitle variant="eyebrow">纸质卡片强度档位 · Paper Card Intensity</SectionTitle>
              <div className="grid grid-cols-1 md:grid-cols-3 gap-4 mt-4">
                <GlassCard intensity="low">
                  <div className="space-y-2">
                    <h3 className="font-semibold text-base text-text-primary m-0">Low</h3>
                    <p className="text-sm text-text-secondary m-0">通透次要容器，阴影最浅。</p>
                  </div>
                </GlassCard>
                <GlassCard intensity="medium">
                  <div className="space-y-2">
                    <h3 className="font-semibold text-base text-text-primary m-0">Medium</h3>
                    <p className="text-sm text-text-secondary m-0">标准纸质卡片，推荐主用。</p>
                  </div>
                </GlassCard>
                <GlassCard intensity="high">
                  <div className="space-y-2">
                    <h3 className="font-semibold text-base text-text-primary m-0">High</h3>
                    <p className="text-sm text-text-secondary m-0">最强景深，用于视觉重心。</p>
                  </div>
                </GlassCard>
              </div>
            </GlassCard>
          </div>
        </section>

        {/* 组件展示 */}
        <section>
          <SectionHeading icon={<PlayCircleOutlined />} title="组件" en="Components" />
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            {/* 按钮 */}
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">按钮体系 · Buttons</SectionTitle>
              <div className="space-y-4 mt-4">
                <div className="flex flex-wrap gap-3">
                  <Button type="primary" icon={<RocketOutlined />}>
                    主操作
                  </Button>
                  <Button>默认</Button>
                  <Button danger>危险</Button>
                  <Button type="dashed">虚线</Button>
                  <Button type="text">文本</Button>
                  <Button type="link">链接</Button>
                </div>
                <div className="flex flex-wrap items-center gap-3">
                  <Button size="small">Small</Button>
                  <Button>Medium</Button>
                  <Button size="large">Large</Button>
                  <Button type="primary" loading>
                    加载中
                  </Button>
                  <Button disabled>禁用</Button>
                </div>
              </div>
            </GlassCard>

            {/* 表单 */}
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">表单控件 · Form Controls</SectionTitle>
              <div className="space-y-3 mt-4">
                <Input aria-label="标准输入示例" placeholder="标准输入" />
                <Input aria-label="错误输入示例" status="error" placeholder="错误状态" />
                <div className="flex items-center gap-4">
                  <Switch aria-label="开关示例" defaultChecked />
                  <Segmented aria-label="时间范围示例" options={['日', '周', '月']} />
                </div>
              </div>
            </GlassCard>

            {/* 状态徽章 */}
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">状态徽章 · Status Badges</SectionTitle>
              <div className="flex flex-wrap gap-2 mt-4">
                <StatusBadge status="success" />
                <StatusBadge status="running" />
                <StatusBadge status="pending" />
                <StatusBadge status="warning" />
                <StatusBadge status="error" />
                <StatusBadge status="stopped" />
                <StatusBadge status="cancelled" />
              </div>
            </GlassCard>

            {/* 统计卡 + 进度 */}
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">统计与进度 · Stats & Progress</SectionTitle>
              <div className="grid grid-cols-2 gap-3 mt-4">
                <StatCard
                  icon={<RocketOutlined />}
                  label="训练任务"
                  value="12"
                  suffix="个"
                  tone="default"
                />
                <StatCard
                  icon={<CheckCircleOutlined />}
                  label="完成率"
                  value="94"
                  suffix="%"
                  tone="success"
                />
              </div>
              <div className="mt-4 space-y-3">
                <Progress aria-label="训练进度 68%" percent={68} />
                <Progress aria-label="完成进度 92%" percent={92} status="success" />
              </div>
            </GlassCard>
          </div>
        </section>

        {/* 状态模式 */}
        <section>
          <SectionHeading icon={<InboxOutlined />} title="状态模式" en="State Patterns" />
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">空状态 · Empty</SectionTitle>
              <div className="mt-3" style={{ minHeight: 180 }}>
                <EmptyState type="data" compact description="暂无训练记录" />
              </div>
            </GlassCard>
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">加载状态 · Loading</SectionTitle>
              <div className="mt-3" style={{ minHeight: 180 }}>
                <LoadingState type="skeleton" />
              </div>
            </GlassCard>
            <GlassCard noHover>
              <SectionTitle variant="eyebrow">提示反馈 · Alert</SectionTitle>
              <div className="mt-3 space-y-2">
                <Alert type="success" message="操作成功" showIcon />
                <Alert type="warning" message="请注意配置" showIcon />
                <Alert type="error" message="加载失败" showIcon />
                <Alert type="info" message="提示信息" showIcon />
              </div>
            </GlassCard>
          </div>
        </section>

        {/* 动效系统 */}
        <section>
          <SectionHeading icon={<FieldTimeOutlined />} title="动效系统" en="Motion" />
          <GlassCard noHover>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
              <div>
                <SectionTitle variant="eyebrow">时长阶梯 · Duration</SectionTitle>
                <div className="mt-3 space-y-2">
                  {motionDurations.map((m) => (
                    <div
                      key={m.label}
                      className="flex items-center gap-3 py-2 border-b"
                      style={{
                        borderColor: 'color-mix(in srgb, var(--border-color) 50%, transparent)',
                      }}
                    >
                      <span className="text-sm font-semibold text-text-primary w-16">
                        {m.label}
                      </span>
                      <span className="text-xs font-mono text-text-tertiary w-12">{m.value}</span>
                      <span className="text-xs text-text-secondary">{m.use}</span>
                    </div>
                  ))}
                </div>
              </div>
              <div>
                <SectionTitle variant="eyebrow">缓动曲线 · Easing</SectionTitle>
                <div className="mt-3 space-y-3">
                  <div className="p-3 rounded-md" style={{ background: 'var(--bg-elevated)' }}>
                    <div className="text-xs font-mono text-text-tertiary mb-1">
                      --ease-out / --ease-smooth
                    </div>
                    <div className="text-sm text-text-primary">cubic-bezier(0.16, 1, 0.3, 1)</div>
                    <div className="text-xs text-text-secondary mt-1">
                      极速响应 + 柔和收尾，全站统一。
                    </div>
                  </div>
                  <div className="p-3 rounded-md" style={{ background: 'var(--bg-elevated)' }}>
                    <div className="text-xs font-mono text-text-tertiary mb-1">--ease-in</div>
                    <div className="text-sm text-text-primary">cubic-bezier(0.75, 0, 0.25, 1)</div>
                    <div className="text-xs text-text-secondary mt-1">快速退出，不拖泥带水。</div>
                  </div>
                  <div className="flex gap-2 pt-1">
                    <Tag>reduced-motion 支持</Tag>
                    <Tag>弹簧物理 (spring)</Tag>
                  </div>
                </div>
              </div>
            </div>
          </GlassCard>
        </section>

        {/* 设计原则 */}
        <section>
          <SectionHeading icon={<LayoutOutlined />} title="设计原则" en="Principles" />
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
            {[
              {
                icon: <FontSizeOutlined />,
                title: '编辑感排印',
                desc: '衬线展示标题 + 阅读正文，界面如书页般安静可读。',
              },
              {
                icon: <BgColorsOutlined />,
                title: '暖色纸质',
                desc: 'terra-cotta 强调 + 暖灰中性，避开冷蓝与纯黑。',
              },
              {
                icon: <HighlightOutlined />,
                title: '克制层次',
                desc: '分层暖阴影营造深度，无拟物凹凸、无炫光反射。',
              },
              {
                icon: <ThunderboltOutlined />,
                title: '安静交互',
                desc: '0.16s 统一缓动，反馈即时但不喧宾夺主。',
              },
            ].map((p) => (
              <GlassCard key={p.title} intensity="low" noHover>
                <div className="space-y-2">
                  <div
                    className="w-10 h-10 rounded-lg flex items-center justify-center text-xl"
                    style={{
                      background: 'color-mix(in srgb, var(--accent-primary) 12%, transparent)',
                      color: 'var(--accent-primary)',
                    }}
                  >
                    {p.icon}
                  </div>
                  <h3 className="font-semibold text-base text-text-primary m-0">{p.title}</h3>
                  <p className="text-sm text-text-secondary m-0 leading-relaxed">{p.desc}</p>
                </div>
              </GlassCard>
            ))}
          </div>
        </section>
      </div>
    </AnimatedLayout>
  );
};

export default DesignSystem;
