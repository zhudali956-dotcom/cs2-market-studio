---
name: CS2 Atmospheric Desk
version: "2.0.0"
spec: https://github.com/google-labs-code/design.md/blob/main/docs/spec.md
based-on: Atmospheric Glass + gemini-frontend-design + modern-web-guidance + a11y-debugging
colors:
  # Dark Atmospheric Glass (Default Trading Desk)
  surface: "#0b1326"
  surface-container-lowest: "#070d1c"
  surface-container-low: "#121b30"
  surface-container: "#162038"
  surface-container-high: "#1e2944"
  surface-glass: "rgba(22, 32, 56, 0.58)"
  surface-glass-elevated: "rgba(30, 41, 68, 0.78)"
  on-surface: "#edf2ff"
  on-surface-variant: "#b4c2dc"
  outline: "rgba(180, 194, 220, 0.22)"
  outline-subtle: "rgba(180, 194, 220, 0.12)"
  primary: "#34d399"
  on-primary: "#04261c"
  primary-container: "rgba(52, 211, 153, 0.14)"
  secondary: "#93c5fd"
  warning: "#fbbf24"
  error: "#fb7185"
  # Light Daylight Frosted Glass
  light-surface: "#f2f5fa"
  light-surface-glass: "rgba(255, 255, 255, 0.74)"
  light-surface-glass-elevated: "rgba(255, 255, 255, 0.92)"
  light-on-surface: "#121826"
  light-on-surface-variant: "#4c5870"
  light-outline: "rgba(18, 24, 38, 0.12)"
  light-primary: "#0f766e"
  light-on-primary: "#ffffff"
  light-error: "#be123c"
typography:
  wordmark:
    fontFamily: "Inter, Geist, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif"
    fontSize: 20px
    fontWeight: "700"
    letterSpacing: -0.03em
  heading:
    fontSize: 18px
    fontWeight: "600"
    lineHeight: 26px
    letterSpacing: -0.015em
  body:
    fontSize: 15px
    fontWeight: "400"
    lineHeight: 22px
  compact:
    fontSize: 13px
    fontWeight: "500"
    lineHeight: 19px
  metric-display:
    fontSize: 28px
    fontWeight: "700"
    lineHeight: 34px
    letterSpacing: -0.025em
rounded:
  sm: 8px
  md: 12px
  lg: 16px
  xl: 20px
  full: 9999px
spacing:
  unit: 8px
  gutter: 24px
  section-gap: 24px
  control-height: 44px
  tap-target-min: 48px
---

## Brand & Aesthetic Direction

**CS2 Atmospheric Desk** adapts Google's official **Atmospheric Glass** design language to a high-frequency cross-market CS2 arbitrage workstation, strictly following **gemini-frontend-design**, **modern-web-guidance**, and **a11y-debugging**.

- **Opening format**: Workspace opens directly into live multi-platform arbitrage data with zero marketing hero banner, zero slogans, and zero decorative kicker text.
- **Atmospheric depth with WCAG AA clarity**: A deep marine-midnight canvas (`#0b1326`) illuminated by soft, low-frequency atmospheric radial light gives crystalline frosted surfaces (`backdrop-filter: blur(20px)`, `1px` luminous top-left hairline sheen) genuine physical separation without neon clutter or nested card cages. A crisp Daylight Frosted Glass mode is available with one toggle.
- **Purposeful color discipline**: Over 90% of viewport area stays in calm marine-neutral tones (`surface`, `surface-glass`, `on-surface`, `on-surface-variant`). A single emerald accent (`#34d399` dark / `#0f766e` light) marks positive net profit and the primary action; crimson (`#fb7185` / `#be123c`) is reserved strictly for negative spread or fault states.

## Typography & Hierarchy

- **Single versatile sans family** with `font-variant-numeric: tabular-nums` across all prices, spreads, percentages, and timestamps (no 3rd monospace font).
- **Strict 3-step body scale** (`18px` section/item titles, `15px` primary body & prices, `13px` table headers & metadata — zero sub-13px micro-text above the fold). Display KPI figures (`28px`) and navbar wordmark (`20px`) sit cleanly above body scale.
- **Contrast guarantee**: Primary ink `#edf2ff` on `#0b1326` exceeds 15:1; muted ink `#b4c2dc` on `#162038` exceeds 7.5:1 (well above WCAG AA 4.5:1 in both dark and light themes).

## Modern Web Platform Capabilities

- **View Transitions API**: Smooth hardware-accelerated transitions (`document.startViewTransition`) when switching workspace views, respecting `@media (prefers-reduced-motion: reduce)`.
- **Native Popover API (`popover="auto"`) + `@starting-style`**: Platform source health & engine telemetry drawer uses native top-layer popover with smooth enter/exit transitions and automatic Escape/light-dismiss behavior.
- **Rendering performance**: `content-visibility: auto` on table rows, explicit CSS transition properties (never `transition: all`), and `color-mix(in srgb, ...)` for harmonious hover and focus rings.

## Accessibility & Ergonomics

- **48×48px tap targets**: Mobile navigation, primary actions, and controls honor web.dev's accessible tap-target guidelines with clear spacing.
- **Keyboard-first trading**: `ArrowUp` / `ArrowDown` steps through arbitrage rows, `Enter` opens/focuses detail, `/` jumps to search, `Escape` closes drawers, and every focusable element renders a high-contrast `:focus-visible` outline.
- **Segmented selection controls**: Filter modes use a connected segmented control (`role="radiogroup"`) rather than scattered pill button walls.
