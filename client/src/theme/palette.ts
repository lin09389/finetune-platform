/**
 * antd 主题种子色板 - variables.css 的 TS 镜像层
 *
 * 为什么需要这个文件：
 * antd 的 theme algorithm 需要具体 hex 值来派生 hover/active/disabled 等状态色，
 * 无法直接消费 `var(--accent-primary)` 这样的 CSS 变量字符串。
 * 因此把种子色集中在这里，App.tsx 不再散落 ~60 处 `theme === 'dark' ? A : B` 三元。
 *
 * ⚠️ 同步义务：修改本文件任何色值时，必须同步 `src/styles/variables.css`
 * （明色 `:root` / 暗色 `.dark-theme`），二者语义一一对应。
 */

export interface SeedPalette {
  /** 品牌主色 = --accent-primary */
  accentPrimary: string;
  /** 品牌主色 hover = --accent-secondary */
  accentHover: string;
  /** 成功 = --success */
  success: string;
  /** 警告 = --warning */
  warning: string;
  /** 错误 = --error（antd 种子，允许与语义令牌略有差异） */
  error: string;
  /** 信息 = --info */
  info: string;
  /** 页面底色 = --bg-primary */
  bgBase: string;
  /** 容器底色 = --bg-secondary */
  bgContainer: string;
  /** 浮层底色 = --bg-elevated */
  bgElevated: string;
  /** 主边框 = --border-color */
  border: string;
  /** 次级边框（分割线） */
  borderSecondary: string;
  /** 主文字 = --text-primary */
  textPrimary: string;
  /** 次级文字 = --text-secondary */
  textSecondary: string;
  /** 三级文字 = --text-tertiary */
  textTertiary: string;
  /** 四级文字 = --text-disabled */
  textQuaternary: string;
  /** 反色文字 = --text-inverse */
  textInverse: string;
  /** 输入框底色 */
  inputBg: string;
  /** 行 hover 底色 = --bg-hover */
  hoverBg: string;
  /** Slider 轨道辅助色 */
  sliderBorder: string;
}

export const lightPalette: SeedPalette = {
  accentPrimary: '#c45c48',
  accentHover: '#b04e3b',
  success: '#5b8a72',
  warning: '#c9b037',
  error: '#c45c48',
  info: '#6b8399',
  bgBase: '#f7f5f0',
  bgContainer: '#f0ede6',
  bgElevated: '#e6e2d9',
  border: '#d6d1c6',
  borderSecondary: '#e6e2d9',
  textPrimary: '#2c2c2c',
  textSecondary: '#5c584e',
  textTertiary: '#8a8477',
  textQuaternary: '#b8b3a8',
  textInverse: '#ffffff',
  inputBg: '#ffffff',
  hoverBg: '#dbd6cb',
  sliderBorder: '#dd9a87',
};

export const darkPalette: SeedPalette = {
  accentPrimary: '#e07a65',
  accentHover: '#ea907b',
  success: '#7aab96',
  warning: '#d4be4a',
  error: '#e07a65',
  info: '#8aa3b8',
  bgBase: '#1e1e1c',
  bgContainer: '#262624',
  bgElevated: '#2e2e2b',
  border: '#3a3a36',
  borderSecondary: '#2e2e2b',
  textPrimary: '#ece8df',
  textSecondary: '#b5b0a4',
  textTertiary: '#8e897d',
  textQuaternary: '#5c584e',
  textInverse: '#1e1e1c',
  inputBg: '#2e2e2b',
  hoverBg: '#3a3a36',
  sliderBorder: '#b3614c',
};

export const getSeedPalette = (mode: 'light' | 'dark'): SeedPalette =>
  mode === 'dark' ? darkPalette : lightPalette;
