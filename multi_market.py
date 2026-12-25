"""多海外平台低买 → 国内平台（UU/BUFF/C5）高卖 并发内存增量实时引擎（v2）。

架构升级：
1. 内存增量撮合（MarketBook）：16,875 款 × 9 平台全量底簿常驻内存，每次仅对发生价格/库存变动的饰品做微秒级增量套利重算；
2. 8 路并发独立采集线程：本地 UU/CSFloat(2s)、Market.CSGO(15s)、LisSkins(15s)、Waxpeer minified(20s)、
   BUFF 免登录双并发盘口/无条件求购核查、Skinport(5m Brotli)、OpenSkin(3m)、CSFloat 公共价表(2m)、C5(15m)；
3. HTTP ETag / If-Modified-Since 条件请求（304 零解析跳过）+ curl 完整传输校验（彻底消除截断 JSONDecodeError）；
4. 严格只读复用现役 行情.sqlite / 悠悠列表.sqlite / live.sqlite，绝不触碰或重复消耗 CSFloat 180/h 私有额度与 UU 浏览器配额。
"""
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, quote, urlsplit

import horizon

ROOT = Path(__file__).resolve().parent
DB_NAME = "multi.sqlite"
DEFAULT_PROXY = os.environ.get("MULTI_PROXY") or os.environ.get("OPENSKIN_PROXY") or "http://127.0.0.1:7890"

BUY_SOURCES = ("csfloat", "skinport", "marketcsgo", "waxpeer", "lisskins")
SELL_SOURCES = ("uu", "buff", "c5")
REF_SOURCES = ("steam",)

SOURCE_META = {
    "csfloat": dict(label="CSFloat", side="buy", currency="USD", sell_fee_bps=0, cashout_bps=0, interval=120, proxy=True,
                    note="复用 live.sqlite(2s) + 免密钥公共价表(2m/304)"),
    "skinport": dict(label="Skinport", side="buy", currency="USD", sell_fee_bps=0, cashout_bps=0, interval=300, proxy=True,
                     note="官方可交易全量(Brotli，严守 8 次/5 分限额)"),
    "marketcsgo": dict(label="Market.CSGO", side="buy", currency="USD", sell_fee_bps=0, cashout_bps=0, interval=15, proxy=True,
                       note="并发官方秒级在售(15s + ETag 304)"),
    "waxpeer": dict(label="Waxpeer", side="buy", currency="USD", sell_fee_bps=0, cashout_bps=0, interval=20, proxy=True,
                    note="并发轻量化 minified=1 全量(20s，体积-80%)"),
    "lisskins": dict(label="LisSkins", side="buy", currency="USD", sell_fee_bps=0, cashout_bps=0, interval=15, proxy=True,
                     note="并发轻量化全量含立即交易价(15s + 304)"),
    "uu": dict(label="悠悠有品", side="sell", currency="CNY", sell_fee_bps=0, cashout_bps=100, interval=2, proxy=False,
               note="2s 只读复用 悠悠列表.sqlite + OpenSkin 补全 · 出售0%+提现1%"),
    "buff": dict(label="网易 BUFF", side="sell", currency="CNY", sell_fee_bps=250, cashout_bps=100, interval=180, proxy=False,
                 note="双并发免登录实时盘口/无条件求购复核 + OpenSkin 3m · 出售2.5%+提现1%"),
    "c5": dict(label="C5GAME", side="sell", currency="USD", sell_fee_bps=200, cashout_bps=100, interval=900, proxy=True,
               note="CSGOTrader 全量(保留真实时间+离群过滤；配账号可升秒级) · 出售2%+提现1%"),
    "steam": dict(label="Steam", side="ref", currency="USD", sell_fee_bps=1304, cashout_bps=0, interval=180, proxy=True,
                  note="OpenSkin 3m 参考价"),
    "dmarket": dict(label="DMarket", side="buy", currency="USD", sell_fee_bps=0, cashout_bps=0, interval=0, proxy=True,
                    note="待配置 API Key (~/.config/cs2-market/dmarket.json)"),
    "shadowpay": dict(label="ShadowPay", side="buy", currency="USD", sell_fee_bps=0, cashout_bps=0, interval=0, proxy=True,
                      note="待配置 API Key (~/.config/cs2-market/shadowpay.key)"),
}

MIN_SELL_ASK_CENTS = 3000
MAX_ARB_SKEW_REF = 900
MAX_ARB_SKEW_C5 = 14400
STRICT_SKEW_SEC = 30
STRICT_FRESH_SEC = 300
HISTORY_KEEP_SEC = 26 * 3600
ANOMALY_KEEP_SEC = 24 * 3600


