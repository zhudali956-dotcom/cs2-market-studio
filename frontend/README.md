# Frontend 前端目录指南（改界面 / 交互 / 视觉只看这里）

> **给协作开发者与 AI 助手的说明**：如果你想优化界面布局、视觉动效、图表交互或移动端体验，**只需阅读和修改本目录（`frontend/`）**，无需改动根目录下的任何后端 `.py` 代码。

## 目录结构

| 文件 | 作用 |
|---|---|
| `market.html` | 单文件零构建前端应用（原生 HTML + CSS + ES6 JS + 原生 SVG 图表），承载全部 5 大功能模块 |
| `signin.html` | 管理员登录页（只读行情公开免登录；写操作如批量导入 SteamID 需登录验证） |
| `DESIGN.md` | 视觉系统、色彩变量、间距与排版规范 |
| `dev_preview.py` | 零依赖本地预览脚手架（默认内置离线模拟数据，无需启动任何后端即可完整预览与修改 UI） |

## 5 秒本地跑起来改前端

不需要安装 Node.js、npm 或任何数据库，有 Python 3.10+ 即可：

```bash
# 方式 A（推荐）：离线模拟数据模式，直接预览全部 5 大页面与弹窗交互
python frontend/dev_preview.py --port 8080

# 方式 B：如果你本地启动了完整后端 (python market_web.py)，可切到联调模式
python frontend/dev_preview.py --port 8080 --backend http://127.0.0.1:8765
```

打开 `http://127.0.0.1:8080`，修改 `frontend/market.html` 后刷新即可看到效果。

## 5 大页面与后端只读接口契约

所有数据均为 JSON，价格字段统一以 **人民币分（整数，如 `34850` = `¥348.50`）** 为单位（美元字段带 `_usd` 明确标注），时间戳统一为 **Unix 秒**。

| 顶栏页签 (`tab`) | 主数据接口 | 明细 / 搜索接口 | 说明 |
|---|---|---|---|
| **总览大屏** (`overview`) | `GET /api?view=overview` | — | 默认首屏：顶部快讯跑马灯、5 列 Hero 主卡（含 SteamDT CS2 大盘 25h 曲线）、派系资金版图、2×2 顶级机会四宫格、实时战果电报流 |
| **多平台套利** (`arb`) | `GET /api?view=arb` | `GET /multi/item?name=...` | 海外低买 → 国内高卖套利池、突发异动、精确复核（`GET /api?view=reviews`）、T+7 高位防接盘风险提示 |
| **炼金炉子** (`tradeup`) | `GET /api?view=tradeup` | `GET /tradeup/search?q=...`、`POST /tradeup/custom_sim` | 实单炼金推荐榜（10 换 1 / 5 红出金）+ 贴链接模拟汰换 |
| **大商雷达** (`whales`) | `GET /api?view=whales` | `GET /whale/item?name=...`、`GET /whale/account?id=...`、`GET /whale/search?q=...`、`GET /stealth/item?name=...`、`GET /stealth/search?q=...` | 5 个子视图：`持仓雷达`、`潜伏猎手`、`盘口团伙`、`大商总库`、`巨鲸做T` |
| **全市场查价** (`prices`) | `GET /multi/prices` | `GET /multi/item?name=...` | 全市场饰品多平台比价、走势与大商持仓透视 |

## 修改前端建议遵守的规范（含自动化守卫测试）

1. **零外层滚动（桌面端 `>980px`）**：桌面端锁定 `html, body { height: 100dvh; overflow: hidden }`，仅左栏列表与右栏明细独立滚动；`<=980px` 移动端解锁单指上下滑且 `360px` 宽度零横向溢出。
2. **老旧移动端兼容**：避免 `AbortSignal.timeout`，统一使用内置 `fetchTimeout()`。
3. **图表零遮挡**：14 日筹码图（`#flow-svg`）与存量图（`#stealth-svg`）采用顶部定高 HUD 栏展示悬停读数，不使用遮挡式浮窗或全屏十字准星。
4. **改完跑前端守卫测试**：
   ```bash
   python -m unittest test_public_market.py test_market_web.py
   ```
