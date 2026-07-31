# Finetune Platform Design Tokens

本文档是 `variables.css` 设计令牌的导读与使用指南。**单一事实源是 `client/src/styles/variables.css`**，若本文档与代码不一致，以代码为准并回头修订本文档。

设计基调："Make the interface feel like a beautifully typeset book." —— 纸质编辑感（Claude 纸质暖色系），非玻璃拟态。

## 1. 字体系统 (Typography)

### 1.1 字体族 (Font Families)

| 令牌 | 值 | 用途 |
|------|-----|------|
| `--font-display` | Newsreader → Georgia → 系统中文衬线（Noto Serif SC / Source Han Serif SC / Songti SC / SimSun） | 页面标题、统计数值等展示性文本 |
| `--font-sans` | Poppins → system-ui | UI 正文与控件 |
| `--font-serif` / `--font-reading` | Lora → Georgia → 系统中文衬线 | 阅读性长文本 |
| `--font-mono` | Geist Mono → ui-monospace | 代码、日志、终端 |

西文字体经 `index.html` 由 Google Fonts 非阻塞加载（`display=swap`）；中文衬线依赖本地系统字体回退，不加载 web 中文字体（体积考量）。

> 注意：antd 全局字体栈在 `client/src/App.tsx` 的 ConfigProvider theme 中另有硬编码（Poppins + PingFang SC / Microsoft YaHei），与 `--font-sans` 是平行事实源，修改字体栈时需两处同步。

### 1.2 流体字号 (Fluid Font Sizes)

全部使用 `clamp()` 随视口缩放（`--text-xs` 至 `--text-5xl`）：

- **xs**: 11.2px → 14px
- **sm**: 12.8px → 16px
- **base**: 15px → 18px
- **lg**: 17px → 20px
- **xl**: 19.2px → 24px
- **2xl**: 22.4px → 32px
- **3xl**: 28px → 40px
- **4xl**: 36px → 56px
- **5xl**: 48px → 80px

字重令牌 `--font-light`(300) ~ `--font-bold`(700)；行高 `--leading-*`；字间距 `--tracking-*`。

## 2. 间距系统 (Spacing)

**4px 基准节奏**（`--spacing: 0.25rem`），非 8pt 网格：

- `--space-1`: 4px、`--space-2`: 8px、`--space-3`: 12px、`--space-4`: 16px
- `--space-6`: 24px、`--space-8`: 32px … 直至 `--space-32`: 128px
- 含半档：`--space-0-5` / `--space-1-5` / `--space-2-5` / `--space-3-5`

## 3. 圆角与阴影 (Radius & Shadows)

### 3.1 圆角

`--radius-sm`: 8px、`--radius-md`: 12px、`--radius`(base): 16px、`--radius-lg`: 16px、`--radius-xl`: 20px、`--radius-2xl`/`--radius-3xl`: 24px、`--radius-full`。

### 3.2 阴影

暖色调分层投影（浅色主题基于 `rgba(61, 57, 41, …)` 暖灰，深色主题加深为纯黑基）：

- 基础分层：`--shadow-2xs` ~ `--shadow-2xl`、`--shadow-inner`
- 语义阴影：`--shadow-card-hover`（卡片悬停）、`--shadow-focus-glow`（焦点微光，accent 12%/16%）、`--shadow-button-primary(-hover)`（主按钮品牌色投影）
- 无 neumorphism（凹凸拟物）令牌。

## 4. 表面系统 (Surfaces) — 纸质卡片

玻璃拟态已被**纸质卡片令牌**替代（`--glass-*` 名称保留仅为兼容）：

- `:root` 默认：`--glass-bg` 取 `--surface-card`，`--glass-blur: none`
- 主题层为微磨砂质感：浅色 `color-mix(bg-secondary 92%, transparent)` + `blur(12px) saturate(1.2)`；深色 88% + `blur(16px) saturate(1.3)`
- 语义透明层（禁止用白色 alpha 假设深色主题）：`--surface-subtle` / `--surface-muted` / `--surface-emphasis`、`--border-subtle` / `--border-muted`

## 5. 主题色彩 (Themes)

主题类挂载于 `.light-theme` / `.dark-theme`（顺序受 `paletteSync.test.ts` 守卫，勿重排）。

### 5.1 浅色主题 — Claude 纸质暖白

- **背景**: `--bg-primary` `#faf9f5`（纸白）、`--bg-secondary` `#f5f4ef`（卡片）
- **文字**: `--text-primary` `#3d3929`（暖墨）
- **强调色**: `--accent-primary` `#b35433`（terra-cotta，WCAG AA 加深）
- **功能色（调暖）**: success `#65754e`（橄榄绿）、warning `#916909`（暖金）、error `#c53838`、info `#52718e`（灰蓝）

### 5.2 深色主题 — Claude 温暖深灰

- **背景**: `--bg-primary` `#262624`（暖深灰，非纯黑）
- **文字**: `--text-primary` `#f1f1ef`
- **强调色**: `--accent-primary` `#d97757`（terra-cotta 提亮）
- **功能色（提亮）**: success `#8ca06f`、warning `#d4a033`、error `#f56060`、info `#7b9bb8`

另有 terra-cotta 主色阶 `--primary-50~900`、暖灰中性阶 `--neutral-*`、图表色板 `--chart-1~5`、Sidebar 与终端专用令牌。

## 6. 动效系统 (Motion)

数值受 `motionTokensSync.test.ts` 守卫（与 `utils/motion.ts` 同步）：

- 时长：`--duration-fast` 0.1s、`--duration-base` 0.16s、`--duration-slow` 0.24s、`--duration-slower` 0.4s
- 缓动：统一 `cubic-bezier(0.16, 1, 0.3, 1)`（`--ease-out` / `--ease-smooth` 等）
- 复合令牌：`--transition-fast/base/slow/slower`（时长+缓动）、`--transition-all`
- React 侧动效经 `components/shared/MotionWrapper.tsx`（MotionList / MotionItem / MotionPresence）收敛，禁止页面直接 import framer-motion（eslint 棘轮）。

## 7. 组件使用指南 (Component Usage)

共享组件位于 `src/components/shared/`：

### 7.1 GlassCard（纸质卡片）
- **用途**: 容器、面板；语义已是纸质卡片而非玻璃拟态。
- **属性**: `intensity` ('low' | 'medium' | 'high')、`noHover`。

### 7.2 PageHeader（页面标题区）
- **用途**: 页面级标题 + 图标 + 帮助提示 + 右侧操作区，全站统一标题排版（`--font-display`）。

### 7.3 StatCard（统计卡片）
- **用途**: 数值统计卡；icon 40px、value 20px font-display。
- **属性**: `tone` ('default' | 'success' | 'warning' | 'error' | 'purple' | 'cyan')，底色由 `color-mix(语义色 12%, transparent)` 派生。

### 7.4 SectionTitle（区块标题）
- **用途**: 卡片内区块标题。
- **属性**: `variant` ('body' 14px 半粗 | 'eyebrow' 小号大写字距标签)、`as` ('div' | 'span' | 'h3')。

### 7.5 MotionWrapper（动效收敛层）
- **用途**: `MotionList`（容器 stagger 入场）、`MotionItem`（子项入场/退出）、`MotionPresence`（删除型列表退出动效，AnimatePresence 封装）。

### 7.6 AnimatedLayout（页面过渡容器）
- **用途**: 页面级包装，提供平滑的入场和退场动画。