def ro_connect(path: Path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    return closing(db)


def init_db(db: sqlite3.Connection):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA journal_size_limit=16777216")
    db.execute("PRAGMA busy_timeout=5000")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(
            k TEXT PRIMARY KEY,
            v TEXT
        );
        CREATE TABLE IF NOT EXISTS sources(
            source TEXT PRIMARY KEY,
            label TEXT,
            side TEXT,
            currency TEXT,
            sell_fee_bps INTEGER,
            cashout_bps INTEGER,
            interval_sec INTEGER,
            updated_at INTEGER,
            ok_at INTEGER,
            item_count INTEGER,
            latency_ms INTEGER,
            status TEXT,
            note TEXT
        );
        CREATE TABLE IF NOT EXISTS item_meta(
            name TEXT PRIMARY KEY,
            cn TEXT,
            category TEXT,
            template TEXT,
            buff_id TEXT,
            icon TEXT
        );
        CREATE TABLE IF NOT EXISTS quotes(
            name TEXT NOT NULL,
            source TEXT NOT NULL,
            currency TEXT NOT NULL,
            ask_cents INTEGER,
            ask_native INTEGER,
            bid_cents INTEGER,
            bid_native INTEGER,
            volume INTEGER,
            observed INTEGER NOT NULL,
            fetched INTEGER NOT NULL,
            direct INTEGER NOT NULL DEFAULT 0,
            url TEXT,
            extra TEXT,
            PRIMARY KEY(name, source)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_quotes_source ON quotes(source, observed);
        CREATE TABLE IF NOT EXISTS history(
            name TEXT NOT NULL,
            source TEXT NOT NULL,
            ts INTEGER NOT NULL,
            ask_cents INTEGER,
            bid_cents INTEGER,
            volume INTEGER,
            PRIMARY KEY(name, source, ts)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_history_ts ON history(ts);
        CREATE TABLE IF NOT EXISTS arbitrage(
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            cn TEXT,
            category TEXT,
            template TEXT,
            buff_id TEXT,
            buy_source TEXT NOT NULL,
            sell_source TEXT NOT NULL,
            buy_native INTEGER,
            buy_cents INTEGER NOT NULL,
            buy_ts INTEGER NOT NULL,
            buy_vol INTEGER,
            buy_direct INTEGER NOT NULL DEFAULT 0,
            buy_url TEXT,
            sell_ask INTEGER NOT NULL,
            sell_bid INTEGER,
            sell_ts INTEGER NOT NULL,
            sell_vol INTEGER,
            sell_direct INTEGER NOT NULL DEFAULT 0,
            sell_url TEXT,
            gross_cents INTEGER NOT NULL,
            gross_pct REAL NOT NULL,
            deposit_cents INTEGER NOT NULL,
            sell_fee_cents INTEGER NOT NULL,
            net_ask_cents INTEGER NOT NULL,
            net_ask_pct REAL NOT NULL,
            net_bid_cents INTEGER,
            net_bid_pct REAL,
            skew_sec INTEGER NOT NULL,
            strict30 INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_arb_net ON arbitrage(strict30 DESC, net_ask_pct DESC);
        CREATE TABLE IF NOT EXISTS anomalies(
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            cn TEXT,
            source TEXT NOT NULL,
            side TEXT NOT NULL,
            prev_cents INTEGER NOT NULL,
            curr_cents INTEGER NOT NULL,
            pct REAL NOT NULL,
            prev_vol INTEGER,
            curr_vol INTEGER,
            detected_at INTEGER NOT NULL,
            url TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_anom_ts ON anomalies(detected_at DESC);
    """)
    with db:
        for src, info in SOURCE_META.items():
            status = "needs_auth" if info["interval"] == 0 else "pending"
            db.execute("""
                INSERT INTO sources
                (source, label, side, currency, sell_fee_bps, cashout_bps, interval_sec,
                 updated_at, ok_at, item_count, latency_ms, status, note)
                VALUES(?,?,?,?,?,?,?,NULL,NULL,0,NULL,?,?)
                ON CONFLICT(source) DO UPDATE SET
                    interval_sec=excluded.interval_sec,
                    note=excluded.note
            """, (src, info["label"], info["side"], info["currency"],
                  info["sell_fee_bps"], info["cashout_bps"], info["interval"],
                  status, info["note"]))


def usd_to_buy_cents(usd, rate):
    if usd is None or rate is None or usd <= 0 or rate <= 0:
        return None
    return int((Decimal(str(usd)) * Decimal(str(rate)) * 100).to_integral_value(rounding=ROUND_CEILING))


def usd_to_sell_cents(usd, rate):
    if usd is None or rate is None or usd <= 0 or rate <= 0:
        return None
    return int((Decimal(str(usd)) * Decimal(str(rate)) * 100).to_integral_value(rounding=ROUND_FLOOR))


def cny_to_cents(cny, rounding=ROUND_FLOOR):
    if cny is None or cny == "":
        return None
    try:
        dec = Decimal(str(cny))
    except Exception:
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return int((dec * 100).to_integral_value(rounding=rounding))


def funding_cents(buy_cents: int, buy_source: str = "csfloat") -> int:
    if not buy_cents or buy_cents <= 0:
        return 0
    return horizon.funding(buy_cents)


def domestic_sell_fee(sell_cents: int, sell_source: str) -> int:
    if not sell_cents or sell_cents <= 0:
        return 0
    meta = SOURCE_META.get(sell_source) or {}
    sell_bps = meta.get("sell_fee_bps", 0)
    cashout_bps = meta.get("cashout_bps", 100)
    platform_fee = (sell_cents * sell_bps + 9999) // 10000 if sell_bps else 0
    after_platform = max(0, sell_cents - platform_fee)
    cashout_fee = (after_platform * cashout_bps + 9999) // 10000 if cashout_bps else 0
    return platform_fee + cashout_fee


def calc_net(buy_cents: int, sell_cents: int, buy_source: str, sell_source: str):
    dep = funding_cents(buy_cents, buy_source)
    sfee = domestic_sell_fee(sell_cents, sell_source)
    return sell_cents - buy_cents - dep - sfee, dep, sfee


def parse_iso_ts(value):
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 1_000_000_000:
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?([+-]\d{2}:\d{2})?$", s)
        if m:
            frac = (m.group(2) or "")[:7]
            s = m.group(1) + frac + (m.group(3) or "+00:00")
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def parse_http_date(value):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def platform_url(source: str, name: str, template=None, buff_id=None, raw_url=None) -> str:
    if raw_url:
        return raw_url
    q = quote(name, safe="")
    if source == "csfloat":
        return f"https://csfloat.com/search?sort_by=lowest_price&type=buy_now&market_hash_name={q}"
    if source == "skinport":
        return f"https://skinport.com/market?search={q}&sort=price&order=asc"
    if source == "marketcsgo":
        return f"https://market.csgo.com/en/?search={q}"
    if source == "waxpeer":
        return f"https://waxpeer.com/?search={q}"
    if source == "lisskins":
        return f"https://lis-skins.com/market/csgo/?query={q}"
    if source == "uu":
        if template:
            return f"https://www.youpin898.com/market/goods-list?listType=10&templateId={template}&gameId=730"
        return f"https://www.youpin898.com/market/csgo?search={q}"
    if source == "buff":
        if buff_id:
            return f"https://buff.163.com/goods/{buff_id}"
        return f"https://buff.163.com/market/csgo#tab=selling&page_num=1&search={q}"
    if source == "c5":
        return f"https://www.c5game.com/csgo?keyword={q}"
    if source == "steam":
        return f"https://steamcommunity.com/market/listings/730/{q}"
    return ""


def http_get_json(url: str, proxy=None, headers=None, timeout=22, etag=None, if_modified_since=None, retries=1):
    """使用 curl --compressed + 完整退出码校验 + ETag/IMS 304 快速通道，杜绝截断 JSONDecodeError。"""
    last_err = None
    for attempt in range(retries + 1):
        t0 = time.monotonic()
        hdr_path = None
        try:
            fd, hdr_path = tempfile.mkstemp(prefix="cs2m_", suffix=".hdr")
            os.close(fd)
            cmd = [
                "curl", "-sSL", "--compressed", "--http2",
                "--connect-timeout", "8",
                "-m", str(timeout),
                "-A", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                "-D", hdr_path,
                "-w", "\n__HTTP_CODE__%{http_code}",
            ]
            if proxy:
                cmd += ["-x", proxy]
            req_hdrs = dict(headers or {})
            if etag:
                req_hdrs["If-None-Match"] = etag
            if if_modified_since:
                req_hdrs["If-Modified-Since"] = if_modified_since
            for k, v in req_hdrs.items():
                cmd += ["-H", f"{k}: {v}"]
            cmd.append(url)
            proc = subprocess.run(cmd, capture_output=True)
            latency = int((time.monotonic() - t0) * 1000)
            if proc.returncode != 0:
                last_err = OSError(f"curl exit {proc.returncode}: {proc.stderr.decode('utf-8', 'ignore')[:120]}")
                if attempt < retries:
                    time.sleep(0.5)
                    continue
                raise last_err
            raw = proc.stdout
            marker = b"\n__HTTP_CODE__"
            idx = raw.rfind(marker)
            if idx == -1:
                raise OSError("missing status marker")
            code = int(raw[idx + len(marker):].decode("ascii", "ignore").strip() or 0)
            body = raw[:idx]
            hdr_dict = {}
            if os.path.exists(hdr_path):
                # 取最后一段 HTTP 响应头（跳过代理 200 Connection established / 301 重定向）
                blocks = Path(hdr_path).read_text(encoding="latin-1", errors="ignore").split("\r\n\r\n")
                last_block = next((b for b in reversed(blocks) if b.strip()), "")
                for line in last_block.splitlines():
                    if ":" in line:
                        hk, hv = line.split(":", 1)
                        hdr_dict[hk.strip().lower()] = hv.strip()
            if code == 304:
                return 304, hdr_dict, None, latency
            if code != 200:
                return code, hdr_dict, None, latency
            if not body:
                raise OSError("empty body on 200")
            try:
                parsed = json.loads(body.decode("utf-8"))
            except json.JSONDecodeError as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(0.4)
                    continue
                raise
            return code, hdr_dict, parsed, latency
        finally:
            if hdr_path and os.path.exists(hdr_path):
                try:
                    os.unlink(hdr_path)
                except OSError:
                    pass
    raise last_err or OSError("http_get_json failed")


# ─────────────────────── 内存增量撮合引擎（MarketBook） ───────────────────────

def _pair_sort_key(x):
    fresh_pair = 1 if x[28] <= 600 else 0
    bid_good = 1 if (x[26] is not None and x[26] > 300 and (x[27] or 0) > 0.05) else 0
    liq = 1 if ((x[17] or 0) >= 50) else 0
    return (x[29], fresh_pair, bid_good, liq, x[25])


class MarketBook:
    """全市场内存订单簿与微秒级增量套利引擎。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.meta = {}            # name -> dict(cn, category, template, buff_id)
        self.quotes = {}          # name -> {source: tuple_row}
        self.arb_by_name = {}     # name -> [arb_tuple, ...]
        self.dirty_quotes = {}    # (name, source) -> tuple_row
        self.dirty_meta = {}      # name -> (tid, buff_id, icon)
        self.dirty_arb = False
        self.rate = 7.2
        self.last_match_us = 0
        self.total_updates = 0
        self.not_modified_304 = 0
        self.buff_checks = deque(maxlen=400)
        self.update_events = deque(maxlen=2000)

    def load_from_db(self, db: sqlite3.Connection):
        with self.lock:
            for r in db.execute("SELECT name, cn, category, template, buff_id FROM item_meta"):
                self.meta[r["name"]] = dict(r)
            for r in db.execute("""
                SELECT name, source, currency, ask_cents, ask_native, bid_cents, bid_native,
                       volume, observed, fetched, direct, url, extra
                FROM quotes WHERE ask_cents IS NOT NULL AND ask_cents > 0
            """):
                t = tuple(r)
                self.quotes.setdefault(t[0], {})[t[1]] = t
            row = db.execute("SELECT v FROM meta WHERE k='rate'").fetchone()
            if row and row["v"]:
                self.rate = float(row["v"])

    def update_meta_batch(self, updates):
        if not updates:
            return
        with self.lock:
            for tid, bid, icon, name in updates:
                m = self.meta.get(name)
                if m is not None:
                    if tid and not m.get("template"):
                        m["template"] = tid
                    if bid:
                        m["buff_id"] = bid
                self.dirty_meta[name] = (tid, bid, icon)

    def ingest_rows(self, rows, now: int):
        """内存去重防倒退写入，并仅对实际发生变化的饰品执行微秒级增量套利重算。"""
        if not rows:
            return 0, 0
        changed_names = set()
        accepted = []
        with self.lock:
            for row in rows:
                name, src = row[0], row[1]
                obs, direct = row[8], row[10]
                slot = self.quotes.setdefault(name, {})
                prev = slot.get(src)
                if prev is not None:
                    prev_obs, prev_direct = prev[8], prev[10]
                    if obs < prev_obs and not (direct > prev_direct and obs >= prev_obs - 30):
                        continue
                    # 若原有求购存在且时间差 <= 120s 而新行无求购，保留原求购
                    if row[5] is None and prev[5] is not None and obs <= prev_obs + 120:
                        row = row[:5] + (prev[5], prev[6]) + row[7:]
                    if row[7] is None and prev[7] is not None:
                        row = row[:7] + (prev[7],) + row[8:]
                    if row[11] is None and prev[11] is not None:
                        row = row[:11] + (prev[11],) + row[12:]
                    if row[12] is None and prev[12] is not None:
                        row = row[:12] + (prev[12],)
                    price_changed = (row[3] != prev[3] or row[5] != prev[5] or row[7] != prev[7]
                                     or row[10] != prev[10] or abs(obs - prev_obs) >= 15)
                else:
                    price_changed = True
                slot[src] = row
                if price_changed:
                    self.dirty_quotes[(name, src)] = row
                    changed_names.add(name)
                    accepted.append(row)

            t0 = time.perf_counter_ns()
            if changed_names:
                for nm in changed_names:
                    self._recompute_item_locked(nm, now)
                self.dirty_arb = True
                self.total_updates += len(accepted)
                self.update_events.append((now, len(accepted)))
            elapsed_us = max(1, (time.perf_counter_ns() - t0) // 1000)
            if changed_names:
                self.last_match_us = elapsed_us
        return len(accepted), len(changed_names)

    def _recompute_item_locked(self, name: str, now: int):
        """单品增量套利重算（通常 < 50 微秒）。"""
        slot = self.quotes.get(name)
        if not slot:
            self.arb_by_name.pop(name, None)
            return
        buys = []
        sells = []
        dom_vol = 0
        dom_ask = 0
        for src, r in slot.items():
            ask_cents = r[3]
            if not ask_cents or ask_cents <= 0:
                continue
            obs = r[8]
            if src in BUY_SOURCES:
                if now - obs <= 1200:
                    buys.append(r)
            elif src in SELL_SOURCES:
                max_age = MAX_ARB_SKEW_C5 if src == "c5" else (1800 if r[10] == 1 else 7200)
                if now - obs <= max_age:
                    sells.append(r)
                    if src in ("uu", "buff"):
                        if r[7] is not None and r[7] > dom_vol:
                            dom_vol = r[7]
                        if ask_cents > dom_ask:
                            dom_ask = ask_cents
        if not buys or not sells:
            self.arb_by_name.pop(name, None)
            return

        info = self.meta.get(name) or {}
        cn = info.get("cn") or name
        cat = info.get("category") or ""
        tpl = info.get("template")
        bid_id = info.get("buff_id")

        out = []
        for s in sells:
            sell_src = s[1]
            sell_ask = s[3]
            if sell_ask < MIN_SELL_ASK_CENTS:
                continue
            sell_vol = s[7]
            if sell_src in ("uu", "buff"):
                if sell_vol is not None and sell_vol < 20:
                    continue
            elif sell_src == "c5":
                if dom_vol < 30:
                    continue
                if dom_ask > 0 and sell_ask > int(dom_ask * 1.35):
                    continue
            sell_bid = s[5]
            if sell_bid and sell_bid > sell_ask * 1.05:
                sell_bid = None

            for b in buys:
                buy_cents = b[3]
                if not buy_cents or buy_cents <= 0:
                    continue
                buy_vol = b[7]
                if buy_vol is not None and buy_vol < 2:
                    continue
                skew = abs(b[8] - s[8])
                max_skew = MAX_ARB_SKEW_C5 if sell_src == "c5" else (MAX_ARB_SKEW_REF if s[10] == 1 else 7200)
                if skew > max_skew:
                    continue
                net_ask, dep, sfee = calc_net(buy_cents, sell_ask, b[1], sell_src)
                net_ask_pct = net_ask / buy_cents
                if net_ask <= 100 or net_ask_pct <= 0.01 or net_ask_pct > 0.80:
                    continue
                net_bid = None
                net_bid_pct = None
                if sell_bid and sell_bid > 0:
                    nb, _, _ = calc_net(buy_cents, sell_bid, b[1], sell_src)
                    net_bid = nb
                    net_bid_pct = round(nb / buy_cents, 6)
                gross = sell_ask - buy_cents
                strict30 = int(
                    skew <= STRICT_SKEW_SEC
                    and 0 <= now - b[8] <= STRICT_FRESH_SEC
                    and 0 <= now - s[8] <= STRICT_FRESH_SEC
                    and b[10] == 1
                    and s[10] == 1
                    and (buy_vol is None or buy_vol >= 3)
                    and (sell_vol is None or sell_vol >= 20)
                )
                out.append((
                    f"{b[1]}->{sell_src}:{name}",
                    name, cn, cat, tpl, bid_id,
                    b[1], sell_src,
                    b[4], buy_cents, b[8], buy_vol, b[10], b[11],
                    sell_ask, sell_bid, s[8], sell_vol, s[10], s[11],
                    gross, round(gross / buy_cents, 6), dep, sfee, net_ask, round(net_ask_pct, 6),
                    net_bid, net_bid_pct, skew, strict30, now
                ))
        if out:
            self.arb_by_name[name] = out
        else:
            self.arb_by_name.pop(name, None)

    def recompute_all(self, now: int):
        with self.lock:
            t0 = time.perf_counter_ns()
            for nm in list(self.quotes.keys()):
                self._recompute_item_locked(nm, now)
            self.dirty_arb = True
            self.last_match_us = max(1, (time.perf_counter_ns() - t0) // 1000)

    def top_arbitrage(self, limit: int = 440):
        with self.lock:
            by_sell = {"uu": [], "buff": [], "c5": []}
            for pairs in self.arb_by_name.values():
                for p in pairs:
                    by_sell[p[7]].append(p)
            quotas = {"uu": 180, "buff": 180, "c5": 80}
            total_found = sum(len(v) for v in by_sell.values())
            top = []
            for src, cap in quotas.items():
                bucket = by_sell[src]
                bucket.sort(key=_pair_sort_key, reverse=True)
                top.extend(bucket[:cap])
            top.sort(key=_pair_sort_key, reverse=True)
            return top[:limit], total_found

    def pick_buff_candidate(self, now: int, inflight: set):
        """从内存直接秒挑下一个最高价值 BUFF 实时复核候选（45 秒冷却）。"""
        with self.lock:
            best = None
            best_score = -1.0
            for nm, pairs in self.arb_by_name.items():
                if nm in inflight:
                    continue
                q_buff = (self.quotes.get(nm) or {}).get("buff")
                if not q_buff:
                    continue
                if q_buff[10] == 1 and now - q_buff[9] < 45:
                    continue
                meta = self.meta.get(nm) or {}
                bid = meta.get("buff_id")
                if not bid:
                    continue
                for p in pairs:
                    if p[7] == "buff" and (p[17] or 0) >= 40 and p[25] >= 0.03:
                        score = p[25] + (0.2 if p[28] <= 60 else 0.0)
                        if score > best_score:
                            best_score = score
                            best = (nm, bid)
            return best

    def perf_stats(self, now: int):
        with self.lock:
            cutoff = now - 60
            upm = sum(c for ts, c in self.update_events if ts >= cutoff)
            bpm = sum(1 for ts in self.buff_checks if ts >= cutoff)
            return dict(
                match_us=self.last_match_us,
                updates_per_min=upm,
                buff_per_min=bpm,
                not_modified_304=self.not_modified_304,
                total_quotes=sum(len(v) for v in self.quotes.values()),
                active_items=len(self.arb_by_name),
            )

    def flush_to_db(self, db: sqlite3.Connection, now: int):
        """批量刷盘（每秒一次），保持 WAL 极低锁竞争。"""
        with self.lock:
            q_batch = list(self.dirty_quotes.values())
            self.dirty_quotes.clear()
            m_batch = [(tid, bid, icon, nm) for nm, (tid, bid, icon) in self.dirty_meta.items()]
            self.dirty_meta.clear()
            need_arb = self.dirty_arb
            self.dirty_arb = False
            rate = self.rate
            top, total_found = self.top_arbitrage() if need_arb else (None, 0)
            perf = self.perf_stats(now)

        if m_batch:
            with db:
                db.executemany("""
                    UPDATE item_meta SET
                        template=COALESCE(template, ?),
                        buff_id=COALESCE(?, buff_id),
                        icon=COALESCE(?, icon)
                    WHERE name=?
                """, m_batch)
        if q_batch:
            upsert_quotes(db, q_batch)
            record_history_and_anomalies(db, q_batch, now)
        if top is not None:
            with db:
                db.execute("DELETE FROM arbitrage")
                db.executemany("""
                    INSERT INTO arbitrage VALUES
                    (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, top)
                db.execute("INSERT OR REPLACE INTO meta VALUES('arb_at', ?)", (str(now),))
                db.execute("INSERT OR REPLACE INTO meta VALUES('arb_total', ?)", (str(total_found),))
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES('rate', ?)", (str(rate),))
            db.execute("INSERT OR REPLACE INTO meta VALUES('perf', ?)", (json.dumps(perf, ensure_ascii=False),))
        return len(q_batch)


# ─────────────────────── 持久化辅助与向后兼容接口 ───────────────────────

def load_catalog(root: Path, db: sqlite3.Connection):
    cat_path = root / "品种.json"
    if not cat_path.is_file():
        return set()
    catalog = json.loads(cat_path.read_bytes())
    tpl_map = {}
    main_path = root / "行情.sqlite"
    if main_path.is_file():
        try:
            with ro_connect(main_path) as main:
                row = main.execute("SELECT batch, rate FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
                if row:
                    if row["rate"]:
                        db.execute("INSERT OR REPLACE INTO meta VALUES('rate', ?)", (str(row["rate"]),))
                    for nm, tid in main.execute("""
                        SELECT i.name, q.template FROM quotes q JOIN items i ON i.id=q.item
                        WHERE q.batch=? AND q.template IS NOT NULL
                    """, (row["batch"],)):
                        tpl_map[nm] = str(tid)
        except sqlite3.Error:
            pass
    with db:
        db.executemany("""
            INSERT INTO item_meta(name, cn, category, template, buff_id, icon)
            VALUES(?,?,?,?,NULL,NULL)
            ON CONFLICT(name) DO UPDATE SET
                cn=excluded.cn,
                category=excluded.category,
                template=COALESCE(item_meta.template, excluded.template)
        """, ((nm, vals[1], vals[0], tpl_map.get(nm)) for nm, vals in catalog.items()))
    return set(catalog.keys())


def get_rate(db: sqlite3.Connection, root: Path = None):
    if root and (root / "行情.sqlite").is_file():
        try:
            with ro_connect(root / "行情.sqlite") as main:
                r = main.execute("SELECT rate FROM batches ORDER BY batch DESC LIMIT 1").fetchone()
                if r and r["rate"] and r["rate"] > 0:
                    with db:
                        db.execute("INSERT OR REPLACE INTO meta VALUES('rate', ?)", (str(r["rate"]),))
                    return float(r["rate"])
        except sqlite3.Error:
            pass
    row = db.execute("SELECT v FROM meta WHERE k='rate'").fetchone()
    return float(row["v"]) if row and row["v"] else 7.2


def update_source_status(db: sqlite3.Connection, source: str, now: int, status: str,
                         item_count=None, latency_ms=None, ok_at=None, note=None):
    with db:
        db.execute("""
            UPDATE sources SET
                updated_at=?,
                ok_at=COALESCE(?, ok_at),
                item_count=COALESCE(?, item_count),
                latency_ms=COALESCE(?, latency_ms),
                status=?,
                note=COALESCE(?, note)
            WHERE source=?
        """, (now, ok_at, item_count, latency_ms, status, note, source))


def upsert_quotes(db: sqlite3.Connection, rows):
    if not rows:
        return 0
    with db:
        db.executemany("""
            INSERT INTO quotes
            (name, source, currency, ask_cents, ask_native, bid_cents, bid_native,
             volume, observed, fetched, direct, url, extra)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(name, source) DO UPDATE SET
                currency=excluded.currency,
                ask_cents=excluded.ask_cents,
                ask_native=excluded.ask_native,
                bid_cents=COALESCE(excluded.bid_cents, CASE WHEN excluded.observed > quotes.observed + 120 THEN NULL ELSE quotes.bid_cents END),
                bid_native=COALESCE(excluded.bid_native, CASE WHEN excluded.observed > quotes.observed + 120 THEN NULL ELSE quotes.bid_native END),
                volume=COALESCE(excluded.volume, quotes.volume),
                observed=excluded.observed,
                fetched=excluded.fetched,
                direct=excluded.direct,
                url=COALESCE(excluded.url, quotes.url),
                extra=COALESCE(excluded.extra, quotes.extra)
            WHERE excluded.observed >= quotes.observed
               OR (excluded.direct > quotes.direct AND excluded.observed >= quotes.observed - 30)
        """, rows)
    return len(rows)


def record_history_and_anomalies(db: sqlite3.Connection, rows, now: int):
    if not rows:
        return
    meta_cn = {r["name"]: r["cn"] for r in db.execute("SELECT name, cn FROM item_meta")}
    sources_in_batch = sorted({r[1] for r in rows})
    last_pts = {}
    for src in sources_in_batch:
        for r in db.execute("""
            SELECT h.name, h.ts, h.ask_cents, h.volume
            FROM history h
            JOIN (SELECT name, max(ts) AS mts FROM history WHERE source=? AND ts>=? GROUP BY name) m
              ON h.name=m.name AND h.ts=m.mts
            WHERE h.source=?
        """, (src, now - 2700, src)):
            last_pts[(r["name"], src)] = (r["ts"], r["ask_cents"], r["volume"])

    hist_insert = []
    anom_insert = []
    for name, source, _, ask_cents, _, bid_cents, _, vol, observed, _, direct, url, _ in rows:
        if not ask_cents or ask_cents < 2500:
            continue
        if vol is not None and vol < 15:
            continue
        prev = last_pts.get((name, source))
        pct_diff = abs(ask_cents / prev[1] - 1.0) if (prev and prev[1]) else 1.0
        # 价格变动 >= 1% 立即记录，平稳期每 15 分钟记录一点，避免 history 表膨胀
        should_save = prev is None or pct_diff >= 0.01 or (observed - prev[0]) >= 900
        if should_save and (prev is None or observed > prev[0]):
            hist_insert.append((name, source, observed, ask_cents, bid_cents, vol))
        if prev and prev[1] and prev[1] >= 3000 and 120 <= observed - prev[0] <= 2700:
            pct = (ask_cents / prev[1]) - 1.0
            side = (SOURCE_META.get(source) or {}).get("side")
            if side == "buy" and pct <= -0.03 and (vol or 0) >= 10:
                aid = f"{source}:{name}:{observed // 600}"
                anom_insert.append((aid, name, meta_cn.get(name, name), source, side,
                                    prev[1], ask_cents, round(pct, 6), prev[2], vol, observed, url))
            elif side == "sell" and pct >= 0.025 and (vol or 0) >= 50:
                aid = f"{source}:{name}:{observed // 600}"
                anom_insert.append((aid, name, meta_cn.get(name, name), source, side,
                                    prev[1], ask_cents, round(pct, 6), prev[2], vol, observed, url))

    with db:
        if hist_insert:
            db.executemany(
                "INSERT OR IGNORE INTO history(name, source, ts, ask_cents, bid_cents, volume) VALUES(?,?,?,?,?,?)",
                hist_insert,
            )
        if anom_insert:
            db.executemany("""
                INSERT OR REPLACE INTO anomalies
                (id, name, cn, source, side, prev_cents, curr_cents, pct, prev_vol, curr_vol, detected_at, url)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """, anom_insert)
        db.execute("DELETE FROM history WHERE ts < ?", (now - HISTORY_KEEP_SEC,))
        db.execute("DELETE FROM anomalies WHERE detected_at < ?", (now - ANOMALY_KEEP_SEC,))


# ─────────────────────── 各数据源解析器（纯函数，无 DB 锁阻塞） ───────────────────────

def read_local_uu_rows(root: Path, catalog: set, meta_tpl: dict, now: int):
    uu_path = root / "悠悠列表.sqlite"
    if not uu_path.is_file():
        return [], [], 0
    t0 = time.monotonic()
    latest = {}
    tpl_updates = []
    with ro_connect(uu_path) as uu:
        max_rid_row = uu.execute("SELECT max(rid) FROM rounds").fetchone()
        max_rid = max_rid_row[0] if max_rid_row and max_rid_row[0] else 0
        for tid, name, obs, price, stock in uu.execute("""
            SELECT i.template, i.name, q.observed, q.price, q.stock
            FROM quotes q JOIN items i USING(k)
            WHERE q.rid >= ? AND q.observed BETWEEN ? AND ?
            ORDER BY q.observed ASC
        """, (max(1, max_rid - 20), now - 1800, now + 30)):
            if name not in catalog or not price or price <= 0:
                continue
            tid_str = str(tid)
            known = meta_tpl.get(name)
            if known and known != tid_str:
                continue
            if not known:
                tpl_updates.append((tid_str, None, None, name))
            latest[name] = (tid_str, int(obs), int(price), int(stock) if stock is not None else None)

    rows = [
        (name, "uu", "CNY", price_fen, price_fen, None, None, stock,
         obs, now, 1, platform_url("uu", name, template=tid_str), None)
        for name, (tid_str, obs, price_fen, stock) in latest.items()
    ]
    live_path = root / "live.sqlite"
    if live_path.is_file() and rows:
        try:
            with ro_connect(live_path) as live:
                bids = {}
                for raw, checked in live.execute(
                    "SELECT data, checked FROM reviews WHERE checked >= ? ORDER BY checked ASC", (now - 1800,)
                ):
                    d = json.loads(raw)
                    nm = d.get("name")
                    if nm and d.get("bid") and d.get("bt"):
                        bids[nm] = (int(d["bid"]), int(d["bt"]), d.get("qty"))
                if bids:
                    merged = []
                    for r in rows:
                        b = bids.get(r[0])
                        if b and abs(b[1] - r[8]) <= 120:
                            r = r[:5] + (b[0], b[0]) + r[7:12] + (json.dumps({"bid_at": b[1], "bid_qty": b[2]}, ensure_ascii=False),)
                        merged.append(r)
                    rows = merged
        except (sqlite3.Error, ValueError):
            pass
    return rows, tpl_updates, int((time.monotonic() - t0) * 1000)


def read_local_csfloat_rows(root: Path, catalog: set, rate: float, now: int):
    live_path = root / "live.sqlite"
    if not live_path.is_file():
        return [], 0
    t0 = time.monotonic()
    latest = {}
    with ro_connect(live_path) as live:
        for tid, at, raw in live.execute("""
            SELECT item, at, data FROM samples
            WHERE source IN ('cf', 'focus') AND status='ok' AND at BETWEEN ? AND ?
            ORDER BY at ASC
        """, (now - 1800, now + 30)):
            payload = json.loads(raw)
            items = payload.get("rows") or []
            if not items:
                continue
            lid, name, usd = items[0][0], items[0][1], items[0][2]
            if name in catalog and usd and usd > 0:
                latest[name] = (int(at), float(usd), str(lid), len(items))
    rows = []
    for name, (at, usd, lid, near_cnt) in latest.items():
        url = f"https://csfloat.com/item/{lid}" if lid.isdecimal() else platform_url("csfloat", name)
        rows.append((
            name, "csfloat", "USD", usd_to_buy_cents(usd, rate), int(round(usd * 100)), None, None, None,
            at, now, 1, url, json.dumps({"page_count": near_cnt}, ensure_ascii=False)
        ))
    return rows, int((time.monotonic() - t0) * 1000)


def sync_local_uu(db: sqlite3.Connection, root: Path, catalog: set, now: int) -> int:
    meta_tpl = {r["name"]: r["template"] for r in db.execute("SELECT name, template FROM item_meta WHERE template IS NOT NULL")}
    try:
        rows, tpl_updates, lat = read_local_uu_rows(root, catalog, meta_tpl, now)
    except sqlite3.Error as exc:
        update_source_status(db, "uu", now, f"err:{type(exc).__name__}")
        return 0
    if tpl_updates:
        with db:
            db.executemany("UPDATE item_meta SET template=COALESCE(template, ?) WHERE name=?",
                           [(t, nm) for t, _, _, nm in tpl_updates])
    count = upsert_quotes(db, rows)
    record_history_and_anomalies(db, rows, now)
    if count:
        update_source_status(db, "uu", now, "ok", item_count=count, latency_ms=lat, ok_at=now)
    return count


def sync_local_csfloat(db: sqlite3.Connection, root: Path, catalog: set, rate: float, now: int) -> int:
    try:
        rows, lat = read_local_csfloat_rows(root, catalog, rate, now)
    except (sqlite3.Error, ValueError):
        return 0
    count = upsert_quotes(db, rows)
    record_history_and_anomalies(db, rows, now)
    if count:
        update_source_status(db, "csfloat", now, "ok", latency_ms=lat, ok_at=now)
    return count


def parse_openskin(payload: dict, catalog: set, now: int):
    data = payload.get("data") or {}
    ratios = []
    for name in catalog:
        raw = data.get(name) or {}
        u = raw.get("youpin") or {}
        nat = u.get("native_currency") or {}
        if u.get("currency") == "USD" and nat.get("code") == "CNY" and (u.get("ask") or 0) >= 50 and (nat.get("ask") or 0) > 0:
            ts = parse_iso_ts(u.get("updated_at"))
            if ts and 0 <= now - ts <= 3600:
                ratios.append(nat["ask"] / u["ask"])
    rate = sorted(ratios)[len(ratios) // 2] if len(ratios) >= 50 else None

    rows = []
    meta_updates = []
    counts = {"buff": 0, "uu": 0, "skinport": 0, "csfloat": 0, "steam": 0}
    for name in catalog:
        raw = data.get(name)
        if not raw:
            continue
        links = raw.get("links") or {}
        icon = raw.get("icon_url")
        uu_link = links.get("youpin") or ""
        tid = parse_qs(urlsplit(uu_link).query).get("templateId", [""])[0]
        tid = tid if tid.isdecimal() and len(tid) <= 12 else None
        buff_link = links.get("buff") or ""
        m_buff = re.search(r"/goods/(\d+)", buff_link)
        buff_id = m_buff.group(1) if m_buff else None
        if tid or buff_id or icon:
            meta_updates.append((tid, buff_id, icon, name))

        b = raw.get("buff") or {}
        bnat = b.get("native_currency") or {}
        bts = parse_iso_ts(b.get("updated_at"))
        if bnat.get("code") == "CNY" and (bnat.get("ask") or 0) > 0 and bts:
            ask_fen = cny_to_cents(bnat["ask"], ROUND_FLOOR)
            bid_fen = cny_to_cents(bnat.get("bid"), ROUND_FLOOR) if (bnat.get("bid") or 0) > 0 else None
            vol = b.get("ask_volume") if isinstance(b.get("ask_volume"), int) else None
            rows.append((name, "buff", "CNY", ask_fen, ask_fen, bid_fen, bid_fen, vol,
                         bts, now, 0, platform_url("buff", name, buff_id=buff_id), None))
            counts["buff"] += 1

        u = raw.get("youpin") or {}
        unat = u.get("native_currency") or {}
        uts = parse_iso_ts(u.get("updated_at"))
        if unat.get("code") == "CNY" and (unat.get("ask") or 0) > 0 and uts:
            ask_fen = cny_to_cents(unat["ask"], ROUND_FLOOR)
            bid_fen = cny_to_cents(unat.get("bid"), ROUND_FLOOR) if (unat.get("bid") or 0) > 0 else None
            vol = u.get("ask_volume") if isinstance(u.get("ask_volume"), int) else None
            rows.append((name, "uu", "CNY", ask_fen, ask_fen, bid_fen, bid_fen, vol,
                         uts, now, 0, platform_url("uu", name, template=tid), None))
            counts["uu"] += 1

        if rate:
            for os_key, src in (("skinport", "skinport"), ("csfloat", "csfloat"), ("steam", "steam")):
                entry = raw.get(os_key) or {}
                ask = entry.get("ask")
                ts = parse_iso_ts(entry.get("updated_at"))
                if entry.get("currency") == "USD" and isinstance(ask, (int, float)) and ask > 0 and ts:
                    ask_fen = usd_to_buy_cents(ask, rate)
                    ask_usd_c = int(round(ask * 100))
                    bid = entry.get("bid")
                    bid_fen = usd_to_sell_cents(bid, rate) if isinstance(bid, (int, float)) and bid > 0 else None
                    bid_usd_c = int(round(bid * 100)) if bid_fen else None
                    vol = entry.get("ask_volume")
                    if vol is None:
                        vol = entry.get("sell_order_count")
                    rows.append((name, src, "USD", ask_fen, ask_usd_c, bid_fen, bid_usd_c,
                                 vol if isinstance(vol, int) else None, ts, now, 0,
                                 platform_url(src, name), None))
                    counts[src] += 1

    return rate, rows, meta_updates, counts


def parse_marketcsgo(data: dict, catalog: set, rate: float, now: int):
    src_ts = int(data.get("time") or now)
    rows = []
    for it in data.get("items") or []:
        name = it.get("market_hash_name")
        if name not in catalog:
            continue
        try:
            usd = float(it.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if usd <= 0:
            continue
        vol = it.get("volume")
        try:
            vol = int(vol) if vol is not None else None
        except (TypeError, ValueError):
            vol = None
        rows.append((name, "marketcsgo", "USD", usd_to_buy_cents(usd, rate), int(round(usd * 100)),
                     None, None, vol, src_ts, now, 1, platform_url("marketcsgo", name), None))
    return rows


def parse_waxpeer(data: dict, hdr: dict, catalog: set, rate: float, now: int):
    src_ts = parse_http_date(hdr.get("date")) or now
    rows = []
    for it in data.get("items") or []:
        name = it.get("name")
        if name not in catalog:
            continue
        raw_min = it.get("min")
        if not isinstance(raw_min, (int, float)) or raw_min <= 0:
            continue
        usd = raw_min / 1000.0
        vol = it.get("count") if isinstance(it.get("count"), int) else None
        rows.append((name, "waxpeer", "USD", usd_to_buy_cents(usd, rate), int(round(usd * 100)),
                     None, None, vol, src_ts, now, 1, platform_url("waxpeer", name), None))
    return rows


def parse_lisskins(data: list, hdr: dict, catalog: set, rate: float, now: int):
    src_ts = parse_http_date(hdr.get("last-modified")) or parse_http_date(hdr.get("date")) or now
    rows = []
    for it in data:
        name = it.get("name")
        if name not in catalog:
            continue
        unlocked = it.get("unlocked_price")
        raw_p = it.get("price")
        usd = unlocked if isinstance(unlocked, (int, float)) and unlocked > 0 else raw_p
        if not isinstance(usd, (int, float)) or usd <= 0:
            continue
        vol = it.get("count") if isinstance(it.get("count"), int) else None
        extra = json.dumps({"unlocked": bool(unlocked and unlocked > 0), "min_locked": raw_p}, ensure_ascii=False)
        rows.append((name, "lisskins", "USD", usd_to_buy_cents(usd, rate), int(round(usd * 100)),
                     None, None, vol, src_ts, now, 1, it.get("url") or platform_url("lisskins", name), extra))
    return rows


def parse_skinport(data: list, catalog: set, rate: float, now: int):
    rows = []
    for it in data:
        name = it.get("market_hash_name")
        if name not in catalog:
            continue
        usd = it.get("min_price")
        if not isinstance(usd, (int, float)) or usd <= 0:
            continue
        vol = it.get("quantity") if isinstance(it.get("quantity"), int) else None
        obs = parse_iso_ts(it.get("updated_at")) or now
        rows.append((name, "skinport", "USD", usd_to_buy_cents(usd, rate), int(round(usd * 100)),
                     None, None, vol, obs, now, 1, it.get("item_page") or platform_url("skinport", name), None))
    return rows


def parse_csfloat_pl(data: list, hdr: dict, catalog: set, rate: float, now: int):
    src_ts = parse_http_date(hdr.get("date")) or now
    rows = []
    for it in data:
        name = it.get("market_hash_name")
        if name not in catalog:
            continue
        min_cents = it.get("min_price")
        if not isinstance(min_cents, int) or min_cents <= 0:
            continue
        usd = min_cents / 100.0
        vol = it.get("quantity") if isinstance(it.get("quantity"), int) else None
        rows.append((name, "csfloat", "USD", usd_to_buy_cents(usd, rate), min_cents,
                     None, None, vol, src_ts - 60, now, 0, platform_url("csfloat", name), None))
    return rows


def parse_c5(data: dict, hdr: dict, catalog: set, rate: float, now: int):
    src_ts = parse_http_date(hdr.get("last-modified")) or (now - 3600)
    rows = []
    for name, entry in data.items():
        if name not in catalog or not isinstance(entry, dict):
            continue
        ask = (entry.get("starting_at") or {}).get("price")
        bid = (entry.get("highest_order") or {}).get("price")
        if not isinstance(ask, (int, float)) or ask <= 0:
            continue
        ask_fen = usd_to_sell_cents(ask, rate)
        bid_fen = usd_to_sell_cents(bid, rate) if isinstance(bid, (int, float)) and bid > 0 else None
        rows.append((name, "c5", "USD", ask_fen, int(round(ask * 100)),
                     bid_fen, int(round(bid * 100)) if bid_fen else None,
                     None, src_ts, now, 0, platform_url("c5", name), None))
    return rows


def parse_buff_orders(sell_payload: dict, buy_payload: dict, now: int):
    if not isinstance(sell_payload, dict) or sell_payload.get("code") != "OK":
        return None
    sdata = sell_payload.get("data") or {}
    sitems = sdata.get("items") or []
    if not sitems:
        return None
    prices = [p for it in sitems if (p := cny_to_cents(it.get("price"), ROUND_FLOOR)) and p > 0]
    if not prices:
        return None
    ask_fen = min(prices)
    vol = sdata.get("total_count") if isinstance(sdata.get("total_count"), int) else len(sitems)

    bid_fen = None
    bid_qty = 0
    top_cond_bid = None
    if isinstance(buy_payload, dict) and buy_payload.get("code") == "OK":
        bitems = (buy_payload.get("data") or {}).get("items") or []
        uncond = []
        for it in bitems:
            p = cny_to_cents(it.get("price"), ROUND_FLOOR)
            if not p or p <= 0:
                continue
            rem = max(0, int(it.get("num") or 0) - int(it.get("real_num") or 0))
            if rem <= 0:
                continue
            if top_cond_bid is None or p > top_cond_bid:
                top_cond_bid = p
            if it.get("specific"):
                continue
            uncond.append((p, rem))
        if uncond:
            bid_fen = max(p for p, _ in uncond)
            bid_qty = sum(q for p, q in uncond if p * 100 >= bid_fen * 95)

    return dict(ask_fen=ask_fen, bid_fen=bid_fen, bid_qty=bid_qty,
                top_cond_bid=top_cond_bid, volume=vol, observed=now)


def fetch_buff_live_row(name: str, buff_id: str, now: int, cookie: str = None):
    hdrs = {"Referer": f"https://buff.163.com/goods/{buff_id}", "Accept": "application/json"}
    if cookie:
        hdrs["Cookie"] = cookie
    s_url = f"https://buff.163.com/api/market/goods/sell_order?game=csgo&goods_id={buff_id}&page_num=1"
    b_url = f"https://buff.163.com/api/market/goods/buy_order?game=csgo&goods_id={buff_id}&page_num=1"
    c1, _, sell_j, lat1 = http_get_json(s_url, proxy=None, headers=hdrs, timeout=10, retries=0)
    if c1 != 200 or not sell_j or sell_j.get("code") != "OK":
        return None, c1, lat1
    c2, _, buy_j, _ = http_get_json(b_url, proxy=None, headers=hdrs, timeout=10, retries=0)
    parsed = parse_buff_orders(sell_j, buy_j if c2 == 200 else None, now)
    if not parsed:
        return None, c1, lat1
    extra = json.dumps({"bid_qty": parsed["bid_qty"], "top_cond_bid": parsed["top_cond_bid"], "live_verified": True},
                       ensure_ascii=False)
    row = (name, "buff", "CNY", parsed["ask_fen"], parsed["ask_fen"],
           parsed["bid_fen"], parsed["bid_fen"], parsed["volume"],
           parsed["observed"], now, 1, platform_url("buff", name, buff_id=buff_id), extra)
    return row, 200, lat1


def compute_arbitrage(db: sqlite3.Connection, now: int, limit: int = 440) -> int:
    """兼容单测/离线重算入口：复用 MarketBook 内存引擎一次性全算并写回 SQLite。"""
    book = MarketBook()
    book.load_from_db(db)
    book.recompute_all(now)
    top, total_found = book.top_arbitrage(limit)
    with db:
        db.execute("DELETE FROM arbitrage")
        db.executemany("""
            INSERT INTO arbitrage VALUES
            (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, top)
        db.execute("INSERT OR REPLACE INTO meta VALUES('arb_at', ?)", (str(now),))
        db.execute("INSERT OR REPLACE INTO meta VALUES('arb_total', ?)", (str(total_found),))
    return len(top)


def load_optional_cookie(filename: str):
    p = Path.home() / ".config/cs2-market" / filename
    if p.is_file():
        try:
            v = p.read_text(encoding="utf-8").strip()
            if v:
                return v
        except OSError:
            pass
    if filename == "buff.cookie":
        # 复用统一 600 权限凭据文件 domestic_creds.env 中的 BUFF_COOKIE
        for env_name in ("domestic_creds.env", "buff_cookie.env"):
            ep = ROOT / env_name
            if not ep.is_file():
                continue
            try:
                for line in ep.read_text(encoding="utf-8", errors="ignore").splitlines():
                    s = line.strip()
                    if s.startswith("BUFF_COOKIE="):
                        val = s.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
            except OSError:
                pass
    return None


# ─────────────────────── 并发常驻守护循环（8 路线程 + 1s 批量刷盘） ───────────────────────

def serve(root: Path = ROOT):
    os.umask(0o077)
    proxy = DEFAULT_PROXY
    db = sqlite3.connect(root / DB_NAME, timeout=20, check_same_thread=False)
    db_lock = threading.Lock()
    init_db(db)
    catalog = load_catalog(root, db)
    book = MarketBook()
    book.load_from_db(db)
    book.rate = get_rate(db, root)
    book.recompute_all(int(time.time()))
    print(f"[multi-v2] 启动并发内存增量引擎，目录 {len(catalog)} 款，8 路采集并发，代理={proxy}", flush=True)

    status_queue = []
    status_lock = threading.Lock()
    inflight_buff = set()
    inflight_lock = threading.Lock()
    stop_event = threading.Event()

    def push_status(source, now, status, item_count=None, latency_ms=None, ok_at=None):
        with status_lock:
            status_queue.append((source, now, status, item_count, latency_ms, ok_at))

    def worker_loop(name, interval, fn):
        backoff = 0
        while not stop_event.is_set():
            t = int(time.time())
            try:
                ok = fn(t)
                if ok is False:
                    backoff = min(600, max(15, backoff * 2))
                    stop_event.wait(backoff)
                else:
                    backoff = 0
                    stop_event.wait(interval)
            except Exception as exc:
                print(f"[multi-v2] {name} 异常: {type(exc).__name__}: {exc}", flush=True)
                backoff = min(600, max(15, backoff * 2))
                stop_event.wait(backoff)

    def make_http_worker(src, url, interval, parser, use_proxy=True, extra_headers=None, timeout=22, is_openskin=False):
        cond = {"etag": None, "ims": None, "last_200": 0}

        def run(now):
            # 超过 180 秒仅靠 304 跳过时主动清条件头拉一次全量 200，防止源报价 observed 老化被误判过期
            use_etag = cond["etag"] if (now - cond["last_200"] < 180) else None
            use_ims = cond["ims"] if (now - cond["last_200"] < 180) else None
            code, hdr, data, lat = http_get_json(
                url,
                proxy=proxy if use_proxy else None,
                headers=extra_headers,
                timeout=timeout,
                etag=use_etag,
                if_modified_since=use_ims,
                retries=1,
            )
            if code == 304:
                with book.lock:
                    book.not_modified_304 += 1
                push_status(src, now, "ok", latency_ms=lat, ok_at=now)
                return True
            if code != 200 or data is None:
                push_status(src, now, f"http_{code}", latency_ms=lat)
                return False
            cond["last_200"] = now
            if hdr.get("etag"):
                cond["etag"] = hdr["etag"]
            if hdr.get("last-modified"):
                cond["ims"] = hdr["last-modified"]
            if is_openskin:
                rate, rows, meta_upd, counts = parse_openskin(data, catalog, now)
                if rate:
                    with book.lock:
                        book.rate = rate
                book.update_meta_batch(meta_upd)
                book.ingest_rows(rows, now)
                for s in ("buff", "steam"):
                    push_status(s, now, "ok", item_count=counts[s], latency_ms=lat, ok_at=now)
                return True
            rows = parser(data, hdr, catalog, book.rate, now)
            book.ingest_rows(rows, now)
            push_status(src, now, "ok", item_count=len(rows), latency_ms=lat, ok_at=now)
            return True

        return threading.Thread(target=worker_loop, args=(src, interval, run), daemon=True, name=f"w-{src}")

    def local_sync_run(now):
        with book.lock:
            meta_tpl = {nm: m["template"] for nm, m in book.meta.items() if m.get("template")}
            rate = book.rate
        u_rows, tpl_upd, u_lat = read_local_uu_rows(root, catalog, meta_tpl, now)
        if tpl_upd:
            book.update_meta_batch(tpl_upd)
        if u_rows:
            book.ingest_rows(u_rows, now)
            push_status("uu", now, "ok", item_count=len(u_rows), latency_ms=u_lat, ok_at=now)
        c_rows, c_lat = read_local_csfloat_rows(root, catalog, rate, now)
        if c_rows:
            book.ingest_rows(c_rows, now)
            push_status("csfloat", now, "ok", latency_ms=c_lat, ok_at=now)
        return True

    def buff_worker(slot_id):
        backoff = 0
        while not stop_event.is_set():
            now = int(time.time())
            pick = None
            with inflight_lock:
                pick = book.pick_buff_candidate(now, inflight_buff)
                if pick:
                    inflight_buff.add(pick[0])
            if not pick:
                stop_event.wait(2.0)
                continue
            nm, bid = pick
            try:
                row, code, lat = fetch_buff_live_row(nm, bid, now, cookie=load_optional_cookie("buff.cookie"))
                if row:
                    book.ingest_rows([row], now)
                    with book.lock:
                        book.buff_checks.append(now)
                    push_status("buff", now, "ok", latency_ms=lat, ok_at=now)
                    backoff = 0
                    stop_event.wait(6.5)
                elif code in (429, 403):
                    backoff = min(300, max(30, backoff * 2))
                    stop_event.wait(backoff)
                else:
                    stop_event.wait(3.0)
            except Exception:
                stop_event.wait(4.0)
            finally:
                with inflight_lock:
                    inflight_buff.discard(nm)

    threads = [
        threading.Thread(target=worker_loop, args=("local_sync", 2, local_sync_run), daemon=True, name="w-local"),
        make_http_worker("openskin", "https://api.openskin.dev/v1/prices/all", 180, None, True, timeout=30, is_openskin=True),
        make_http_worker("marketcsgo", "https://market.csgo.com/api/v2/prices/USD.json", 15,
                         lambda d, h, c, r, n: parse_marketcsgo(d, c, r, n), True, timeout=20),
        make_http_worker("lisskins", "https://lis-skins.com/market_export_json/csgo.json", 15,
                         parse_lisskins, True, timeout=20),
        make_http_worker("waxpeer", "https://api.waxpeer.com/v1/prices?game=csgo&minified=1", 20,
                         parse_waxpeer, True, timeout=20),
        make_http_worker("skinport", "https://api.skinport.com/v1/items?app_id=730&currency=USD&tradable=1", 300,
                         lambda d, h, c, r, n: parse_skinport(d, c, r, n), True, {"Accept-Encoding": "br, gzip"}, timeout=25),
        make_http_worker("csfloat", "https://csfloat.com/api/v1/listings/price-list", 120,
                         parse_csfloat_pl, True, timeout=20),
        make_http_worker("c5", "https://prices.csgotrader.app/latest/c5game.json", 900,
                         parse_c5, True, timeout=20),
        threading.Thread(target=buff_worker, args=(1,), daemon=True, name="w-buff-1"),
    ]
    for th in threads:
        th.start()

    # 主线程负责每秒将内存增量批量落盘到 SQLite（零阻塞任何采集线程）
    last_full_refresh = int(time.time())
    try:
        while True:
            time.sleep(1.0)
            now = int(time.time())
            # 每 30 秒顺带重刷过期 strict30 标记（即使无新报价也要让超时 300s 的旧 strict30 自动退标）
            if now - last_full_refresh >= 30:
                book.recompute_all(now)
                last_full_refresh = now
            with status_lock:
                st_batch = list(status_queue)
                status_queue.clear()
            with db_lock:
                for src, ts, st, cnt, lat, ok_at in st_batch:
                    update_source_status(db, src, ts, st, item_count=cnt, latency_ms=lat, ok_at=ok_at)
                book.flush_to_db(db, now)
    finally:
        stop_event.set()


if __name__ == "__main__":
    if os.name == "posix":
        import fcntl
        lock = (ROOT / "multi.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if sys.argv[1:] == ["--once"]:
        db = sqlite3.connect(ROOT / DB_NAME, timeout=20)
        init_db(db)
        cat = load_catalog(ROOT, db)
        now = int(time.time())
        book = MarketBook()
        book.load_from_db(db)
        code, _, data, _ = http_get_json("https://api.openskin.dev/v1/prices/all", proxy=DEFAULT_PROXY, timeout=30)
        if code == 200 and data:
            rate, rows, mupd, _ = parse_openskin(data, cat, now)
            if rate:
                book.rate = rate
            book.update_meta_batch(mupd)
            book.ingest_rows(rows, now)
        book.flush_to_db(db, now)
        print(f"[multi-v2] 单次初始化完成，套利池 {len(book.arb_by_name)} 款", flush=True)
    else:
        serve(ROOT)
