"""前端一键本地预览服务器（默认内置全套离线模拟数据，零外部依赖、零后端配置）。

用法：
  # 默认模式：纯离线模拟数据预览全部 5 大功能模块（总览大屏 / 多平台套利 / 炼金炉子 / 大商雷达 / 全市场查价）
  python frontend/dev_preview.py --port 8080

  # 联调模式：转发 API 到自己本地启动的后端 (python market_web.py)
  python frontend/dev_preview.py --port 8080 --backend http://127.0.0.1:8765

修改 frontend/market.html 后刷新浏览器即实时生效。
"""
import argparse
import gzip
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

FRONT_DIR = Path(__file__).resolve().parent


def build_mock_bundle() -> dict:
    """生成一套结构与真实后端 100% 一致的离线模拟数据，供前端布局与交互开发使用。"""
    now = int(time.time())
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    today_dk = int((now + 28800) // 86400)

    def _dates(n=14):
        return [(epoch + timedelta(days=today_dk - n + 1 + i)).strftime("%m-%d") for i in range(n)]

    dates14 = _dates(14)
    broad_hist = [[now - (24 - i) * 3600, round(742.0 + i * 0.95 + (i % 3) * 0.4, 2)] for i in range(25)]

    sample_arb = [
        dict(
            id="arb-1", name="AK-47 | Redline (Field-Tested)", cn="AK-47 | 红线 (久经沙场)", template="1414", buff_id="33960",
            buy_source="csfloat", sell_source="uu", buy_cents=14200, sell_ask=16450, sell_ask_cents=16450,
            sell_bid=15800, sell_bid_cents=15800, net_ask_cents=1780, net_ask_pct=0.1254,
            net_bid_cents=1140, net_bid_pct=0.0803, skew_sec=14, strict30=1,
            buy_native=2125, buy_usd=21.25, buy_ts=now - 18, sell_ts=now - 4, buy_observed=now - 18, sell_observed=now - 4, sell_vol=642, sell_volume=642,
            deposit_cents=144, sell_fee_cents=165,
            buy_url="https://csfloat.com/search?market_hash_name=AK-47%20%7C%20Redline%20(Field-Tested)",
            sell_url="https://www.youpin898.com/",
            dumpRisk=None,
        ),
        dict(
            id="arb-2", name="AWP | Asiimov (Field-Tested)", cn="AWP | 二西莫夫 (久经沙场)", template="1520", buff_id="34066",
            buy_source="skinport", sell_source="buff", buy_cents=71800, sell_ask=81500, sell_ask_cents=81500,
            sell_bid=79200, sell_bid_cents=79200, net_ask_cents=6840, net_ask_pct=0.0953,
            net_bid_cents=4620, net_bid_pct=0.0643, skew_sec=22, strict30=1,
            buy_native=10750, buy_usd=107.5, buy_ts=now - 26, sell_ts=now - 4, buy_observed=now - 26, sell_observed=now - 4, sell_vol=285, sell_volume=285,
            deposit_cents=727, sell_fee_cents=2133,
            buy_url="https://skinport.com/", sell_url="https://buff.163.com/",
            dumpRisk=dict(level="warn", tag="警惕回调", label="警惕回调", chg7d=0.158, price7dCents=70380, whaleHolders=12, whaleTradable=55, dumpableQty=55, reasons=["近7日上涨 +15.8%"]),
        ),
        dict(
            id="arb-3", name="M4A1-S | Printstream (Minimal Wear)", cn="M4A1消音版 | 印花集 (略有磨损)", template="1892", buff_id="835572",
            buy_source="csfloat", sell_source="uu", buy_cents=184000, sell_ask=208500, sell_ask_cents=208500,
            sell_bid=165500, sell_bid_cents=165500, net_ask_cents=18600, net_ask_pct=0.1011,
            net_bid_cents=-16367, net_bid_pct=-0.0889, skew_sec=9, strict30=1,
            buy_native=27545, buy_usd=275.45, buy_ts=now - 12, sell_ts=now - 3, buy_observed=now - 12, sell_observed=now - 3, sell_vol=190, sell_volume=190,
            deposit_cents=1862, sell_fee_cents=2085,
            buy_url="https://csfloat.com/", sell_url="https://www.youpin898.com/",
            dumpRisk=dict(level="high", tag="高危·勿接盘", label="高危·勿接盘", chg7d=1.27, price7dCents=91850, whaleHolders=24, whaleTradable=27, dumpableQty=27, reasons=["近7日涨幅 +127%", "监控池可砸 27 件，通用求购净余 -¥163.67"]),
        ),
        dict(
            id="arb-4", name="Sport Gloves | Vice (Minimal Wear)", cn="运动手套（★） | 迈阿密风云 (略有磨损)", template="2108", buff_id="45421",
            buy_source="csfloat", sell_source="uu", buy_cents=742100, sell_ask=779000, sell_ask_cents=779000,
            sell_bid=758000, sell_bid_cents=758000, net_ask_cents=29088, net_ask_pct=0.0392,
            net_bid_cents=8300, net_bid_pct=0.0112, skew_sec=18, strict30=1,
            buy_native=101800, buy_usd=1018.0, buy_ts=now - 20, sell_ts=now - 2, buy_observed=now - 20, sell_observed=now - 2, sell_vol=49, sell_volume=49,
            deposit_cents=7510, sell_fee_cents=7790,
            buy_url="https://csfloat.com/", sell_url="https://www.youpin898.com/",
            dumpRisk=None,
        ),
        dict(
            id="arb-5", name="USP-S | Guardian (Factory New)", cn="USP 消音版 | 守护者 (崭新出厂)", template="1305", buff_id="35890",
            buy_source="lisskins", sell_source="uu", buy_cents=4170, sell_ask=4620, sell_ask_cents=4620,
            sell_bid=4480, sell_bid_cents=4480, net_ask_cents=404, net_ask_pct=0.0969,
            net_bid_cents=265, net_bid_pct=0.0635, skew_sec=11, strict30=1,
            buy_native=572, buy_usd=5.72, buy_ts=now - 14, sell_ts=now - 3, buy_observed=now - 14, sell_observed=now - 3, sell_vol=410, sell_volume=410,
            deposit_cents=42, sell_fee_cents=46,
            buy_url="https://lis-skins.com/", sell_url="https://www.youpin898.com/",
            dumpRisk=None,
        ),
    ]

    sample_radar = [
        dict(
            name="M4A4 | The Coalition (Factory New)", cn="M4A4 | 合纵 (崭新出厂)", cat="步枪/狙击",
            holder_count=32, total_qty=186, tradable_qty=162, total_value=18972000,
            buyers_24h=3, net_qty_24h=14, buyers_7d=7, net_qty_7d=42, sellers_7d=1, net_val_7d=4284000,
            curr_price=102000, price_chg_7d=0.048, uu_stock=240, stage="低位连吸", radar_score=285.4,
            updated_at=now - 20, buy_14d=56, sell_14d=8, buy_days=5, sell_days=1, buy_avg_price=99800,
            follow_score=82.5, win_prob=74, follow_grade="S", follow_tier="高胜率蹭盘",
            follow_reasons=["✓ 活跃主力参与: 示例主力甲 · 示例主力乙", "✓ 近14日净吸筹 +48 件 (5天)", "✓ 近期低位区间 (+4.8%)"],
            pan_buyers_count=2, pan_buyers_tags="模拟派系×2", originator_buyers=2, originator_names="示例主力甲 · 示例主力乙",
        ),
        dict(
            name="Desert Eagle | Ocean Drive (Factory New)", cn="沙漠之鹰 | 纵横波涛 (崭新出厂)", cat="手枪",
            holder_count=21, total_qty=128, tradable_qty=110, total_value=8704000,
            buyers_24h=2, net_qty_24h=9, buyers_7d=5, net_qty_7d=24, sellers_7d=1, net_val_7d=1632000,
            curr_price=68000, price_chg_7d=0.062, uu_stock=310, stage="低位吸筹", radar_score=212.0,
            updated_at=now - 25, buy_14d=34, sell_14d=6, buy_days=3, sell_days=1, buy_avg_price=65500,
            follow_score=71.0, win_prob=66, follow_grade="S", follow_tier="高胜率蹭盘",
            follow_reasons=["✓ 近14日净吸筹 +28 件 (3天)", "✓ 近期低位区间 (+6.2%)"],
            pan_buyers_count=1, pan_buyers_tags="模拟派系×1", originator_buyers=1, originator_names="示例主力甲",
        ),
        dict(
            name="Sir Bloody Loudmouth Darryl | The Professionals", cn="残酷的达里尔爵士（聒噪） | 专业人士", cat="探员",
            holder_count=45, total_qty=320, tradable_qty=320, total_value=11040000,
            buyers_24h=0, net_qty_24h=-28, buyers_7d=1, net_qty_7d=-92, sellers_7d=8, net_val_7d=-3174000,
            curr_price=34500, price_chg_7d=0.185, uu_stock=980, stage="警惕派发出货", radar_score=115.0,
            updated_at=now - 25, buy_14d=14, sell_14d=126, buy_days=1, sell_days=6, buy_avg_price=31200,
            follow_score=28.0, win_prob=32, follow_grade="D", follow_tier="回避砸盘",
            follow_reasons=["✗ 近14日净出货 -112 件"],
            pan_buyers_count=0, pan_buyers_tags="", originator_buyers=0, originator_names="",
        ),
    ]

    sample_roster = [
        dict(
            id="76561198000000001", label="示例主力甲", tier="S", pinned=1, auto_added=0,
            last_ok=now - 120, last_try=now - 120, status="正常", total_items=382, priced_items=370,
            total_value=168500000, main_cat="步枪/狙击", origin="manual", role_tag="活跃操盘号",
            operator_score=86.0, turnover_score=28.0, prophet_score=34.0, shadow_score=18.0,
            moves_7d=48, surge_hits=5, pan_tags="示例派系A",
            alpha_score=88.5, alpha_tier="originator", alpha_win_rate=0.875, alpha_lead_hrs=124.0,
            alpha_campaigns=8, alpha_wins=7, alpha_avg_gain=0.285,
        ),
        dict(
            id="76561198000000002", label="示例巨鲸乙", tier="S", pinned=0, auto_added=1,
            last_ok=now - 180, last_try=now - 180, status="正常", total_items=615, priced_items=590,
            total_value=245000000, main_cat="手套", origin="firepulse", role_tag="重仓持仓号",
            operator_score=74.0, turnover_score=24.0, prophet_score=22.0, shadow_score=12.0,
            moves_7d=64, surge_hits=3, pan_tags="示例派系B",
            alpha_score=64.0, alpha_tier="early_alpha", alpha_win_rate=0.75, alpha_lead_hrs=36.0,
            alpha_campaigns=4, alpha_wins=3, alpha_avg_gain=0.19,
        ),
        dict(
            id="76561198000000003", label="示例跟盘丙", tier="A", pinned=0, auto_added=1,
            last_ok=now - 360, last_try=now - 360, status="正常", total_items=190, priced_items=180,
            total_value=78000000, main_cat="探员", origin="domestic_graph", role_tag="常规观察",
            operator_score=41.0, turnover_score=14.0, prophet_score=8.0, shadow_score=6.0,
            moves_7d=18, surge_hits=0, pan_tags="",
            alpha_score=24.0, alpha_tier="follower", alpha_win_rate=0.25, alpha_lead_hrs=-38.0,
            alpha_campaigns=4, alpha_wins=1, alpha_avg_gain=0.04,
        ),
    ]

    sample_tsigs = [
        dict(
            sig_id="dump_exit:76561198000000002:Sir Bloody Loudmouth Darryl | The Professionals",
            kind="dump_exit", kind_label="巨鲸砸盘清仓", sid="76561198000000002", label="示例巨鲸乙",
            whale_value=245000000, is_mega=1, pan_tags="示例派系B", alpha_tier="early_alpha",
            name="Sir Bloody Loudmouth Darryl | The Professionals", cn="残酷的达里尔爵士（聒噪） | 专业人士",
            sell_qty=84, buy_qty=0, remain_qty=0, sell_val=2898000, buy_val=0,
            curr_price=34500, chg_7d=0.185, pool_net_14d=-112,
            note="14日累计出货 84 件 · 该品已清仓 · 全池净出 112 件", last_at=now - 600, score=210.0,
        ),
        dict(
            sig_id="swing_t:76561198000000001:M4A4 | The Coalition (Factory New)",
            kind="swing_t", kind_label="巨鲸疑似做T", sid="76561198000000001", label="示例主力甲",
            whale_value=168500000, is_mega=1, pan_tags="示例派系A", alpha_tier="originator",
            name="M4A4 | The Coalition (Factory New)", cn="M4A4 | 合纵 (崭新出厂)",
            sell_qty=18, buy_qty=26, remain_qty=45, sell_val=1872000, buy_val=2548000,
            curr_price=102000, chg_7d=0.048, pool_net_14d=48,
            note="14日高抛 18 件 / 接回 26 件 · 现留底仓 45 件", last_at=now - 1200, score=178.0,
        ),
    ]

    sample_clusters = [
        dict(
            id="c_coalition_1", name="M4A4 | 合纵 + 纵横波涛", kind="多品同构团伙",
            member_count=5, blind_count=1, originator_count=2, friend_edges=3,
            total_value=491500000, avg_sim=0.62, score=128.4, updated_at=now - 60,
            core_items=[dict(name="M4A4 | The Coalition (Factory New)", cn="M4A4 | 合纵 (崭新出厂)", cat="步枪/狙击", holders=5, total_qty=120, tradable_qty=108, total_val=12240000, chg_7d=0.048, buyers_7d=3)],
            next_targets=[dict(name="Desert Eagle | Ocean Drive (Factory New)", cn="沙漠之鹰 | 纵横波涛 (崭新出厂)", cat="手枪", holders=4, total_qty=72, tradable_qty=64, total_val=4896000, chg_7d=0.062, buyers_7d=2)],
            members=[dict(id=w["id"], label=w["label"], tier=w["tier"], role_tag=w["role_tag"], pan_tags=w["pan_tags"], alpha_tier=w["alpha_tier"], alpha_score=w["alpha_score"], alpha_lead_hrs=w["alpha_lead_hrs"], alpha_wins=w["alpha_wins"], alpha_campaigns=w["alpha_campaigns"], total_value=w["total_value"], total_items=w["total_items"], operator_score=w["operator_score"], sim=0.68, blind_spot=False) for w in sample_roster[:2]],
        )
    ]

    sample_stealth = [
        dict(
            name="Sticker | Sample Holo | Major 2024", cn="印花 | 示例全息 | 2024锦标赛", cat="印花",
            template=99001, uu_url="https://www.youpin898.com/", cf_url="https://csfloat.com/",
            score=78.5, grade="S", tier="显著缩量", pattern="常规缩量",
            track="blind", track_label="盲区新小号",
            base_stock=420, curr_stock=238, drain_qty=182, drain_pct=0.4333,
            base_uu_cents=2850, curr_uu_cents=2920, curr_bid_cents=2810,
            price_chg=0.0246, bid_ratio=0.9623, swept_cents=525000, cf_stock_chg=-0.18,
            down_steps=6, total_steps=12, single_drop_share=0.14, span_hours=72.0,
            whale_holders=0, whale_buy_14d=0, whale_sell_14d=0, pan_buyers_tags="",
            reasons=["✓ 在售下降 43.3% (420→238)", "✓ 期间价偏 +2.5% · 估算扫货 ¥5250"],
        ),
        dict(
            name="Tec-9 | Bamboo Forest (Factory New)", cn="Tec-9 | 竹林 (崭新出厂)", cat="枪械",
            template=99002, uu_url="https://www.youpin898.com/", cf_url="https://csfloat.com/",
            score=72.0, grade="S", tier="显著缩量", pattern="常规缩量",
            track="resonance", track_label="双轨共振",
            base_stock=185, curr_stock=114, drain_qty=71, drain_pct=0.3838,
            base_uu_cents=16500, curr_uu_cents=17100, curr_bid_cents=16200,
            price_chg=0.0364, bid_ratio=0.9474, swept_cents=1192800, cf_stock_chg=-0.22,
            down_steps=5, total_steps=12, single_drop_share=0.16, span_hours=72.0,
            whale_holders=6, whale_buy_14d=18, whale_sell_14d=2, pan_buyers_tags="示例派系A",
            reasons=["✓ 在售下降 38.4% (185→114)", "✓ 期间价偏 +3.6% · 估算扫货 ¥11928"],
        ),
    ]

    sample_furnaces = [
        dict(
            id="mock_f_1", kind="live_pure", title="示例收藏品 · 10换1", col_cn="示例收藏品",
            from_r=3, to_r=4, stattrak=False, is_gold=False, is_mixed_col=False, domestic_only=True,
            blind_count=0, buy_mode="live", low_float=False, sources=["buff", "uu"], all_unlocked=True,
            total_cost=4850, ev_cents=6120, ev_profit=1270, roi_pct=126.19, win_prob=0.6, max_mult=2.45,
            avg_norm=0.062, max_norm=0.07, headroom=0.008, covered_prob=1.0,
            in_chg_7d=0.012, out_chg_7d=0.095, lag_spread=0.083,
            top_outcome_cn="M4A4 | 示例保密 (崭新出厂)", top_outcome_prob=0.5, top_outcome_net=9200,
            outcome_count=2, tags=["纯国内", "正期望"],
            exact_items=[dict(slot=i + 1, source="buff" if i < 6 else "uu", lid=f"sim_{i+1}", mhn="MP9 | Sample (Factory New)", cn="MP9 | 示例受限 (崭新出厂)", wear_cn="崭新出厂", float=round(0.032 + i * 0.003, 6), norm=round(0.055 + i * 0.001, 5), cost_cents=485, unlocked=True, url="https://buff.163.com/") for i in range(10)],
            outcomes=[
                dict(skin="M4A4 | Sample A", mhn="M4A4 | Sample A (Factory New)", cn="M4A4 | 示例保密 (崭新出厂)", wear="Factory New", wear_cn="崭新出厂", out_float=0.0434, prob=0.5, net_cents=9200, ask_cents=9450, sell_src="uu", sell_vol=120, url="https://www.youpin898.com/", profit_cents=4350, mult=1.897),
                dict(skin="Glock-18 | Sample B", mhn="Glock-18 | Sample B (Factory New)", cn="格洛克18型 | 示例产出 (崭新出厂)", wear="Factory New", wear_cn="崭新出厂", out_float=0.0434, prob=0.5, net_cents=3040, ask_cents=3120, sell_src="uu", sell_vol=210, url="https://www.youpin898.com/", profit_cents=-1810, mult=0.627),
            ],
            at=now - 30,
        )
    ]

    overview = dict(
        at=now,
        broadIndex=dict(index=765.40, diff=18.25, ratio=2.44, updateTime=now - 60, syncedAt=now - 60, history=broad_hist),
        aum=dict(
            totalValueCents=49150000000, totalItems=184200, valuedWhales=1280, activeWhales=1420,
            ge5wWhales=980, ge5wValueCents=46800000000, panWhales=96, originatorWhales=48, syncedWhales=1120,
            clusterCount=24, clusterValueCents=12400000000,
            flow24h=dict(buyCents=1420000000, sellCents=1180000000, netCents=240000000, buyQty=860, sellQty=710, buyPct=55),
            flow14d=dict(buyCents=9650000000, sellCents=8420000000, netCents=1230000000, buyQty=5420, sellQty=4680, buyPct=53),
            syndicates=[
                dict(name="示例派系A", count=42, valueCents=9800000000, sharePct=0.20, filterKey="pan_any"),
                dict(name="示例派系B", count=36, valueCents=7400000000, sharePct=0.15, filterKey="pan_any"),
            ],
            categories=[
                dict(cat="步枪/狙击", skus=420, valueCents=16500000000, buy14d=820, sell14d=610),
                dict(cat="手套", skus=110, valueCents=9800000000, buy14d=190, sell14d=140),
                dict(cat="刀具", skus=180, valueCents=6400000000, buy14d=210, sell14d=195),
                dict(cat="手枪", skus=240, valueCents=4200000000, buy14d=460, sell14d=320),
            ],
        ),
        workDelta=dict(
            whalesSynced1h=128, whalesSynced24h=1120, candsNew1h=240, candsNew24h=3820, candsPending=4200,
            surgeHits1h=12, surgeHits24h=96, events1h=185, events24h=4620,
            hourlyActivity=[12, 18, 15, 22, 19, 14, 16, 25, 31, 28, 35, 42, 38, 45, 52, 49, 58, 64, 55, 62, 71, 68, 76, 82],
            majorSent24h=5, quotesPerMin=480, matchUs=620, totalQuotes=28400, sourcesOnline=8, sourcesTotal=9,
            arbTotal=2840, strict30Count=28, askPassCount=114, stealthScanned=16800, stealthBatches=72,
            stealthBlind=34, stealthResonance=12, stealthS=6, tradeupEv110=18, tradeupEv100=64, tradeupBestRoi=126.19,
            followSCount=2,
        ),
        topOpps=dict(
            follow=[dict(name=r["name"], cn=r["cn"], grade=r["follow_grade"], win_prob=r["win_prob"], buy_14d=r["buy_14d"], sell_14d=r["sell_14d"], buy_days=r["buy_days"], curr_price=r["curr_price"], pan_tags=r["pan_buyers_tags"]) for r in sample_radar[:2]],
            stealth=[dict(name=r["name"], cn=r["cn"], track=r["track"], track_label=r["track_label"], drain_pct=r["drain_pct"], price_chg=r["price_chg"], swept_cents=r["swept_cents"]) for r in sample_stealth],
            tradeup=[dict(id=f["id"], title=f["title"], platforms="BUFF/UU", total_cost=f["total_cost"], win_prob=f["win_prob"], roi_pct=f["roi_pct"], ev_profit=f["ev_profit"]) for f in sample_furnaces],
            arb=[dict(id=a["id"], cn=a["cn"], buy_source=a["buy_source"], sell_source=a["sell_source"], skew_sec=a["skew_sec"], net_ask_pct=a["net_ask_pct"], net_ask_cents=a["net_ask_cents"]) for a in sample_arb[:2]],
        ),
        ticker=[
            dict(tag="跟庄 S级", tone="", text="M4A4 | 合纵 (崭新出厂) 胜率 74% · 吸56/出8", jumpTab="whales", jumpSeg="all", jumpKey="M4A4 | The Coalition (Factory New)"),
            dict(tag="实单炼金", tone="warn", text="示例收藏品 10换1 ROI 126.2% · 净利 +¥12.70", jumpTab="tradeup", jumpSeg="all", jumpKey="mock_f_1"),
            dict(tag="盲区潜伏", tone="violet", text="印花 | 示例全息 存量 -43.3% · 价 +2.5%", jumpTab="whales", jumpSeg="stealth", jumpKey="Sticker | Sample Holo | Major 2024"),
        ],
        liveFeed=[
            dict(at=now - 120, kind="surge", tag="🐋 巨鲸砸盘清仓", title="示例巨鲸乙 · 残酷的达里尔爵士（聒噪）", metric="14日出84件 · 已清仓 (¥2.9万)", tone="down", jumpTab="whales", jumpSeg="surge", jumpKey="76561198000000002"),
            dict(at=now - 300, kind="whale", tag="大商吸筹", title="示例主力甲 买入 M4A4 | 合纵 (崭新出厂)", metric="+12件 · ¥1.2万", tone="up", jumpTab="whales", jumpSeg="all", jumpKey="M4A4 | The Coalition (Factory New)"),
            dict(at=now - 600, kind="sys", tag="模拟环境", title="前端离线 Mock 预览模式已就绪", metric="零后端依赖 · 全界面可交互", tone="muted", jumpTab="overview", jumpSeg="all", jumpKey=""),
        ],
    )

    multi = dict(
        rate=6.68, arbAt=now - 5, arbTotal=len(sample_arb), strict30Count=len(sample_arb), askPassCount=len(sample_arb),
        arbitrage=sample_arb, anomalies=[],
        sources=[
            dict(source="csfloat", label="CSFloat", side="overseas", status="ok", count=4200, updated=now - 10),
            dict(source="uu", label="悠悠有品", side="domestic", status="ok", count=16800, updated=now - 8),
            dict(source="buff", label="网易 BUFF", side="domestic", status="ok", count=14200, updated=now - 12),
            dict(source="skinport", label="Skinport", side="overseas", status="ok", count=9600, updated=now - 40),
        ],
        perf=dict(updates_per_min=480, match_us=620, total_quotes=28400),
    )

    whales = dict(
        summary=dict(
            totalWhales=1420, maxWhales=20000, syncedWhales=1120, ge5wCount=980, megaWhaleCount=36,
            originatorCount=48, earlyAlphaCount=62, clusterCount=len(sample_clusters), tSignalCount=len(sample_tsigs),
            trackedItems=4260, radarHotCount=128, highWinCount=18, discoveredCount=24, pendingBlindCount=4200,
            surgeHunterCount=0, radarAt=now - 20,
        ),
        radar=sample_radar, clusters=sample_clusters, tSignals=sample_tsigs, surgeHunters=[],
        cfRadar=[], candidates=[], roster=sample_roster,
    )

    stealth = dict(
        at=now - 20,
        summary=dict(totalScanned=16800, matchedCount=len(sample_stealth), sCount=2, blindSpotCount=1, resonanceCount=1, batches=72),
        items=sample_stealth,
    )

    tradeup_live = dict(
        at=now - 30,
        summary=dict(ev110Count=18, ev100Count=64, bestRoi=126.19, domesticOnlyCount=12),
        furnaces=sample_furnaces, ref_furnaces=[],
        domesticStatus=dict(buff="mock", uu="mock", c5="off", igxe="off"),
    )

    base = dict(
        now=now, rate=6.68, feed=now - 10, uuList=now - 12, expired=False, authed=False,
        htmlVer="dev-mock", overview=overview, multi=multi, whales=whales, stealth=stealth,
        tradeupLive=tradeup_live, tradeup=dict(at=now, items=[]), reviews=[], pool=[],
        uuBoard=dict(covered5m=520, round=12, roundPos=420, roundTotal=1000),
        csfloatQuota=dict(used=42, limit=180),
    )

    daily_flow = [[d, (i % 4) * 3 if i < 11 else 8, (i % 3) if i > 8 else 1, ((i % 4) * 3) - (i % 3), 98000 + i * 320] for i, d in enumerate(dates14)]
    stealth_series = [[now - (24 - i) * 3600, 2850 + (i % 3) * 25, 420 - i * 8, 2760 + (i % 3) * 20, 48 - i] for i in range(25)]

    return dict(
        base=base, sample_radar=sample_radar, sample_roster=sample_roster,
        sample_stealth=sample_stealth, sample_arb=sample_arb, sample_furnaces=sample_furnaces,
        daily_flow=daily_flow, stealth_series=stealth_series, now=now,
    )


def make_handler(backend_url: str | None, fallback_mock: bool = False):
    backend = backend_url.rstrip("/") if backend_url else None

    class PreviewHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            print(f"[preview] {self.address_string()} {fmt % args}", flush=True)

        def _send(self, status: int, body: bytes, ctype: str):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status: int = 200):
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _serve_local_html(self, name: str):
            p = FRONT_DIR / name
            if not p.is_file():
                return self._send(404, b"Not Found", "text/plain; charset=utf-8")
            raw = p.read_bytes()
            ver = str(p.stat().st_mtime_ns).encode("ascii")
            self._send(200, raw.replace(b"__HTML_VER__", ver), "text/html; charset=utf-8")

        def _serve_mock(self, route: str, qs: dict):
            m = build_mock_bundle()
            now = m["now"]
            if route == "/api":
                return self._json(m["base"])
            if route == "/multi/prices":
                items = [
                    [
                        a["name"], a["cn"], a.get("template", "1001"), a.get("buff_id", "33000"),
                        a["buy_source"], a["buy_cents"], a.get("buy_native"), a.get("buy_ts", now - 15),
                        a["sell_source"], a["sell_ask_cents"], a["sell_bid_cents"], a["sell_volume"], a.get("sell_ts", now - 5),
                        a["net_ask_pct"], 3, 2,
                    ]
                    for a in m["sample_arb"]
                ]
                return self._json(dict(at=m["base"]["multi"]["arbAt"], items=items))
            if route == "/multi/item":
                nm = (qs.get("name") or [m["sample_arb"][0]["name"]])[0]
                a = next((x for x in m["sample_arb"] if x["name"] == nm), m["sample_arb"][0])
                return self._json(dict(
                    now=now,
                    meta=dict(name=a["name"], cn=a["cn"], template=a.get("template", "1001"), buff_id=a.get("buff_id", "33000")),
                    quotes=[
                        dict(source="csfloat", label="CSFloat", side="buy", currency="USD", ask_cents=a["buy_cents"], ask_native=a.get("buy_native", 2125), bid_cents=None, volume=86, observed=now - 12, direct=1, url=a["buy_url"]),
                        dict(source="uu", label="悠悠有品", side="sell", currency="CNY", ask_cents=a["sell_ask_cents"], bid_cents=a["sell_bid_cents"], volume=a["sell_volume"], observed=now - 8, direct=1, url=a["sell_url"]),
                        dict(source="buff", label="网易 BUFF", side="sell", currency="CNY", ask_cents=a["sell_ask_cents"] + 150, bid_cents=a["sell_bid_cents"] - 100, volume=240, observed=now - 14, direct=1, url="https://buff.163.com/"),
                    ],
                    pairs=[a],
                    history=dict(
                        uu=[[now - (12 - i) * 3600, a["sell_ask_cents"] - 300 + i * 35, a["sell_bid_cents"], 180] for i in range(13)],
                        csfloat=[[now - (12 - i) * 3600, a["buy_cents"] - 150 + i * 20, None, 65] for i in range(13)],
                    ),
                    hourly=[[now - (24 - i) * 3600, a["buy_cents"] - 200 + i * 12, a["sell_ask_cents"] - 350 + i * 18] for i in range(25)],
                    dumpRisk=a["dumpRisk"],
                    whaleHolders=dict(
                        count=2, totalQty=58, tradableQty=46, net7d=14, buyers7d=2, stage="低位连吸",
                        topHolders=[dict(steam_id="76561198000000001", label="示例主力甲", tier="S", qty=36, tradable_qty=30, delta_7d=10)],
                        cfSellers=[
                            dict(sid="76561198000000001", label="CSFloat大商 · Lunar", tier="S", trades=18, usd=round(a["buy_usd"], 2)),
                            dict(sid="76561198000000001", label="CSFloat大商 · Lunar", tier="S", trades=18, usd=round(a["buy_usd"], 2)),
                            dict(sid="76561198000000002", label="CSFloat大商 · Frost", tier="A", trades=9, usd=round(a["buy_usd"] * 1.015, 2), float=0.0742),
                        ],
                    ),
                ))
            if route == "/whale/search":
                q = (qs.get("q") or [""])[0].lower()
                items = [r for r in m["sample_radar"] if not q or q in (r["cn"] + r["name"]).lower()]
                return self._json(dict(q=q, items=items))
            if route == "/whale/item":
                nm = (qs.get("name") or [m["sample_radar"][0]["name"]])[0]
                r = next((x for x in m["sample_radar"] if x["name"] == nm), m["sample_radar"][0])
                holders = [dict(steam_id=w["id"], label=w["label"], tier=w["tier"], qty=45 - i * 12, tradable_qty=40 - i * 10, value_cents=(r["curr_price"] or 50000) * (45 - i * 12), share_pct=0.06, role_tag=w["role_tag"], pan_tags=w["pan_tags"], alpha_tier=w["alpha_tier"], alpha_score=w["alpha_score"], alpha_lead_hrs=w["alpha_lead_hrs"], alpha_wins=w["alpha_wins"], alpha_campaigns=w["alpha_campaigns"], whale_total_value=w["total_value"], buy_qty_14d=14 - i * 4, sell_qty_14d=i * 3, buy_days=4 - i, sell_days=i, delta_7d=8 - i * 5) for i, w in enumerate(m["sample_roster"])]
                return self._json(dict(
                    name=r["name"], summary=r,
                    flowSummary=dict(buy14d=r["buy_14d"], sell14d=r["sell_14d"], net14d=r["buy_14d"] - r["sell_14d"], buyDays=r["buy_days"], sellDays=r["sell_days"], buyAvgPrice=r["buy_avg_price"], whaleProfitPct=0.022),
                    dailyFlow=m["daily_flow"], holders=holders,
                    events=[dict(steam_id=m["sample_roster"][0]["id"], label="示例主力甲", at=now - 1800, delta=6, est_value=612000, action="buy")],
                    quotes=[
                        dict(source="uu", label="悠悠有品", side="domestic", currency="CNY", ask_cents=r["curr_price"], bid_cents=int((r["curr_price"] or 0) * 0.96), volume=r["uu_stock"], observed=now - 15, direct=1, url="https://www.youpin898.com/"),
                        dict(source="buff", label="网易 BUFF", side="domestic", currency="CNY", ask_cents=int((r["curr_price"] or 0) * 1.01), bid_cents=int((r["curr_price"] or 0) * 0.95), volume=180, observed=now - 30, direct=1, url="https://buff.163.com/"),
                    ],
                ))
            if route == "/whale/account":
                sid = (qs.get("id") or [m["sample_roster"][0]["id"]])[0]
                w = next((x for x in m["sample_roster"] if x["id"] == sid), m["sample_roster"][0])
                r0 = m["sample_radar"][0]
                return self._json(dict(
                    **w, tradable_items=w["total_items"] - 12,
                    alpha=dict(
                        tier=w["alpha_tier"], score=w["alpha_score"], win_rate=w["alpha_win_rate"],
                        lead_hrs=w["alpha_lead_hrs"], avg_gain=w["alpha_avg_gain"],
                        campaigns=w["alpha_campaigns"], wins=w["alpha_wins"],
                        history=[dict(name=r0["name"], cn=r0["cn"], qty=16, entry_at=now - 8 * 86400, entry_price=88000, peak_price=114000, curr_price=102000, gain=0.2955, lead_hrs=124.0, peer_count=9, is_win=True)],
                        fresh_buys=[dict(name=m["sample_radar"][1]["name"], cn=m["sample_radar"][1]["cn"], qty=8, last_at=now - 3600, first_at=now - 7200, entry_price=67500, curr_price=68000, gain=0.0074, lead_hrs=18.0, peer_count=3)],
                    ),
                    tradeSummary=dict(tradeCount=12, buyQty=38, buyValue=2840000, buySharePct=0.017, sellQty=12, sellValue=960000, sellSharePct=0.006, withdrawQty=0, withdrawValue=0, netValue=1880000),
                    categories=[dict(cat="步枪/狙击", qty=180, value=98000000, priced=180, tradable_qty=170), dict(cat="手枪", qty=120, value=42000000, priced=120, tradable_qty=115)],
                    holdings=[dict(name=r["name"], cn=r["cn"], cat=r["cat"], qty=32, tradable_qty=28, price=r["curr_price"], value=(r["curr_price"] or 0) * 32, share_pct=0.08, chg_7d=r["price_chg_7d"], delta_7d=6) for r in m["sample_radar"]],
                    events=[dict(at=now - 3600, name=r0["name"], cn=r0["cn"], cat=r0["cat"], delta=8, qty=8, action="buy", action_label="进货加仓", unit_price=r0["curr_price"], est_value=(r0["curr_price"] or 0) * 8, share_pct=0.005, chg_7d=r0["price_chg_7d"])],
                ))
            if route == "/stealth/search":
                q = (qs.get("q") or [""])[0].lower()
                return self._json(dict(q=q, items=[x for x in m["sample_stealth"] if not q or q in (x["cn"] + x["name"]).lower()]))
            if route == "/stealth/item":
                nm = (qs.get("name") or [m["sample_stealth"][0]["name"]])[0]
                s = next((x for x in m["sample_stealth"] if x["name"] == nm), m["sample_stealth"][0])
                return self._json(dict(now=now, name=s["name"], cn=s["cn"], cat=s["cat"], uu_url=s["uu_url"], cf_url=s["cf_url"], spanHours=72.0, signal=s, series=m["stealth_series"], holders=[], quotes=[]))
            if route == "/tradeup/list":
                return self._json(m["base"]["tradeupLive"])
            if route == "/tradeup/search":
                return self._json(dict(items=[]))
            return self._json(dict(ok=True, mock=True))

        def _proxy(self, method: str = "GET"):
            url = backend + self.path
            data = None
            headers = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"}
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(n) if n > 0 else b""
                headers["Content-Type"] = self.headers.get("Content-Type") or "application/x-www-form-urlencoded"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    body = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        body = gzip.decompress(body)
                    self._send(resp.status, body, resp.headers.get("Content-Type") or "application/json; charset=utf-8")
            except urllib.error.HTTPError as exc:
                self._send(exc.code, exc.read(), exc.headers.get("Content-Type") or "text/plain; charset=utf-8")
            except Exception as exc:
                if fallback_mock and method == "GET":
                    parts = urlsplit(self.path)
                    return self._serve_mock(parts.path, parse_qs(parts.query))
                self._send(502, f"Proxy error ({backend}): {exc}".encode("utf-8"), "text/plain; charset=utf-8")

        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path in ("/", "/index.html", "/market.html"):
                return self._serve_local_html("market.html")
            if parts.path in ("/signin", "/signin.html"):
                return self._serve_local_html("signin.html")
            if backend:
                return self._proxy("GET")
            return self._serve_mock(parts.path, parse_qs(parts.query))

        def do_POST(self):
            if backend:
                return self._proxy("POST")
            return self._json(dict(ok=True, mock=True, message="当前为离线 Mock 预览模式"))

    return PreviewHandler


def main():
    ap = argparse.ArgumentParser(description="CS2 行情终端前端本地热预览（默认离线模拟数据）")
    ap.add_argument("--port", type=int, default=8080, help="本地预览端口（默认 8080）")
    ap.add_argument("--backend", default="", help="可选：本地后端地址，例如 http://127.0.0.1:8765（留空使用内置离线模拟数据）")
    ap.add_argument("--fallback-mock", action="store_true", help="联调后端不可达时自动降级到离线模拟数据")
    args = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.backend or None, args.fallback_mock))
    mode = f"API 转发 → {args.backend}" if args.backend else "内置离线模拟数据（Mock Mode）"
    print(f"前端预览已启动：http://127.0.0.1:{args.port}  [{mode}]", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
