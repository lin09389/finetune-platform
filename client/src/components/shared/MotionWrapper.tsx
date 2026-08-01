// eslint-disable-next-line no-restricted-imports -- Presence 出口统一收敛在 MotionWrapper 封装层
import { AnimatePresence, m } from 'framer-motion';
import React, { useEffect, useRef, useState } from 'react';
import { buttonVariants, staggerContainer, staggerItem, transitions } from '../../theme/motion-tokens';
import { useMotionConfig } from '../motion/useMotionConfig';

// ====================================================
// a11y 契约：凡转发 onClick 的封装点位，统一补
// role="button" + tabIndex + Enter/Space 键盘触发
// ====================================================
function interactiveProps(
  onClick?: React.MouseEventHandler<HTMLDivElement>,
  disabled = false,
) {
  if (!onClick || disabled) return {};
  return {
    role: 'button' as const,
    tabIndex: 0,
    onClick,
    onKeyDown: (event: React.KeyboardEvent<HTMLDivElement>) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        event.currentTarget.click();
      }
    },
  };
}

// ====================================================
// MotionList — stagger 容器
// ====================================================
interface MotionListProps {
  children: React.ReactNode;
  className?: string;
  style?: React.CSSProperties;
  layout?: boolean | "position" | "size";
}

export function MotionList({ children, className, style, layout }: MotionListProps) {
  const { shouldReduceMotion, getSafeVariants } = useMotionConfig();
  if (shouldReduceMotion)
    return (
      <div className={className} style={style}>
        {children}
      </div>
    );
  return (
    <m.div
      layout={layout}
      className={className}
      style={style}
      variants={getSafeVariants(staggerContainer)}
      initial="initial"
      animate="animate"
    >
      {children}
    </m.div>
  );
}

// ====================================================
// MotionItem — 淡入子项
// ====================================================
type MotionVariant = 'up' | 'scale' | 'left';

interface MotionItemProps {
  children: React.ReactNode;
  variant?: MotionVariant;
  className?: string;
  style?: React.CSSProperties;
  onClick?: (event: React.MouseEvent<HTMLDivElement>) => void;
  title?: string;
  layout?: boolean | "position" | "size";
  layoutId?: string;
}

const variantMap = {
  up: staggerItem,
  scale: { ...staggerItem, initial: { opacity: 0, scale: 0.98 } },
  left: { ...staggerItem, initial: { opacity: 0, x: -6 } },
};

export function MotionItem({
  children,
  variant = 'up',
  className,
  style,
  onClick,
  title,
  layout,
  layoutId,
}: MotionItemProps) {
  const { shouldReduceMotion, getSafeVariants } = useMotionConfig();
  if (shouldReduceMotion)
    return (
      <div className={className} style={style} title={title} {...interactiveProps(onClick)}>
        {children}
      </div>
    );
  return (
    <m.div
      layout={layout}
      layoutId={layoutId}
      className={className}
      style={style}
      variants={getSafeVariants(variantMap[variant])}
      title={title}
      whileHover={onClick ? { scale: 1.01, y: -1 } : undefined}
      whileTap={onClick ? { scale: 0.99, y: 0 } : undefined}
      exit={{ opacity: 0, y: -6, transition: transitions.fast }}
      {...interactiveProps(onClick)}
    >
      {children}
    </m.div>
  );
}

// ====================================================
// MotionPresence — 删除型列表的退出动效出口
// 子项需使用带 exit 的 MotionItem 并携带稳定 key
// ====================================================
interface MotionPresenceProps {
  children: React.ReactNode;
}

export function MotionPresence({ children }: MotionPresenceProps) {
  return <AnimatePresence initial={false}>{children}</AnimatePresence>;
}

// ====================================================
// MotionCard — 带 hover 上浮的卡片
// ====================================================
interface MotionCardProps {
  children: React.ReactNode;
  className?: string;
  style?: React.CSSProperties;
  onClick?: () => void;
  lift?: boolean; // 是否启用 hover 上浮
  layout?: boolean | "position" | "size";
  layoutId?: string;
}

