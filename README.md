# CS2 Market Studio — CS2 全球行情、多平台套利、实单炼金与大商监控终端

<p align="center">
  <a href="https://cs2.onasd.de5.net/"><strong>🌐 在线体验地址（Live Demo）: https://cs2.onasd.de5.net/</strong></a>
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="Frontend" src="https://img.shields.io/badge/Frontend-Zero--Build%20HTML%2FSVG-10B981?style=flat-square">
  <img alt="Tests" src="https://img.shields.io/badge/Unit%20Tests-220%20Passing-22C55E?style=flat-square">
  <img alt="License" src="https://img.shields.io/badge/License-MIT-6366F1?style=flat-square">
</p>

一个面向 CS2 饰品市场的轻量化、全栈自托管行情与量化监控终端。采用 **Python 标准库 + SQLite WAL 独立分库** 后端与 **零构建单文件原生 HTML/CSS/SVG** 前端，支持从总览大屏、跨平台套利、实单炼金求解到大商库存与缩量监测的全流程分析。

---

## 🌐 在线站点

- **线上演示与实时行情站**：[https://cs2.onasd.de5.net/](https://cs2.onasd.de5.net/)
  - 只读行情页面免登录直接访问，支持桌面端宽屏驾驶舱与手机端（360px 窄屏）自适应浏览。

---

## ✨ 已完成功能一览

### 1. 📊 总览大屏（Overview Command Center）
- **CS2 全市场大盘指数卡片**：展示实时指数、日涨跌与 25 小时走势曲线；
- **全池大商资产（AUM）与资金流向**：汇总监控池总资产规模、24h/14d 多空净流向与品类分布；
- **系统战果脉冲与 2×2 机会直通车**：同屏汇总 S/A 级跟庄标的、缩量潜伏标的、正期望炼金炉子与安全实时套利，点击一键直达对应详情；
- **实时电报播报流**：支持按大商 / 异动 / 战果分类过滤，鼠标悬停自动冻结防跳动。

### 2. 💱 多平台实时套利（Multi-Platform Arbitrage）
- **海外低买 → 国内高卖全网撮合**：聚合 CSFloat、Market.CSGO、Waxpeer、LisSkins、Skinport 与国内悠悠有品（UU）、网易 BUFF、C5GAME 报价；
- **严格扣费与时差校验**：自动扣除平台手续费与提现费率，支持 `≤30s` 实时配对过滤、通用求购净余核算与突发异动监测；
- **T+7 防接盘风险提示**：结合近 7 日涨幅与监控池可出货筹码给出低位/警惕/高危分级提示，避免高位接盘。

### 3. 🔥 实单炼金与模拟汰换（Trade-Up Sniper & Custom Simulator）
- **严格遵循 CS2 归一化磨损公式**：支持常规 10 换 1（军规→受限→保密→隐秘）与 5 红出金（刀具/手套，自动区分暗金规则）；
- **精确磨损单件配方**：按目标成品磨损档挑选实际在售单件并核算扣费期望（EV / ROI %）与回本胜率；
- **自定义贴链接模拟汰换**：支持粘贴饰品链接或搜索皮肤组合任意跨收藏品配方，即时计算产出概率与落点磨损。

### 4. 🐋 大商持仓雷达、团伙聚类与巨鲸做 T（Whale Radar）
- **「以品找人」倒排雷达**：查看任意饰品的持有大商明细、14 日筹码流向与均价叠加 SVG 双子图（顶部定高 HUD 零遮挡交互）；
- **大商总库与历史战绩**：支持按活跃评分、持仓估值、百万巨鲸筛选，查看单个大商的分类整仓、进出流水与近期活跃表现；
- **盘口团伙聚类**：基于共同重仓重叠度自动识别抱团持仓群体与共同关注标的；
- **巨鲸做 T / 砸盘监测**：自动捕获百万级大户的大额集中出货清仓与双向高频换手动向。

### 5. 🕵️ 全市场在售缩量监测 & 全市场查价（Drain Scanner & Global Search）
- **全市场小时级存量扫描**：基于小时级历史批次识别在售量明显收缩的低位饰品，并与大商持仓交叉标注（盲区 / 共振 / 大商出货警示）；
- **全市场 1.6 万+ 饰品比价**：单品全球 9 平台实时盘口对比、历史走势图与大商持仓透视一键直达。

---

## 🚀 5 秒本地快速运行

无需安装 Node.js、npm 或配置任何数据库，只要本机有 **Python 3.10+** 即可跑起来：

```bash
# 1. 克隆项目
git clone https://github.com/zhudali956-dotcom/cs2-market-studio.git
cd cs2-market-studio

# 2. 安装最小依赖（以 Python 标准库为主）
pip install requests brotli

# 3. 一键启动前端预览（内置完整离线模拟数据，打开 http://127.0.0.1:8080 即可体验全站 5 大模块）
python frontend/dev_preview.py --port 8080
```

### 运行全量单元测试（220 项）

```bash
python -m unittest discover -s . -p "test_*.py"
```

### 对接本地后端实盘采集（可选）

```bash
# 1. 按需复制 deploy/*.env.example 到根目录并填入你自己的密钥/代理
#    - deploy/domestic_creds.env.example -> domestic_creds.env
#    - deploy/steamdt.env.example        -> steamdt.env
#    - deploy/steam_proxy.env.example    -> steam_proxy.env

# 2. 启动 Web 聚合服务（默认监听 127.0.0.1:8765）
python market_web.py

# 3. 让前端预览代理到本地后端联调
python frontend/dev_preview.py --port 8080 --backend http://127.0.0.1:8765
```

---

## 📁 项目结构（前后端分离，方便二次开发与 AI 协作）

```text
cs2-market-studio/
├── frontend/                   # 🎨 前端目录（改界面/样式/图表只看这里）
│   ├── market.html             #   单文件零构建终端应用（5 大模块 + 原生 SVG 图表）
│   ├── signin.html             #   管理员登录页
│   ├── DESIGN.md               #   视觉与暗色极简设计规范
│   ├── dev_preview.py          #   零依赖本地热预览器（内置全套离线 Mock 数据）
│   └── README.md               #   前端架构、接口契约与开发规范指南
├── market_web.py               # ⚙️ Web 聚合接口服务（按视图分区输出 JSON）
├── public_market.py            # ⚙️ 公网只读代理网关（ETag / Gzip / 写接口鉴权）
├── overview_board.py           # 📊 总览大屏只读聚合层
├── multi_market.py             # 💱 多海外 → 国内实时行情撮合引擎
├── tradeup_engine.py           # 🔥 CS2 归一化磨损汰换核心公式
├── tradeup_sniper.py           # 🔥 实单炼金扫描器
├── tradeup_custom.py           # 🔥 自定义贴链接模拟汰换
├── domestic_exact.py           # 🇨🇳 国内平台单件盘口适配器
├── whale_radar.py              # 🐋 公开库存大商监控、倒排雷达与做 T 监测
├── whale_clusters.py           # 🤝 盘口团伙聚类引擎
├── stealth_radar.py            # 🕵️ 全市场在售缩量监测
├── firepulse_sync.py           # 📡 FirePulse 公开大户与 30 日日线同步
├── steamdt_sync.py             # 📡 SteamDT 大盘指数与 60 天日 K 线同步
├── major_alerts.py             # 🔔 高价值重大信号推送调度
├── deploy/                     # 🚀 systemd 服务模板与 .env.example 配置模板
└── test_*.py                   # ✅ 220 项全模块单元测试
```

---

## 🛠 开发与协作建议

- **只改前端 UI / 交互**：直接阅读 [`frontend/README.md`](frontend/README.md)，运行 `python frontend/dev_preview.py --port 8080` 即可离线热修改 `frontend/market.html`，改完执行 `python -m unittest test_public_market.py test_market_web.py`。
- **扩展后端数据源 / 策略**：核心采集与分析模块均通过独立 SQLite WAL 库解耦，可按需替换评分公式、新增交易平台适配器或接入自定义推送渠道。
- **生产部署参考**：[`deploy/`](deploy/) 目录提供了完整的 Linux `systemd --user` 守护进程单元模板。

---

## ⚠️ 免责声明

本项目仅供行情数据聚合、量化研究与学习交流使用，**不提供自动下单、自动交易功能，也不构成任何投资建议**。请严格遵守各交易平台的服务条款与请求频率限制，自行妥善保管个人 API 密钥与账号凭据。
