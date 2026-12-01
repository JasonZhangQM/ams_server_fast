# -*- coding: utf-8 -*-
"""标的监测抽屉「估值与走势」Tab 的聚合数据（2026-11-08；2026-11-30 增 K 线块）。

纯读、无落库、无写按钮。五块数据一次返回，口径全在后端算，前端零计算：

1. 估值分位：`irs_um_percentile`（🔒 分位读取唯一入口，`um_percentile.read_row`）——
   不另写公式、不回落实时计算、不从 `bds_valuation_percentile` 历史表派生。
2. 估值数据：按 `subject_type` 分别读 `bds_index_valuation` / `bds_daily_valuation`。
3. 累计收益率：`bds_history_market.close`（个股后复权 / 指数不复权）。
4. 回撤：与首页共用 `bds/services/market_data/cum_return.py`，不补实时价。
5. K 线：同一条 OHLCV 序列（`bds_history_market`）+ 均线 MA5/10/20/60 +
   MACD(12,26,9)，指标在含预热段的完整序列上算好再按区间切片——
   均线/MACD 同样是后端口径，前端不自算（与累计收益率同一条收盘价）。

数据缺失（实测 GC00Y / SPX 无估值与日频行情）⇒ `coverage=false` +
主表行情字段降级展示。绝不猜价、不拿实时价凑数。

依赖方向（🔒4.12）：irs → bds 允许；本模块只读 bds 的表名字符串与公共函数，
不 import irs 之外的业务模块，也不让 bds 反向依赖 irs。
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from server_fast.app.bds.services.market_data.cum_return import (
    cum_return_drawdown,
    drawdown_summary,
    iso_date,
)
from server_fast.app.bds.services.valuation.percentile_stat import shift_years
from server_fast.common.db import SessionLocal

# 区间：数字走「日历对日」（与分位窗口同口径，2/29 落平年 clamp 到 2/28）
RANGE_YEARS = {"1y": 1, "3y": 3, "5y": 5, "10y": 10}
# 指标白名单：两张估值源表共有的 4 列，拼 SQL 前必须命中，防注入
METRIC_LABELS = {
    "pe_ttm": "PE(TTM)",
    "pb_mrq": "PB(MRQ)",
    "ps_ttm": "PS(TTM)",
    "dy_ttm": "股息率(%)",
}
SOURCE_TABLES = {
    "index": ("bds_index_valuation", "index_code"),
    "stock": ("bds_daily_valuation", "symbol"),
}
# K 线指标预热窗：MA250（最长窗，2026-11-30 均线调参后）+ MACD(12,26,9) 需要历史数据，
# 区间起点前再多取 400 个自然日（约 270 个交易日 > 250 交易日窗口），保证区间首日就有
# 全部均线值。输出仍按请求区间切片，累计收益率/回撤不吃预热段（区间首日归一口径不变）。
KLINE_WARMUP_DAYS = 400
# K 线周期重采样规则（2026-11-30 增周期切换）：day 不重采样，其余按 to_period 分组。
# 周锚定周五（A 股周一~周五交易，周末无数据，分组结果与任意周末锚等价）；
# 月/年用自然月/自然年（to_period('M')/'Y' 默认即自然边界）。
KLINE_PERIOD_RULES = {"week": "W-FRI", "month": "M", "year": "Y"}


def _start_date(range_key: str, today: date) -> Optional[date]:
    """`all` 返回 None（不加下界），其余返回具体起点。"""
    if range_key == "all":
        return None
    if range_key == "ytd":
        return date(today.year, 1, 1)
    return shift_years(today, RANGE_YEARS.get(range_key, 10))


def _latest_trade_date(db: Session) -> Optional[date]:
    """交易日历含未来交易日 ⇒ 必须 `<= CURDATE()`；大表取最新日禁 MAX()。"""
    return db.execute(text(
        "SELECT trade_date FROM bds_trade_date WHERE trade_date <= CURDATE() "
        "ORDER BY trade_date DESC LIMIT 1")).scalar()


def _subject_type(db: Session, symbol: str) -> Optional[str]:
    """优先取分位表的判定；无分位行时按两张估值源表实有数据判定。

    `GC00Y` / `SPX` 两处都查不到 ⇒ None ⇒ 估值块留空走降级。
    """
    row = db.execute(text(
        "SELECT subject_type FROM irs_um_percentile WHERE symbol = :s LIMIT 1"),
        {"s": symbol}).first()
    if row and row[0] in SOURCE_TABLES:
        return row[0]
    for st, (table, key) in SOURCE_TABLES.items():
        hit = db.execute(text(
            f"SELECT 1 FROM {table} WHERE {key} = :s LIMIT 1"), {"s": symbol}).first()
        if hit:
            return st
    return None


def _load_valuation(db: Session, symbol: str, subject_type: str,
                    metric: str, start: Optional[date]) -> Optional[dict]:
    """估值原始值序列（不是分位序列）——分位只从 `irs_um_percentile` 读。"""
    if metric not in METRIC_LABELS or subject_type not in SOURCE_TABLES:
        return None
    table, key = SOURCE_TABLES[subject_type]
    sql = (f"SELECT trade_date, {metric} FROM {table} "
           f"WHERE {key} = :s AND trade_date <= CURDATE() ")
    params: dict = {"s": symbol}
    if start:
        sql += "AND trade_date >= :d0 "
        params["d0"] = start
    sql += "ORDER BY trade_date ASC"
    rows = db.execute(text(sql), params).all()
    if not rows:
        return None
    dates = [iso_date(r[0]) for r in rows]
    values = [None if r[1] is None else round(float(r[1]), 4) for r in rows]
    # 末日 = 最后一个**有值**的日期（源表可能有 NULL 行）
    idx = next((i for i in range(len(values) - 1, -1, -1) if values[i] is not None), None)
    return {
        "dates": dates,
        "values": values,
        "as_of": dates[idx] if idx is not None else None,
        "current": values[idx] if idx is not None else None,
    }


def _load_pct_hist(db: Session, symbol: str, subject_type: Optional[str],
                   metric: str, start: Optional[date]) -> Optional[dict]:
    """估值分位**历史**序列（2026-12-01 增，对照图叠加线）。

    读按日落盘表 `bds_valuation_percentile`（一标的一观察日），取 **10 年窗口**列——
    与分位卡片的主读数（`{pre}_pct_10y`）同口径同源：日历对日窗口 +
    「窗口样本 n<250 / 窗口日历覆盖不足」双闸落 NULL。表只覆盖监测标的且由
    分位同步任务驱动刷新，可能滞后上游：缺行 / NULL 前端断线显示，
    这里不补算、不回落实时公式（🔒 分位口径零漂移，读取不另写公式）。
    """
    if metric not in METRIC_LABELS or subject_type not in ("index", "stock"):
        return None
    # 函数内导入：避开 service 包初始化顺序（同 um_percentile 其他调用点）
    from server_fast.app.irs.service.um_percentile import PCT_PREFIX

    pre = PCT_PREFIX[metric]
    col = f"{pre}_pct_10y"
    sql = (f"SELECT as_of, {col} FROM bds_valuation_percentile "
           f"WHERE subject_type = :t AND symbol = :s AND as_of <= CURDATE() "
           f"AND status_{pre} = 'ok' ")
    params: dict = {"t": subject_type, "s": symbol}
    if start:
        sql += "AND as_of >= :d0 "
        params["d0"] = start
    sql += "ORDER BY as_of ASC"
    rows = db.execute(text(sql), params).all()
    if not rows:
        return None
    return {
        "window": "10y",
        "dates": [iso_date(r[0]) for r in rows],
        "values": [None if r[1] is None else round(float(r[1]), 2) for r in rows],
    }


def _load_prices(db: Session, symbol: str,
                 start: Optional[date]) -> Optional[tuple[pd.DataFrame, Optional[str]]]:
    """日频 OHLCV（2026-11-30 由只取 close 扩展为全列，供 K 线块）。

    按 (symbol, trade_date) 去重，同日优先保留带 sec_type 标签的正式行。
    实测 `bds_history_market` 有 `sec_type/adjust` 为 NULL 的残留行（4 个指数各 1 行），
    不去重会让同一天出现两个点、回撤序列错位。
    `start` 是取数起点（调用方传预热起点）；open/high/low/volume 允许 NULL，
    行有效性仍以 close 是否有值为准（与扩展前一致）。
    """
    sql = ("SELECT trade_date, open, high, low, close, volume, sec_type, adjust "
           "FROM bds_history_market "
           "WHERE symbol = :s AND trade_date <= CURDATE() ")
    params: dict = {"s": symbol}
    if start:
        sql += "AND trade_date >= :d0 "
        params["d0"] = start
    sql += "ORDER BY trade_date ASC"
    rows = db.execute(text(sql), params).all()

    def _f(v) -> Optional[float]:
        """Numeric → float（DB 直出的 Decimal 不能进 pandas 运算，close 原实现就转过）。"""
        return None if v is None else float(v)

    by_date: dict = {}
    for d, o, h, l, c, v, sec_type, _adjust in rows:
        if c is None:
            continue
        if d in by_date and sec_type is None:
            continue
        by_date[d] = (_f(o), _f(h), _f(l), float(c), _f(v))
    if not by_date:
        return None
    keys = sorted(by_date)
    df = pd.DataFrame(
        {
            "open": [by_date[k][0] for k in keys],
            "high": [by_date[k][1] for k in keys],
            "low": [by_date[k][2] for k in keys],
            "close": [by_date[k][3] for k in keys],
            "volume": [by_date[k][4] for k in keys],
        },
        index=pd.to_datetime(keys),
    )
    adjust = next((r[7] for r in rows if r[7]), None)
    return df, adjust


def _fallback(db: Session, symbol: str) -> Optional[dict]:
    """无估值/行情标的的降级展示：主表现成行情字段，后端算百分比。"""
    r = db.execute(text(
        "SELECT price, py_close, y_high, y_low FROM irs_underlying_monitor "
        "WHERE symbol = :s"), {"s": symbol}).first()
    if not r:
        return None
    price, py_close, y_high, y_low = [None if v is None else float(v) for v in r]

    def pct(a, b):
        if a is None or b in (None, 0):
            return None
        return round((a / b - 1) * 100, 2)

    return {
        "price": price,
        "py_close": py_close,
        "y_high": y_high,
        "y_low": y_low,
        "ytd_return_pct": pct(price, py_close),
        "to_high_pct": pct(price, y_high),
        "to_low_pct": pct(price, y_low),
    }


def _arr(series: pd.Series) -> list:
    return [None if pd.isna(v) else float(v) for v in series]


def _resample_kline(df: pd.DataFrame, period: str) -> pd.DataFrame:
    """日频 OHLCV 重采样为 周/月/年 K 线（2026-11-30 增周期切换）。

    - open=组首、high=组内最大、low=组内最小、close=组末、volume=组内求和
      （上游 volume 允许 NULL，用 min_count=1 保证全 NULL 组输出 NULL 而不是 0）；
    - 日期标签取组内**最后一个实际交易日**——周期自然末日可能是周末/停市日，
      直接用自然边界会让最后一根 K 线日期跑到数据末日之后；
    - `day` / 未知值 / 空表原样返回。
    """
    rule = KLINE_PERIOD_RULES.get(period)
    if not rule or df.empty:
        return df
    keys = df.index.to_period(rule)
    out = df.groupby(keys).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", lambda s: s.sum(min_count=1)),
    )
    out.index = pd.DatetimeIndex(df.index.to_series().groupby(keys).last().values)
    return out


def _build_kline(df_full: pd.DataFrame, df: pd.DataFrame) -> dict:
    """K 线块（2026-11-30）：OHLCV 原值 + 均线/MACD，在含预热段的完整序列上算好再切片。

    - MA5/20/60/90/120/250（2026-11-30 用户调参）：close 简单滑动平均；
    - MACD：A 股标准参数 (12,26,9)，DIF=EMA12−EMA26、DEA=EMA9(DIF)、BAR=2×(DIF−DEA)；
    - 输出只含请求区间（`df`），与 performance.dates 同一条去重后的价格序列对齐；
    - 预热不足 / 上游缺列的头部或单点回填 null，前端断线 / 跳过该蜡烛展示。
    """
    close = df_full["close"]
    ma = {f"ma{n}": close.rolling(n).mean() for n in (5, 20, 60, 90, 120, 250)}
    dif = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    bar = 2 * (dif - dea)
    idx = df.index

    def col(s: pd.Series) -> list:
        return [None if pd.isna(v) else round(float(v), 4) for v in s.loc[idx]]

    return {
        "dates": [iso_date(d) for d in idx],
        "open": col(df["open"]),
        "high": col(df["high"]),
        "low": col(df["low"]),
        "close": col(df["close"]),
        # 上游原始单位（个股=股），前端只做万/亿缩写展示，不换算手数
        "volume": [None if pd.isna(v) else round(float(v), 2) for v in df["volume"]],
        "ma": {k: col(v) for k, v in ma.items()},
        "macd": {"dif": col(dif), "dea": col(dea), "bar": col(bar)},
    }


def build(symbol: str, range_key: str = "10y", metric: str = "pe_ttm",
          db: Optional[Session] = None, period: str = "day") -> dict:
    """一次返回五块数据（2026-11-30 增 K 线块）。`symbol` 是业务主键（id 会漂移，禁用 id 关联）。

    默认区间近 10 年（2026-11-09 改，原 5 年）、默认指标 PE(TTM)、默认 K 线周期日（2026-11-30）；
    与路由 `Query("10y")`、前端 `range` 初值三处必须同步（period 同理）。
    `period` 只作用于 kline 块：performance/估值仍是日频口径，不随周期变。
    """
    own = db is None
    session = SessionLocal() if own else db
    try:
        today = date.today()
        start = _start_date(range_key, today)
        latest_td = _latest_trade_date(session)

        # ① 分位：唯一入口，只读整行（函数内导入，避开 service 包初始化顺序）
        from server_fast.app.irs.service import um_percentile

        pct = um_percentile.read_row(symbol, session)
        subject_type = (pct or {}).get("subject_type") or _subject_type(session, symbol)

        # ② 估值原始值序列
        val = _load_valuation(session, symbol, subject_type, metric, start) if subject_type else None

        # ②b 估值分位历史序列（对照图叠加线，2026-12-01；无按日历史行的标的返回 None）
        pct_hist = _load_pct_hist(session, symbol, subject_type, metric, start) if subject_type else None

        # ③④⑤ 累计收益率 + 回撤 + K 线（同一条去重后的价格序列，同一套复权口径）。
        # 取数用预热起点，指标在完整序列上算好再切片；累计收益率/回撤只在
        # 请求区间切片上归一（区间首日口径不变），绝不吃预热段。
        # 周/月/年 K 线的 MA250 是 250 根**周期线**（周≈5 年、月≈21 年、年≈250 年），
        # 400 自然日预热窗远远不够 ⇒ 非日周期直接全量取数做指标底座（单标的几千行，可忽略）；
        # 输出仍按请求区间切片，performance 的日频切片口径不变。
        warmup_start = (
            (start - timedelta(days=KLINE_WARMUP_DAYS)) if start else None
        ) if period == "day" else None
        prices = _load_prices(session, symbol, warmup_start)
        perf = None
        kline = None
        if prices is not None and not prices[0].empty:
            df_full, adjust = prices
            df = (df_full[df_full.index >= pd.Timestamp(start)]
                  if start is not None else df_full)
            cum, cum_ret, dd = cum_return_drawdown(df)
            perf = {
                "dates": [iso_date(d) for d in df.index],
                "cum_return": _arr(cum_ret["close"]),
                "drawdown": _arr(dd["close"]),
                "summary": drawdown_summary(cum, cum_ret, dd, "close"),
                # 个股后复权、指数不复权，前端只展示不推断
                "adjust": adjust or ("post" if subject_type == "stock" else "none"),
                "first_close": round(float(df["close"].iloc[0]), 4),
                "last_close": round(float(df["close"].iloc[-1]), 4),
            }
            # K 线底座：非日周期先重采样再切片（周期首根可能含区间起点前的日，
            # 与日频「首日即区间起点」的边缘差异，属周期聚合的自然语义）
            if period != "day":
                df_full_k = _resample_kline(df_full, period)
                df_k = (df_full_k[df_full_k.index >= pd.Timestamp(start)]
                        if start is not None else df_full_k)
            else:
                df_full_k, df_k = df_full, df
            kline = _build_kline(df_full_k, df_k)

        coverage = {
            "percentile": pct is not None,
            "valuation": bool(val and any(v is not None for v in val["values"])),
            "price": perf is not None,
        }
        price_as_of = (perf or {}).get("summary", {}).get("end_date")
        stale_days = None
        if latest_td and price_as_of:
            # 交易日口径：0=当日、1=T−1、2=T−2（按 bds_trade_date 数交易日）。
            # 与风险看板/风险引擎共用 risk_scenario._stale_days，禁止用日历天差
            # ——跨周末会凭空虚高 2 天，也禁止在本模块另写一套计数。
            # 函数内导入：避开 service 包初始化顺序（同 um_percentile）。
            from server_fast.app.irs.service import risk_scenario

            stale_days = risk_scenario._stale_days(
                session, date.fromisoformat(price_as_of), latest_td)

        if not coverage["valuation"] and not coverage["price"]:
            message = "该标的暂无估值与日频行情落表数据（外盘 / 商品类），下方仅展示主表行情字段，不构成累计收益率或回撤。"
        elif not coverage["valuation"]:
            message = "该标的无估值序列，仅展示行情走势与回撤。"
        elif not coverage["price"]:
            message = "该标的无日频行情序列，仅展示估值分位与估值曲线。"
        elif not coverage["percentile"]:
            message = "该标的最新估值分位截面缺失（未落盘），分位区显示 —。"
        else:
            message = None

        return {
            "symbol": symbol,
            "subject_type": subject_type,
            "range": range_key,
            "period": period,
            "metric": metric,
            "metric_label": METRIC_LABELS[metric],
            "coverage": coverage,
            "percentile": pct,
            "valuation": val,
            "pct_hist": pct_hist,
            "performance": perf,
            "kline": kline,
            "fallback": _fallback(session, symbol),
            "freshness": {
                "latest_trade_date": iso_date(latest_td),
                "percentile_as_of": (pct or {}).get("as_of"),
                "percentile_source_as_of": (pct or {}).get("source_as_of"),
                "valuation_as_of": (val or {}).get("as_of"),
                "price_as_of": price_as_of,
                "stale_days": stale_days,
            },
            "message": message,
        }
    finally:
        if own:
            session.close()