export function MotionCard({ children, className, style, onClick, lift = false, layout, layoutId }: MotionCardProps) {
  const { shouldReduceMotion, getSafeVariants } = useMotionConfig();
  if (shouldReduceMotion)
    return (
      <div className={className} style={style} {...interactiveProps(onClick)}>
        {children}
      </div>
    );
  return (
    <m.div
      layout={layout}
      layoutId={layoutId}
      className={className}
      style={style}
      variants={getSafeVariants(staggerItem)}
      whileHover={
        lift ? { boxShadow: 'var(--shadow-md)' } : { borderColor: 'var(--border-hover)' }
      }
      whileTap={onClick ? { scale: 0.99, y: 0 } : undefined}
      transition={transitions.fast}
      {...interactiveProps(onClick)}
    >
      {children}
    </m.div>
  );
}

// ====================================================
// CountUp — 数字从 0 滚动到目标值
// ====================================================
interface CountUpProps {
  value: number;
  decimals?: number;
  suffix?: string;
  prefix?: string;
  duration?: number;
  className?: string;
  style?: React.CSSProperties;
}

export function CountUp({
  value,
  decimals = 0,
  suffix = '',
  prefix = '',
  duration = 1.2,
  className,
  style,
}: CountUpProps) {
  const [display, setDisplay] = useState(0);
  const displayRef = useRef(0);
  const frameRef = useRef<number>(0);
  const startRef = useRef<number | null>(null);
  const startValRef = useRef(0);
  const { shouldReduceMotion } = useMotionConfig();

  useEffect(() => {
    displayRef.current = display;
  }, [display]);

  useEffect(() => {
    if (shouldReduceMotion) {
      setDisplay(value);
      return;
    }
    startValRef.current = displayRef.current;
    startRef.current = null;

    const animateNum = (ts: number) => {
      if (startRef.current === null) startRef.current = ts;
      const elapsed = ts - startRef.current;
      const progress = Math.min(elapsed / (duration * 1000), 1);
      // ease out quart
      const eased = 1 - Math.pow(1 - progress, 4);
      setDisplay(startValRef.current + (value - startValRef.current) * eased);
      if (progress < 1) {
        frameRef.current = requestAnimationFrame(animateNum);
      } else {
        setDisplay(value);
      }
    };

    frameRef.current = requestAnimationFrame(animateNum);
    return () => cancelAnimationFrame(frameRef.current);
  }, [duration, shouldReduceMotion, value]);

  const formatted = display.toFixed(decimals);
  const combinedClassName = `${className || ''} tabular-nums`.trim();
  return (
    <span className={combinedClassName} style={style}>
      {prefix}
      {formatted}
      {suffix}
    </span>
  );
}

// ====================================================
// FadeInSection — 滚动进入视口时淡入（无需 stagger 容器）
// ====================================================
interface FadeInSectionProps {
  children: React.ReactNode;
  delay?: number;
  className?: string;
  style?: React.CSSProperties;
  layout?: boolean | "position" | "size";
  layoutId?: string;
}

export function FadeInSection({ children, delay = 0, className, style, layout, layoutId }: FadeInSectionProps) {
  const { shouldReduceMotion } = useMotionConfig();
  if (shouldReduceMotion)
    return (
      <div className={className} style={style}>
        {children}
      </div>
    );
  return (
    <m.div
      layout={layout}
      layoutId={layoutId}
      className={className}
      style={style}
      initial={{ opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ ...transitions.base, delay }}
    >
      {children}
    </m.div>
  );
}

// ====================================================
// MotionButton — 带 press 微反馈的按钮包装
// ====================================================
interface MotionButtonProps {
  children: React.ReactNode;
  className?: string;
  style?: React.CSSProperties;
  onClick?: () => void;
  disabled?: boolean;
}

export function MotionButton({ children, className, style, onClick, disabled }: MotionButtonProps) {
  const { shouldReduceMotion } = useMotionConfig();
  if (shouldReduceMotion || disabled)
    return (
      <div className={className} style={style} {...interactiveProps(onClick, disabled)}>
        {children}
      </div>
    );
  return (
    <m.div
      className={className}
      style={style}
      whileHover="hover"
      whileTap="tap"
      variants={buttonVariants}
      {...interactiveProps(onClick)}
    >
      {children}
    </m.div>
  );
}
