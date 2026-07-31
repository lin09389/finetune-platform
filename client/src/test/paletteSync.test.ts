import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { darkPalette, lightPalette, type SeedPalette } from '../theme/palette';

/**
 * palette.ts 是 variables.css 的 TS 镜像（antd 种子色），两者有同步义务。
 * 本测试解析 variables.css 的浅/深主题块，逐键断言色值一致，防止再次漂移。
 * （inputBg / borderSecondary / sliderBorder 无一一对应的 CSS 变量，不在守卫范围。）
 */

const CSS_VAR_BY_KEY: Partial<Record<keyof SeedPalette, string>> = {
  accentPrimary: '--accent-primary',
  accentHover: '--accent-secondary',
  success: '--success',
  warning: '--warning',
  error: '--error',
  info: '--info',
  bgBase: '--bg-primary',
  bgContainer: '--bg-secondary',
  bgElevated: '--bg-elevated',
  border: '--border-color',
  textPrimary: '--text-primary',
  textSecondary: '--text-secondary',
  textTertiary: '--text-tertiary',
  textQuaternary: '--text-disabled',
  textInverse: '--text-inverse',
  hoverBg: '--bg-hover',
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

// vitest root 为 client 目录
const cssPath = resolve(process.cwd(), 'src/styles/variables.css');
const css = readFileSync(cssPath, 'utf-8');

const lightStart = css.indexOf('.light-theme');
const darkStart = css.indexOf('.dark-theme');
const lightVars = parseVars(css.slice(lightStart, darkStart));
const darkVars = parseVars(css.slice(darkStart));

describe('palette.ts 与 variables.css 色值同步守卫', () => {
  it('variables.css 应包含浅/深主题块', () => {
    expect(lightStart).toBeGreaterThan(-1);
    expect(darkStart).toBeGreaterThan(lightStart);
  });

  it.each(Object.entries(CSS_VAR_BY_KEY))(
    '浅色 %s 与 %s 一致',
    (paletteKey, cssVar) => {
      expect(lightVars[cssVar!], `variables.css 浅色块缺少 ${cssVar}`).toBeTruthy();
      expect(lightPalette[paletteKey as keyof SeedPalette].toLowerCase()).toBe(lightVars[cssVar!]);
    },
  );

  it.each(Object.entries(CSS_VAR_BY_KEY))(
    '深色 %s 与 %s 一致',
    (paletteKey, cssVar) => {
      expect(darkVars[cssVar!], `variables.css 深色块缺少 ${cssVar}`).toBeTruthy();
      expect(darkPalette[paletteKey as keyof SeedPalette].toLowerCase()).toBe(darkVars[cssVar!]);
    },
  );
});
