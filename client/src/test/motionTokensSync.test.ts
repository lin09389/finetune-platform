import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { duration, easings } from '../theme/motion-tokens';

/**
 * motion-tokens.ts 与 variables.css 是动效数值的双事实源（TS 供 framer-motion，CSS 供过渡类），
 * 两者有同步义务。本测试逐档断言 duration/easing 数值一致，防止再次漂移。
 * 注意命名错位是历史现状：token 的 smooth(0.24)/slow(0.4) 对应 CSS 的 slow/slower，
 * 映射在 DURATION_CSS_VAR_BY_TOKEN 中显式声明；--duration-slowest(0.7s) 为 CSS 独有，不在守卫范围。
 */

const DURATION_CSS_VAR_BY_TOKEN: Record<keyof typeof duration, string> = {
  instant: '--duration-instant',
  fast: '--duration-fast',
  base: '--duration-base',
  smooth: '--duration-slow',
  slow: '--duration-slower',
};

const EASING_CSS_VAR_BY_TOKEN: Partial<Record<keyof typeof easings, string>> = {
  smoothOut: '--ease-out',
  smoothIn: '--ease-in',
  easeInOut: '--ease-in-out',
};

function parseVars(block: string): Record<string, string> {
  const withoutComments = block.replace(/\/\*[\s\S]*?\*\//g, '');
  const vars: Record<string, string> = {};
  for (const match of withoutComments.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)) {
    const [, name, value] = match;
    if (name && value) vars[name] = value.trim().toLowerCase();
  }
  return vars;
}

// vitest root 为 client 目录；duration/easing 定义在 :root，解析全文即可
const cssPath = resolve(process.cwd(), 'src/styles/variables.css');
const cssVars = parseVars(readFileSync(cssPath, 'utf-8'));

describe('motion-tokens.ts 与 variables.css 动效数值同步守卫', () => {
  it.each(Object.entries(DURATION_CSS_VAR_BY_TOKEN))(
    'duration.%s 与 %s 一致',
    (tokenKey, cssVar) => {
      const cssValue = cssVars[cssVar];
      expect(cssValue, `variables.css 缺少 ${cssVar}`).toBeTruthy();
      // CSS 值形如 '0.16s'，转换为秒数比较
      expect(Number.parseFloat(cssValue!)).toBe(duration[tokenKey as keyof typeof duration]);
    },
  );

  it.each(Object.entries(EASING_CSS_VAR_BY_TOKEN))(
    'easings.%s 与 %s 一致',
    (tokenKey, cssVar) => {
      const cssValue = cssVars[cssVar!];
      expect(cssValue, `variables.css 缺少 ${cssVar}`).toBeTruthy();
      const bezier = easings[tokenKey as keyof typeof easings];
      expect(cssValue).toBe(`cubic-bezier(${bezier.join(', ')})`);
    },
  );

  it.each([
    ['--transition-fast', duration.fast],
    ['--transition-base', duration.base],
    ['--transition-slow', duration.smooth],
    ['--transition-slower', duration.slow],
  ])('%s 的时长部分与 token 一致', (cssVar, expected) => {
    const cssValue = cssVars[cssVar];
    expect(cssValue, `variables.css 缺少 ${cssVar}`).toBeTruthy();
    expect(Number.parseFloat(cssValue!)).toBe(expected);
  });
});
