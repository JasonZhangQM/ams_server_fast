# -*- coding: utf-8 -*-
"""bds 应用路由。

bds 模块只负责"数据管理"：数据同步 + 基础查询 + 下拉选项。
可视化分析查询已迁移至 irs 模块。

提供查询路由与同步路由：
- GET  /bds/trade-dates             查询交易日历
- GET  /bds/symbol-infos            查询证券信息
- GET  /bds/symbol-industries       行业下拉选项
- GET  /bds/history-markets         历史行情
- GET  /bds/index-codes             指数代码下拉
- GET  /bds/index-constituents      指数成分股
- GET  /bds/index-cum-returns       指数累计收益率
- GET  /bds/fund-balances           资产负债表
- GET  /bds/fund-incomes            利润表
- GET  /bds/fund-cashflows         现金流量表
- GET  /bds/finance-derivs          财务指标
- GET  /bds/daily-valuations        估值指标
- GET  /bds/daily-mktvalues         每日市值
- GET  /bds/economic-indicators     经济指标（基础查询，可视化分析用 irs）
- GET  /bds/economic-indicator-codes 经济指标代码下拉
- GET  /bds/gold-reserves           黄金储备
- GET  /bds/gold-reserve-countries  黄金储备国家下拉
- GET  /bds/daily-indicators        美债收益率指标
- GET  /bds/daily-indicator-codes   美债收益率代码下拉
- POST /bds/sync/{target}           数据同步（按 target 触发对应 service）
- POST /bds/sync/index-constituent  指数成分股同步/回填（异步任务，复用 bds_sync_task 轮询进度）
- POST /bds/sync/index-fund-agg     指数成分股财务聚合（异步任务，复用 bds_sync_task 轮询进度）
- POST /bds/sync/mark-synced        标记标的当日已完成批量同步（写 bds_symbol_info.sync_at）
"""
from datetime import date, datetime, timedelta
from typing import List, Optional

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel as PydanticModel
from sqlalchemy.orm import Session
from sqlalchemy import and_, func, or_, select, text

from server_fast.app.bds.models import (
    BdsSyncTask,
    DailyIndicator, 
    DailyMktvalue, 
    DailyValuation, 
    EconomicIndicator, 
    FinanceDeriv,
    FundBalance,
    FundCashflow, 
    FundIncome, 
    GoldReserve, 
    HistoryMarket,
    IndexConstituent, 
    IndexConstituentSync,
    OptionConfig,
    OptionInfo,
    OptionMarket,
    SymbolInfo,
    TradeDate,
    ValuationPercentile,
)
from server_fast.app.bds.schemas import (
    BdsSyncTaskOut,
    BatchSyncRequest,
    ChainSyncRequest,
    DailyIndicatorOut,
    DailyMktvalueOut,
    DailyValuationOut,
    EconomicIndicatorOut,
    FinanceDerivOut,
    FundBalanceOut,
    FundCashflowOut,
    FundIncomeOut,
    GoldReserveOut,
    HistoryMarketOut,
    HistoryTargetsResolveRequest,
    IndexConstituentOut,
    IndexConstituentSyncRequest,
    IndexFundAggSyncRequest,
    IndexValuationRow,
    IndexValuationSyncRequest,
    MacroSyncRequest,
    OptionConfigCreate,
    OptionConfigOut,
    OptionConfigUpdate,
    OptionInfoOut,
    OptionInfoProductOut,
    OptionMarketOut,
    OptionMarketUpdate,
    SymbolInfoOut,
    TradeDateOut,
    ValuationPercentileRow,
    ValuationPctSubjectOut,
    ValuationPctSyncRequest,
)
from server_fast.app.bds.services import (
    aggregate_index_fund,
    check_index_config_consistency,
    fetch_realtime_index_prices,
    get_macro_history_targets,
    insert_trade_date_em_sql,
    refresh_table_stat,
    resolve_total,
    STAT_TABLES,
    upsert_all_gold_reserves_sql,
    upsert_all_daily_indicators_sql,
    upsert_daily_valuation_sql,
    upsert_daily_mktvalue_sql,
    upsert_economic_indicator_from_wscn_sql,
    upsert_finance_deriv_sql,
    upsert_fund_balance_sql,
    upsert_fund_cashflow_sql,
    upsert_fund_income_sql,
    upsert_gold_reserve_sql,
    upsert_index_constituent_sql,
    upsert_history_market_sql,
    sync_history_market,
    sync_symbol_info_all,
    upsert_symbol_info_excel_sql,
    upsert_symbol_info_gm_sql,
    upsert_daily_indicator_sql,
    plan_index_constituent_backfill,
    validate_history_targets,
)
from server_fast.app.bds.config import Config
from server_fast.app.bds.services.valuation import index_valuation
from server_fast.app.bds.services.valuation import stock_valuation
from server_fast.app.bds.services.valuation import percentile_store
from server_fast.app.bds.services.market_data import option_info, option_market
from server_fast.app.bds.services.market_data.cum_return import cum_return_drawdown
from server_fast.common.db import SessionLocal, get_db
from server_fast.common.pagination import PageResponse

# 批量同步后台线程需要的依赖
import logging
import re
import threading
from server_fast.sync_runner import TABLES, resolve_symbols, run_tasks

logger = logging.getLogger("uvicorn.error")

# 停止信号字典移至 sync_task_utils.py：bills 的导入任务线程（scope='bills_import'）
# 也要注册到这里，供 POST /bds/stop/batch-sync 统一触发；此处别名保持本文件引用不变
from server_fast.app.bds.sync_task_utils import STOP_EVENTS as _stop_events
from server_fast.app.bds.sync_task_utils import cleanup_zombies as _cleanup_zombies
# 跨模块段执行器：bds 不 import irs / bills（规则 4.12），只从注册表按名取用
from server_fast.app.bds.sync_task_utils import (
    get_stage_runner,
    get_chain_card_runner,
    register_chain_card_runner,
    pop_stage_runtime,
    set_stage_runtime,
)

router = APIRouter(prefix="/bds", tags=["bds"])

# 列表接口 offset 上限（护栏，不改变分页语义）
#
# 背景：MySQL 的 OFFSET 分页必须先丢弃前 offset 行才能返回本页，代价 O(offset)。
# 两张 6M 级日频表（bds_daily_valuation / bds_daily_mktvalue）实测在 offset≈9万~10万
# 处执行计划从 `type=index key=k_dv_td` 退化为 `type=ALL + Using filesort`（扫 636 万行，
# 与 offset 大小无关），耗时从 2s 跳到 61s；点「最后一页」（offset=6,885,940）更需 142s
# （全表扫描 31s + filesort ~111s）。前端 axios 默认 10s 超时必然失败，且端点是同步 def，
# 客户端断开不取消服务端查询 ⇒ 每次点击白占一个连接与线程 142s，连点会冲掉
# innodb_buffer_pool_size(128MB) 并拖慢其他请求。
#
# ⚠️ 取值必须落在执行计划悬崖之前。实测（bds_daily_valuation，6,431,637 行，128MB buffer pool）：
#   offset=90,000   → type=index  key=k_dv_td            1.81s  ✅ 仍走索引
#   offset=95,000+  → type=ALL + Using filesort          92s    ❌ 全表扫描 + 完整排序
# 悬崖精确位置在 90,000~95,000 之间（9 万仍在索引上）。取 50,000：末页实测 0.6~1.3s（两表），
# 距悬崖留一倍余量，可达深度是 10,000 的 5 倍。曾试 100,000（崖后：末页 86.4s、前端 10s 必超时，
# 且被放行的正是必然失败的那一页）⇒ 已否，上限必须停在悬崖之前。
# 另：任一 symbol 的全部历史行数上限 = 交易日总数 8,742，故带 symbol 筛选的请求永不触顶。
MAX_LIST_OFFSET = 50_000


def _guard_list_offset(offset: int) -> None:
    """拦截过深的 offset（见 MAX_LIST_OFFSET 说明），避免 61~142s 的深翻页查询。"""
    if offset > MAX_LIST_OFFSET:
        raise HTTPException(
            status_code=400,
            detail=(
                f"offset 超出上限 {MAX_LIST_OFFSET}（当前 offset={offset}）。"
                "深翻页需全表扫描，耗时可达数分钟；请用「股票代码」或「交易起始日」"
                "筛选缩小范围后再翻页。"
            ),
        )


def _run_sync(task_name: str, func) -> dict:
    """统一的同步任务执行器：调用 service 函数并捕获异常。

    service 函数内部自管理 session（使用 pandas.to_sql + settings.DB_ENGINE），
    因此此处不再注入 db 依赖。
    """
    try:
        func()
        return {"status": "ok", "message": f"{task_name} synced"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


_GM_FATAL_CODE_RE = re.compile(r'"status"\s*:\s*(\d+)')
_GM_FATAL_HINTS = ('1001', '无法连接到终端服务', '终端服务', 'TimeoutError', '连接超时', '无法连接',
                   'gm 终端', '请检查 gm 终端')


def _is_gm_fatal(raw_error: str) -> bool:
    """判断 gm 错误是否为终端断连等致命错误（需立即中止批量同步）。"""
    if not raw_error:
        return False
    # 先匹配 gm 结构化错误里的 status 码
    m = _GM_FATAL_CODE_RE.search(raw_error)
    if m and m.group(1) in ('1001', '1002'):  # 1001=无法连接, 1002=连接超时
        return True
    # 再关键词兜底
    raw_lower = raw_error.lower()
    return any(h.lower() in raw_lower for h in _GM_FATAL_HINTS)


def _extract_gm_code(raw_error: str) -> int | None:
    """从 gm 原始错误字符串里提取 status 码。"""
    if not raw_error:
        return None
    m = _GM_FATAL_CODE_RE.search(raw_error)
    return int(m.group(1)) if m else None


def _build_sync_response(symbol: str, steps: dict, errors: dict | None = None,
                         skip_label: str = "报告期") -> dict:
    """根据 steps 中 symbol 对应的保存条数构建同步响应。

    - -2：跳过（库内已是最新<skip_label>，未调 gm）
    - -1：同步失败（gm 终端未启动或接口异常）
    - 0：无数据可导入
    - >0：成功导入 count 条

    skip_label: 仅影响 -2 分支文案的中缀 —— 日频两表（每日估值/市值）传「交易日」，
                报告期类端点走默认「报告期」以保持原文案不变。
    errors: dict 可选，service 返回的原始错误字典 {symbol: str(e)}。
            若 errors[symbol] 命中 gm 终端断连，response 会附加 fatal=True + gm_code 字段，
            调用方（sync_runner）应立即中止整个批量同步。
    """
    raw = (errors or {}).get(symbol, '') if errors else ''
    gm_code = _extract_gm_code(raw)
    fatal = _is_gm_fatal(raw)

    count = steps.get(symbol, 0)
    if count == -2:
        return {"status": "no_data", "message": f"已是最新{skip_label}，无需导入：{symbol}"}
    if count == -1:
        body: dict = {"status": "error"}
        if fatal:
            body.update(fatal=True, gm_code=gm_code,
                        message=f"gm 终端不可用（code={gm_code or '?'}）：{symbol}")
        else:
            body.update(message=f"同步失败：{symbol}，请检查 gm 终端是否启动")
        return body
    if count == 0:
        return {"status": "no_data", "message": f"无数据可导入：{symbol}，请检查 gm 终端是否启动"}
    return {"status": "success", "message": f"同步完成：{symbol}，更新 {count} 条", "steps": steps}


@router.get("/trade-dates", response_model=PageResponse[TradeDateOut])
def list_trade_dates(
    start_date: Optional[str] = Query(None, description="开始日期 YYYY-MM-DD"),
    end_date: Optional[str] = Query(None, description="结束日期 YYYY-MM-DD"),
    limit: int = Query(100, ge=1),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """查询交易日历数据，支持可选的日期范围筛选。

    ⚠️ 无筛选时 total 读 bds_table_stat 缓存（宏观分段同步 trade_date 段收尾重算），
    缓存缺失/过旧回落 information_schema 估算并置 total_is_estimated=true；有筛选走精确
    COUNT(*)。offset 受 MAX_LIST_OFFSET 护栏限制，前端 setPaginationTotal 同步截断可达页数。

    排序：交易日倒序（11-15）。列表原先没有 ORDER BY，MySQL 对 offset/limit 不保证
    顺序，首屏是 1991 年的老数据且翻页可能跳行/重复；id 作次级键兜底同日重复行。
    """
    _guard_list_offset(offset)
    query = db.query(TradeDate)
    if start_date:
        query = query.filter(TradeDate.trade_date >= start_date)
    if end_date:
        query = query.filter(TradeDate.trade_date <= end_date)
    total, total_estimated = resolve_total(db, query, TradeDate, bool(start_date or end_date))
    items = (query.order_by(TradeDate.trade_date.desc(), TradeDate.id.desc())
             .offset(offset).limit(limit).all())
    return {
        "items": [item.to_dict() for item in items],
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.get("/symbol-infos", response_model=PageResponse[SymbolInfoOut])
def list_symbol_infos(
    request: Request,  # 仅用于护栏：拦截已删除的旧参数 exclude_synced_today
    symbol: Optional[str] = Query(None, description="代码精确匹配（对应 UK 最左前缀）"),
    industry: Optional[str] = Query(None, description="行业精确匹配（list_filter）"),
    market: Optional[str] = Query(None, description="市场精确匹配：上交所/深交所/北交所"),
    board: Optional[str] = Query(None, description="板块精确匹配：主板/创业板/科创板/北交所"),
    keyword: Optional[str] = Query(None, description="代码或名称任一模糊匹配（OR，用于远程搜索）"),
    exclude_synced_since: Optional[date] = Query(
        None,
        description="剔除 sync_at >= 该日期（服务器本地日）的标的，用于批量同步断点续跑；"
                    "不传=不跳过。例：2026-10-18 表示跳过 18 日起已同步的代码",
    ),
    sync_status: Optional[str] = Query(
        None,
        description="当日同步状态筛选：synced=仅今日已同步；unsynced=仅今日未同步（含从未同步）；不传=全部",
        pattern="^(synced|unsynced)$",
    ),
    trading_status: Optional[str] = Query(
        None,
        description="退市状态筛选：trading=仅在市（含已公告未退市）；delisted=仅已实际退市；不传=全部",
        pattern="^(trading|delisted)$",
    ),
    only_stock: bool = Query(
        False,
        description="为 True 时只返回 A 股个股（market 非空），剔除指数（4 沪指 + 创业板指）与美股/黄金",
    ),
    limit: int = Query(86, ge=1),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """查询证券基本信息，支持可选过滤。

    过滤规则：
    - symbol          → == 精确匹配（对应 UK 最左前缀）
    - industry        → == 精确匹配
    - market / board  → == 精确匹配（取值域固定，前端用常量下拉）
    - keyword         → symbol/name 任一包含即命中（OR，远程搜索保留模糊）
    - exclude_synced_since → 剔除 sync_at >= 该日期 的标的（sync_at 为空或早于该日期者保留）
    - sync_status     → 当日同步状态：synced=仅今日已同步，unsynced=仅今日未同步，不传=全部（见下）
    - trading_status  → 退市状态筛选：trading=仅在市，delisted=仅已退市，不传=全部（见下）
    - only_stock      → 仅 A 股个股（market 非空）；指数/美股/黄金的 market 恒为 NULL，用于批量同步剔除指数
    """
    # 护栏：旧参数 exclude_synced_today 已于 2026-10-19 删除。
    # FastAPI 对未声明的 query 参数是静默忽略 ⇒ 不拦的话旧调用会悄悄退化成「不跳过」，
    # 把已同步的标的整轮重跑（每只 6 张表空转）。因此显式拒绝并提示改名。
    if "exclude_synced_today" in request.query_params:
        raise HTTPException(
            status_code=400,
            detail="参数 exclude_synced_today 已删除，请改用 exclude_synced_since=YYYY-MM-DD",
        )

    query = db.query(SymbolInfo)
    if symbol:
        query = query.filter(SymbolInfo.symbol == symbol)
    # 仅 A 股个股：market 由 symbol 前缀推导（services/symbol_info/market_board.py），
    # 指数（4 沪指 + SZSE.399006）与 SPX/NDX/NDX100/GC00Y 恒为 NULL ⇒ 非空即 A 股个股。
    if only_stock:
        query = query.filter(SymbolInfo.market.isnot(None))
    # 市场 / 板块 / 行业：精确匹配，传 '__EMPTY__' 时筛选 NULL 或空串
    if market == '__EMPTY__':
        query = query.filter(or_(SymbolInfo.market.is_(None), SymbolInfo.market == ''))
    elif market:
        query = query.filter(SymbolInfo.market == market)
    if board == '__EMPTY__':
        query = query.filter(or_(SymbolInfo.board.is_(None), SymbolInfo.board == ''))
    elif board:
        query = query.filter(SymbolInfo.board == board)
    if industry == '__EMPTY__':
        query = query.filter(or_(SymbolInfo.industry.is_(None), SymbolInfo.industry == ''))
    elif industry:
        query = query.filter(SymbolInfo.industry == industry)
    # 退市状态筛选（三态，无「默认排除退市」的隐式行为）
    # - trading  = 仅在市（delisted_date 为 NULL，或为未来日期 ⇒ 已公告未退市）
    # - delisted = 仅已实际退市（delisted_date 已到期）
    # - 不传     = 全部，不过滤
    today = date.today()
    if trading_status == 'delisted':
        query = query.filter(SymbolInfo.delisted_date.isnot(None), SymbolInfo.delisted_date <= today)
    elif trading_status == 'trading':
        query = query.filter(
            or_(SymbolInfo.delisted_date.is_(None), SymbolInfo.delisted_date > today)
        )
    if keyword:
        # 关键字对 symbol / name / sec_abbr 做 OR 模糊匹配，支持输入代码、全称、拼音缩写搜索
        query = query.filter(
            or_(
                SymbolInfo.symbol.contains(keyword),
                SymbolInfo.name.contains(keyword),
                SymbolInfo.sec_abbr.contains(keyword),
            )
        )
    # 当日同步状态筛选（三态，与 trading_status 同一风格）
    # - synced   = 仅今日已批量同步（sync_at == 今日）
    # - unsynced = 仅今日未同步（sync_at 为 NULL 或早于今日）
    # - 不传     = 全部，不过滤
    if sync_status == 'synced':
        query = query.filter(SymbolInfo.sync_at == today)
    elif sync_status == 'unsynced':
        query = query.filter(or_(SymbolInfo.sync_at.is_(None), SymbolInfo.sync_at != today))
    if exclude_synced_since:
        # 只保留「从未标记」或「标记日期早于所选日期」的标的；sync_at 为未来值也按已同步剔除
        query = query.filter(
            or_(SymbolInfo.sync_at.is_(None), SymbolInfo.sync_at < exclude_synced_since)
        )
    total = query.count()  # 应用所有过滤条件后的总记录数
    items = query.offset(offset).limit(limit).all()
    return {"items": [item.to_dict() for item in items], "total": total, "limit": limit, "offset": offset}


@router.get("/symbol-industries")
def list_symbol_industries(db: Session = Depends(get_db)):
    """返回证券信息表中去重后的行业列表。

    数据源为 bds_symbol_info 表的 industry 字段（DISTINCT 去重，排除 NULL 与空串），
    按行业名称升序排序，供前端行业筛选下拉使用。无需分页。
    """
    rows = (
        db.query(SymbolInfo.industry)
        .filter(SymbolInfo.industry.isnot(None), SymbolInfo.industry != "")
        .distinct()
        .order_by(SymbolInfo.industry.asc())
        .all()
    )
    industries = [r[0] for r in rows]
    return {"industries": industries}


@router.post("/sync/trade-date")
def sync_trade_date():
    """同步交易日历（触发 insert_trade_date_em_sql）。

    返回值说明：
    - status: 同步状态，成功为 "ok"
    - message: 同步结果描述信息
    - updated_count: 新增的交易日数量（0 表示无需更新）
    """
    try:
        updated_count = insert_trade_date_em_sql()
        return {"status": "ok", "message": "trade-date synced", "updated_count": updated_count or 0}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sync/symbol-info")
def sync_symbol_info():
    """同步证券信息：东财 Excel + gm 串行执行（前端一个「同步证券信息」按钮）。

    返回 steps 数组，前端 executeSync 会拼成「同步成功：东财Excel:更新N条; gm证券信息:更新M条」。
    任一通道失败 ⇒ 500（detail 指明通道；已成功通道的写入仍生效，端点幂等、可重跑）。
    """
    try:
        return sync_symbol_info_all()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sync/mark-synced")
def mark_synced(
    symbol: str = Query(..., description="股票代码，精确匹配单个标的"),
    db: Session = Depends(get_db),
):
    """标记某标的「当日已完成批量同步」：写 bds_symbol_info.sync_at = 服务器本地当日。

    由批量同步 notebook 在该 symbol 的全部目标表都返回 success / no_data 之后调用。
    幂等：重复调用只把 sync_at 刷新为当日，不回写其他字段。

    ⚠️ 本端点只写 sync_at 一个字段，与 upsert_symbol_info_excel_sql 的
    ON DUPLICATE KEY UPDATE 子句不重叠，故两者互不覆盖。

    返回值说明：
    - status: ok / error
    - symbol: 标的代码
    - sync_at: 写入的日期（YYYY-MM-DD）
    - updated: 受影响行数（0 表示库中无该 symbol）
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空", "updated": 0}
    today = date.today()
    updated = (
        db.query(SymbolInfo)
        .filter(SymbolInfo.symbol == symbol)
        .update({"sync_at": today}, synchronize_session=False)
    )
    db.commit()
    if updated == 0:
        return {"status": "error", "message": f"未找到标的：{symbol}", "updated": 0}
    return {
        "status": "ok",
        "symbol": symbol,
        "sync_at": today.strftime("%Y-%m-%d"),
        "updated": updated,
    }


@router.post("/sync/targets/resolve")
def resolve_history_targets(req: HistoryTargetsResolveRequest):
    """校验历史行情目标清单（**只读**，不触发同步）。

    供「手写清单」启动前预览（历史行情目标校验端点，scope 仅作回显）：
    返回每个代码是否存在、标的类型（stock/index），以及不可用原因
    （信息表无此代码 / 类型无法判定 / 本轮明确跳过）。

    `scope=watch` 是 2026-11-15 之前「财务及行情批量同步」的监测标的档：前端选项已取消，
    但 API 与历史任务仍保留兼容。宏观与基础数据同步卡片的「历史行情」段不调本端点，
    它在后端运行时从 `irs_underlying_monitor` 取清单（见 get_macro_history_targets）。
    """
    result = validate_history_targets(req.symbols)
    result['scope'] = req.scope
    return result


@router.post("/sync/history-market")
def sync_history_market_endpoint(
    symbol: str = Query(..., description="单个标的代码（个股或指数），精确匹配"),
):
    """同步**单个标的**的历史行情：个股后复权（post）、指数不复权（none）。

    这是批量同步 `table='history_market'` 的落点（`sync_runner` 逐标的 POST 本端点）。
    返回 status ∈ success/no_data/skipped/error：
    - `skipped` = 按规则确定性不处理（类型无法判定 / 上市日为空 / 明确跳过清单），
      带 `reason` 字段；批量侧把它写入任务 errors，保证「跳过原因入库」。
    - `error` 命中 gm 终端断连时附加 `fatal=true`，供批量熔断。

    标的类型由证券信息表判定（industry='A股指数' → 指数；market 非空 → 个股），
    不依赖 Config.INDEX_CODE 白名单。
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空"}
    res = sync_history_market(symbol)
    if res.get("status") == "error":
        raw = res.get("message", "")
        if _is_gm_fatal(raw):
            res["fatal"] = True
            res["gm_code"] = _extract_gm_code(raw)
    return res


@router.post("/sync/history-market-index")
def sync_history_market_index():
    """同步指数历史行情数据到数据库。

    触发底层 upsert_history_market_sql() 函数，遍历配置中所有指数代码，
    通过 GM 接口获取历史行情并执行 upsert 操作。

    返回值说明：
    - status: 同步状态，成功为 "ok"
    - message: 同步结果描述信息
    - updated_count: 成功更新的指数代码数量（统计获取条数 > 0 的 symbol 数量）

    异常处理：
    - 捕获所有异常并抛出 HTTP 500 错误，返回异常详情
    """
    try:
        # Config.INDEX_CODE 与信息表 industry='A股指数' 的一致性只告警、不阻断同步
        consistency_warnings = check_index_config_consistency()
        # 调用底层服务函数执行同步，返回各 symbol 的获取条数字典
        steps, _errors = upsert_history_market_sql()
        # 统计实际有更新数据的 symbol 数量（获取条数 > 0 表示有新增数据）
        updated_count = sum(1 for count in steps.values() if count > 0)
        return {"status": "ok", "message": "history-market-index synced",
                "updated_count": updated_count,
                "consistency_warnings": consistency_warnings}
    except Exception as e:
        # 捕获异常并转换为 HTTP 500 错误响应
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history-markets", response_model=PageResponse[HistoryMarketOut])
def list_history_markets(
    symbol: Optional[str] = Query(None, description="代码精确匹配"),
    keyword: Optional[str] = Query(None, description="代码 / 名称模糊搜索（远程搜索用）"),
    sec_type: Optional[str] = Query(
        None, pattern="^(stock|index)$", description="标的类型筛选: stock=个股/index=指数，不传=全部"),
    start_date: Optional[str] = Query(None, description="交易期间起始日 YYYY-MM-DD"),
    end_date: Optional[str] = Query(None, description="交易期间截止日 YYYY-MM-DD"),
    limit: int = Query(100, ge=1),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """查询历史行情（**个股 + 指数**），支持代码精确匹配、类型筛选、关键字搜索和日期范围筛选。

    - 名称：优先取 `bds_symbol_info.name`（个股/指数同名口径），取不到再回退
      `Config.INDEX_CODE.sec_name`（兼容配置里保留的展示名）。
    - `sec_type` 过滤兼容存量行：升级前写入的行 `sec_type IS NULL`，语义上全部是指数
      （2026-11-06 前本表只存指数），故筛选 index 时把 NULL 一并纳入，**不修改存量数据**。
    - 排序 `trade_date DESC, id DESC`：同日有数千行，必须有 id 兜底才是全序，
      翻页才不会重复/漏行；该顺序与 `k_ih_td`（二级索引末尾隐含主键）方向一致，
      可走反向索引扫描，避免深翻页 filesort。
    - 无筛选时 total 读 `bds_table_stat` 缓存（见 services/table_stat.py），缓存缺失/过旧
      回落 information_schema 估算并置 total_is_estimated=true；前端据此标 ≈。
    - ⚠️ offset 受 MAX_LIST_OFFSET 护栏限制（与两个日频端点同口径），前端
      setPaginationTotal 同步截断可达页数并在前缀提示「请用筛选缩小范围」。
    """
    _guard_list_offset(offset)
    query = db.query(HistoryMarket)
    if symbol:
        query = query.filter(HistoryMarket.symbol == symbol)
    if keyword:
        kw = f"%{keyword}%"
        # 名称匹配走子查询（bds_symbol_info.name），避免在 2000 万行的大表上 JOIN 放大代价
        name_hit = db.query(SymbolInfo.symbol).filter(SymbolInfo.name.like(kw))
        query = query.filter(or_(HistoryMarket.symbol.like(kw), HistoryMarket.symbol.in_(name_hit)))
    if sec_type == "index":
        # 存量行（NULL）= 升级前的指数行情
        query = query.filter(or_(HistoryMarket.sec_type == "index", HistoryMarket.sec_type.is_(None)))
    elif sec_type == "stock":
        query = query.filter(HistoryMarket.sec_type == "stock")
    if start_date:
        query = query.filter(HistoryMarket.trade_date >= start_date)
    if end_date:
        query = query.filter(HistoryMarket.trade_date <= end_date)
    total, total_estimated = resolve_total(
        db, query, HistoryMarket, bool(symbol or keyword or sec_type or start_date or end_date))
    items = (
        query.order_by(HistoryMarket.trade_date.desc(), HistoryMarket.id.desc())
        .offset(offset).limit(limit).all()
    )

    # 名称映射：只查本页涉及的 symbol（一次 IN 查询），不逐行回表
    symbols = {item.symbol for item in items}
    name_map = {}
    if symbols:
        name_map = {
            s: n for s, n in
            db.query(SymbolInfo.symbol, SymbolInfo.name)
            .filter(SymbolInfo.symbol.in_(symbols)).all()
        }
    items_dict = []
    for item in items:
        d = item.to_dict()
        d["sec_type"] = item.sec_type or "index"  # 存量行按指数解读
        d["sec_name"] = (name_map.get(item.symbol)
                         or Config.INDEX_CODE.get(item.symbol, {}).get("sec_name"))
        items_dict.append(d)
    return {"items": items_dict, "total": total, "limit": limit, "offset": offset,
            "total_is_estimated": total_estimated}


@router.get("/index-codes")
def list_index_codes():
    """返回应用配置的指数代码列表。

    数据源为 Config.INDEX_CODE 字典，确保前端下拉选项与后端指数配置
    保持一致，无需依赖数据库查询。每项包含：
    - code（指数代码）、sec_name（指数名称）
    - gm_supported：gm 是否支持该指数（`data_source='yfinance'` 的如 SP500 为 False）
      ⇒ 前端成分股同步的勾选项据此过滤，不把不支持 gm 的指数下发给回填任务。
    """
    index_codes = [
        {
            "code": code,
            "sec_name": info["sec_name"],
            "gm_supported": info.get("data_source") != "yfinance",
        }
        for code, info in Config.INDEX_CODE.items()
    ]
    return {"index_codes": index_codes}


@router.get("/index-constituents", response_model=PageResponse[IndexConstituentOut])
def list_index_constituents(
    index_code: Optional[str] = Query(default=None, description="指数代码精确匹配"),
    symbol: Optional[str] = Query(default=None, description="成分股代码精确匹配"),
    trade_date: Optional[date] = Query(default=None, description="交易日期 YYYY-MM-DD"),
    dedup: bool = Query(default=False, description="按成分股代码去重，每只保留交易日期最新的一条"),
    limit: int = Query(default=10, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询指数成分股，支持指数代码精确匹配、成分股代码精确匹配和具体交易日期筛选。

    - dedup=False（默认）：返回全部符合条件明细，按 trade_date 降序（同日按 id 升序，翻页稳定）。
    - dedup=True：按成分股代码（symbol）去重，每只仅保留交易日期最新的一条；
      若同一交易日该股票同属多个指数，取 index_code 最小的那条（tie-break 确定性，每 symbol 恰一行）。
      total 为去重后的行数（COUNT(DISTINCT symbol)）。

    响应中每条记录附加 sec_name 字段（从 Config.INDEX_CODE 查找）。

    ⚠️ 无筛选且 dedup=False 时 total 读 bds_table_stat 缓存（指数成分同步线程收尾重算），
    缓存缺失/过旧回落 information_schema 估算并置 total_is_estimated=true；
    dedup=True 的 total 是 COUNT(DISTINCT symbol)，与全表行数不同源 ⇒ 恒走精确值。
    offset 受 MAX_LIST_OFFSET 护栏限制，前端 setPaginationTotal 同步截断可达页数。
    """
    _guard_list_offset(offset)
    # 公共过滤条件（两个分支共用）
    filters = []
    if index_code:
        filters.append(IndexConstituent.index_code == index_code)  # index_code 精确匹配
    if symbol:
        filters.append(IndexConstituent.symbol == symbol)  # symbol 精确匹配
    if trade_date:
        filters.append(IndexConstituent.trade_date == trade_date)  # 具体交易日期精确匹配

    result_items = []

    if dedup:
        # 去重分支：窗口函数按 symbol 分区、trade_date 降序取 rn=1
        # tie-break：同日跨多指数时取 index_code 最小的那条；id 兜底保证顺序确定
        rn = func.row_number().over(
            partition_by=IndexConstituent.symbol,
            order_by=(
                IndexConstituent.trade_date.desc(),
                IndexConstituent.index_code.asc(),
                IndexConstituent.id.asc(),
            ),
        ).label("rn")
        ranked = (
            select(
                IndexConstituent.index_code,
                IndexConstituent.symbol,
                IndexConstituent.weight,
                IndexConstituent.trade_date,
                rn,
            )
            .where(*filters)
            .subquery()
        )
        rows = db.execute(
            select(ranked)
            .where(ranked.c.rn == 1)
            .order_by(ranked.c.trade_date.desc(), ranked.c.index_code.asc(), ranked.c.symbol.asc())
            .offset(offset)
            .limit(limit)
        ).all()
        # 去重后 total = distinct symbol 数（口径 A 下与去重后的行数严格相等）
        # 🔴 与全表行数不同源，绝不能读 bds_table_stat 缓存
        total = db.query(func.count(func.distinct(IndexConstituent.symbol))).filter(*filters).scalar() or 0
        total_estimated = False
        for row in rows:
            item_dict = {
                "index_code": row.index_code,
                "symbol": row.symbol,
                "weight": row.weight,
                "trade_date": row.trade_date.strftime("%Y-%m-%d") if row.trade_date else None,
            }
            # 附加 sec_name 字段（从 Config.INDEX_CODE 查找，不存数据库）
            item_dict["sec_name"] = Config.INDEX_CODE.get(row.index_code, {}).get("sec_name")
            result_items.append(item_dict)
    else:
        query = db.query(IndexConstituent)
        if filters:
            query = query.filter(*filters)
        # 按 trade_date 降序；同日期行按 id 升序兜底，避免顺序不稳导致翻页重复/漏行
        query = query.order_by(IndexConstituent.trade_date.desc(), IndexConstituent.id.asc())
        total, total_estimated = resolve_total(db, query, IndexConstituent, bool(filters))
        items = query.offset(offset).limit(limit).all()
        # 附加 sec_name 字段（从 Config.INDEX_CODE 查找，不存数据库）
        for item in items:
            item_dict = item.to_dict()
            item_dict["sec_name"] = Config.INDEX_CODE.get(item.index_code, {}).get("sec_name")
            result_items.append(item_dict)

    return {
        "items": result_items,
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.post("/sync/index-constituent", response_model=BdsSyncTaskOut)
def sync_index_constituent(req: IndexConstituentSyncRequest):
    """启动指数成分股同步/回填（后台线程异步执行），返回 task 供前端轮询进度。

    请求体（JSON）：
    - index_codes: 必填，本次要处理的指数代码清单（前端页面勾选）。后端硬校验：
      空清单 / 未知代码 / `data_source='yfinance'`（如 SP500）→ 400，不静默跳过。
    - start_date: 可选，回填起点 YYYY-MM-DD。不传则各指数从**核查水位 `checked_to`+1**
      增量（水位未初始化退回库内最新 trade_date+1，库中无该指数数据则从 listed_date 起）；
      传了则从该日回填到今天——传早于当前水位的日期属「历史补录」，水位不回退，
      若补出新的名单变化会在任务 errors 里提示「需重算该区间指数估值」。

    口径：变更键为成分股名单（symbol 集合），只在"名单变化"的交易日留存快照，不存每日权重；
    已存交易日自动跳过（断点续跑安全）。

    停止：POST /bds/stop/batch-sync?task_id=<id>。
    ⚠️ 与 /run/batch-sync 共用 bds_sync_task 与停止信号 ⇒ 二者全局互斥（有一方 running 则 409）。
    """
    db = next(get_db())
    try:
        # 1. 参数校验（先于建任务，避免非法入参在任务表里留下垃圾记录）
        try:
            plan = plan_index_constituent_backfill(req.index_codes, req.start_date)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # 2. 清理僵尸任务 + 互斥检查
        _cleanup_zombies(db, minutes=5)
        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409, detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        # 3. 建任务（scope=index_backfill，与批量同步的 scope 区分开）
        task = _create_index_backfill_task(db, req, plan)

        # 4. 注册停止信号并启动后台线程（daemon=True：进程退出时自动终止）
        _stop_events[task.id] = threading.Event()
        t = threading.Thread(
            target=_run_constituent_thread,
            args=(task.id, [p["code"] for p in plan["per_index"]], req.start_date),
            daemon=True,
        )
        t.start()

        return task

    finally:
        db.close()


def _create_index_backfill_task(db: Session, req: IndexConstituentSyncRequest, plan: dict) -> BdsSyncTask:
    """建指数成分股回填任务行（POST /bds/sync/index-constituent 与串联同步链复用）。

    plan 为 plan_index_constituent_backfill 的产物；校验失败抛 HTTPException。
    """
    task = BdsSyncTask(
        scope="index_backfill",
        scope_params={
            "index_codes": [p["code"] for p in plan["per_index"]],
            "start_date": req.start_date.isoformat() if req.start_date else None,
        },
        tables=["index-constituent"],
        status="running",
        total_count=plan["total"],
        done_count=0,
        success_count=0,
        no_data_count=0,
        error_count=0,
        progress=0,
        errors=None,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@router.post("/sync/index-fund-agg", response_model=BdsSyncTaskOut)
def sync_index_fund_agg(req: IndexFundAggSyncRequest):
    """启动指数成分股财务聚合（后台线程异步执行），返回 task 供前端轮询进度。

    口径：三大报表（资产负债表/利润表/现金流量表）按指数成分股逐科目求和，
    纯库内计算不调 gm；聚合行与个股混存同一批表，sec_type='index' 区分。
    时点成分：对报告期 R 取成分快照 S = MAX(trade_date) WHERE trade_date <= R；
    早于首份快照的报告期跳过，原因作为 no_data 类型写入任务 errors；
    覆盖率落库（snap_cons_cnt/agg_cons_cnt）；每次对该指数全历史重算覆盖
    （幂等，唯一键 symbol+rpt_date）。

    请求体：index_codes 必填（页面勾选），空/未知 → 400，不静默跳过。
    停止：POST /bds/stop/batch-sync?task_id=<id>。
    ⚠️ 与 /run/batch-sync 共用 bds_sync_task 与停止信号 ⇒ 二者全局互斥（有一方 running 则 409）。
    """
    db = next(get_db())
    try:
        # 1. 参数校验（先于建任务，避免非法入参在任务表里留下垃圾记录）
        codes = list(dict.fromkeys((c or "").strip() for c in req.index_codes if c and c.strip()))
        if not codes:
            raise HTTPException(status_code=400, detail="index_codes 不能为空，至少选择一个指数")
        unknown = [c for c in codes if c not in Config.INDEX_CODE]
        if unknown:
            raise HTTPException(status_code=400, detail=f"未知指数代码：{unknown}")

        # 2. 清理僵尸任务 + 互斥检查
        _cleanup_zombies(db, minutes=5)
        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409, detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        # 3. 建任务（scope=index_fund_agg，14 字符 ≤16；与批量同步的 scope 区分开）
        task = _create_index_fund_agg_task(db, codes, req.start_date)

        # 4. 注册停止信号并启动后台线程（daemon=True：进程退出时自动终止）
        _stop_events[task.id] = threading.Event()
        t = threading.Thread(
            target=_run_index_fund_agg_thread,
            args=(task.id, codes, req.start_date),
            daemon=True,
        )
        t.start()

        return task

    finally:
        db.close()


def _create_index_fund_agg_task(db: Session, codes: list, start_date) -> BdsSyncTask:
    """建指数财务聚合任务行（POST /bds/sync/index-fund-agg 与串联同步链复用）。

    codes 为去重校验后的指数清单；校验失败抛 HTTPException。
    """
    # 起点在未来日期 ⇒ 三表过滤后必然 0 行、只有 deriv 空转，属误用（2026-11-24）
    if start_date is not None and start_date > date.today():
        raise HTTPException(status_code=400, detail=f"start_date {start_date} 晚于今天，未来日期无报告期可聚合")
    task = BdsSyncTask(
        scope="index_fund_agg",
        scope_params={
            "index_codes": codes,
            "start_date": start_date.isoformat() if start_date else None,
        },
        tables=["fund-balance", "fund-income", "fund-cashflow"],
        status="running",
        total_count=len(codes),
        done_count=0,
        success_count=0,
        no_data_count=0,
        error_count=0,
        progress=0,
        errors=None,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@router.get("/index-cum-returns")
def list_index_cum_returns(
    start_date: Optional[str] = Query(
        default=None, description="起始日期 YYYY-MM-DD，默认当前日期前10年"
    ),
    symbols: Optional[List[str]] = Query(
        default=None, description="限定指数代码（可多值）；不传返回 Config.INDEX_CODE 全部"
    ),
    db: Session = Depends(get_db),
):
    """查询指数累计收益率。

    逻辑说明：
    1. 查询 bds_history_market 表中 trade_date >= start_date 且 symbol 在
       Config.INDEX_CODE 字典键中的全部记录。symbols 多值参数可进一步子集过滤。
    2. 用 pandas 透视数据：行索引为 trade_date（升序），列名为通过
       Config.INDEX_CODE[symbol]['sec_name'] 映射的指数名称，值为 close 收盘价。
    3. 累计收益率计算：(df/df.iloc[0]-1)*100，保留两位小数。
    4. 空数据时返回 {"trade_dates": [], "series": {}}。
    5. 非空时构造响应：trade_dates 为日期字符串列表（YYYY-MM-DD），
       series 为 {指数名称: 累计收益率列表}，NaN 转 null。
    """
    # 默认起始日：当前日期前 10 年
    if start_date is None:
        start_date = (date.today() - timedelta(days=365 * 10)).strftime("%Y-%m-%d")

    # symbol 白名单：symbols 有传就只看传入的，但必须在 INDEX_CODE 内
    allowed = list(Config.INDEX_CODE.keys())
    if symbols:
        allowed = [s for s in symbols if s in Config.INDEX_CODE]
        if not allowed:
            # 过滤后无合法 symbol，返回空结构
            return {
                "trade_dates": [],
                "series": {},
                "max_drawdown": {},
                "realtime_source": None,
            }

    # 查询满足条件的全部指数历史记录
    rows = (
        db.query(HistoryMarket)
        .filter(
            HistoryMarket.trade_date >= start_date,
            HistoryMarket.symbol.in_(allowed),
        )
        .all()
    )

    # 空数据直接返回空结构
    if not rows:
        return {
            "trade_dates": [],
            "series": {},
            "max_drawdown": {},
            "realtime_source": None,
        }

    # 构造 DataFrame 并透视：行=trade_date，列=symbol，值=close
    df = pd.DataFrame(
        [
            {
                "trade_date": r.trade_date,
                "symbol": r.symbol,
                "close": float(r.close) if r.close is not None else np.nan,
            }
            for r in rows
        ]
    )
    df = df.pivot(index="trade_date", columns="symbol", values="close")
    # 按 trade_date 升序排序（在 rename 前排序，便于后续以 symbol 列名拼接实时行情）
    df = df.sort_index(ascending=True)

    # 优化：按列检查每个指数在今日是否有数据，仅对缺失的指数调用实时接口
    # 场景：部分指数历史数据已更新到今日（如 A 股已收盘入库），另一部分未更新（如 SP500 时差延迟）
    today = date.today()
    if today in df.index:
        # 历史 index 含今日：检查每列在今日是否有非 NaN 值
        today_row = df.loc[today]
        missing_symbols = [sym for sym in df.columns if pd.isna(today_row[sym])]
    else:
        # 历史 index 不含今日：所有指数都缺今日数据
        missing_symbols = list(df.columns)

    if missing_symbols:
        # 仅为缺失的指数调用实时接口，避免不必要的网络开销
        realtime_prices, realtime_source = fetch_realtime_index_prices(missing_symbols)
    else:
        # 所有指数今日数据均已入库，无需调用实时接口
        realtime_prices, realtime_source = {}, None

    # 拼接当日实时行情：此时 df 列名仍为 symbol，可直接用 realtime_prices 匹配
    if realtime_prices:
        # 构造今日实时行：每个 symbol 列填入实时价（缺失填 NaN）
        today_row = pd.Series(
            {sym: realtime_prices.get(sym, np.nan) for sym in df.columns},
            name=today,
        )
        # 历史末尾日期早于今日，必然走新增行分支（覆盖分支仅防御性保留）
        if today in df.index:
            for sym, price in realtime_prices.items():
                if sym in df.columns:
                    df.loc[today, sym] = price
        else:
            df = pd.concat([df, pd.DataFrame([today_row])])
            df = df.sort_index(ascending=True)

    # 列名由 symbol 映射为 sec_name（指数名称）
    df = df.rename(columns={k: v["sec_name"] for k, v in Config.INDEX_CODE.items()})

    # 累计收益率 / 回撤：口径唯一实现在 market_data/cum_return.py
    # （2026-11-08 抽出，irs 标的监测抽屉共用；此处行为不变）
    _, cum_df, max_drawdown_df = cum_return_drawdown(df)

    # 日期字符串列表（YYYY-MM-DD 格式）
    trade_dates = [d.strftime("%Y-%m-%d") for d in cum_df.index]

    # 构造 series：{指数名称: 累计收益率列表}，NaN 转 None（JSON 序列化为 null）
    series = {
        col_name: [None if pd.isna(v) else float(v) for v in cum_df[col_name]]
        for col_name in cum_df.columns
    }

    # 构造 max_drawdown：{指数名称: 最大回撤列表}，NaN 转 None
    max_drawdown = {
        col_name: [None if pd.isna(v) else float(v) for v in max_drawdown_df[col_name]]
        for col_name in max_drawdown_df.columns
    }

    return {
        "trade_dates": trade_dates,
        "series": series,
        "max_drawdown": max_drawdown,
        "realtime_source": realtime_source,
    }


@router.post("/sync/fund-balance")
def sync_fund_balance(
    symbol: str = Query(..., description="股票代码，精确匹配单个标的"),
    force: bool = Query(False, description="True=跳过「已是最新报告期」判断，强制按增量同步"),
):
    """同步资产负债表数据，接收单个股票代码，获取并入库。

    默认先比对库内该标的 MAX(rpt_date) 与 bds_symbol_info.latest_rpt_date，
    已追平则判定数据已最新，不调 gm 直接返回 no_data；force=True 可绕过该判断。

    🔴 批量同步落点：sync_runner 逐标的 POST 本端点（table='fund-balance'），
    前端列表页已无同步入口（统一走批量同步），但本端点不可删除。
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空"}
    steps, errors = upsert_fund_balance_sql([symbol], force=force)
    return _build_sync_response(symbol, steps, errors)


def _query_fund_reports(model, db: Session, symbol, rpt_type, start_date, limit, offset,
                        sec_type=None, end_date=None, agg_scope=None):
    """通用财务报表查询（FundBalance/FundIncome/FundCashflow/FinanceDeriv 共用）。

    过滤规则：symbol 精确匹配、rpt_type 精确匹配、rpt_date 起止日（报告期间）；
    sec_type 可选精确匹配（stock=个股 / index=指数成分股聚合行），四端点均暴露
    该参数（不传=不过滤；指数行由聚合同步写入）；
    agg_scope 可选精确匹配（all=全部成分 / exfin=剔除金融，2026-12-01 增），
    不传=不过滤。
    排序规则：rpt_date 降序，同 rpt_date 按 pub_date 降序。

    分页采用「先取 id 再回表」两步：
      1) 只查主键（索引覆盖扫描，不读 20+ 个字段），排序由
         k_*_rpt (rpt_date, pub_date) / k_*_type_rpt 索引支撑，offset 再深也不回表；
      2) 按主键回表取整行，再按第 1 步的 id 顺序还原。

    排序末尾补 id DESC 是**必要的**，不只是锦上添花：(rpt_date, pub_date) 存在大量
    并列（同一报告期同一披露日有数千行），只按这两列排序时并列块内的先后由执行计划
    决定 —— 加索引前走 filesort、加索引后走 backward index scan，两者给出的并列序
    不同，实测 offset=50,000 时返回的是两个完全不同的 20 行集合。补 id 后成为全序，
    「第 N 页」有唯一定义，翻页不会重复或漏行；且 InnoDB 二级索引末尾隐含主键，
    (rpt_date, pub_date) 索引的物理序正是 (rpt_date, pub_date, id)，加 id 不引入
    filesort（实测 1.5 ms，深 offset 38 ms）。

    为什么不回表后再 ORDER BY 一次：二次排序会丢掉第 1 步确定的顺序，也会破坏上一条
    说的全序保证。

    ⚠️ 无筛选时 total 读 bds_table_stat 缓存（财务四表与两张日频表同属批量同步
    TABLES，收尾 targets=tables 自动重算），缓存缺失/过旧回落 information_schema
    估算并置 total_is_estimated=true；有任一筛选（symbol / rpt_type / start_date /
    end_date）一律走精确 COUNT(*)。offset 受 MAX_LIST_OFFSET 护栏限制，前端
    setPaginationTotal 同步截断可达页数并提示「请用筛选缩小范围」。
    """
    _guard_list_offset(offset)
    query = db.query(model)
    if symbol:
        query = query.filter(model.symbol == symbol)
    if rpt_type is not None:
        query = query.filter(model.rpt_type == rpt_type)
    if start_date:
        query = query.filter(model.rpt_date >= start_date)
    if end_date:
        query = query.filter(model.rpt_date <= end_date)
    if sec_type:
        query = query.filter(model.sec_type == sec_type)
    if agg_scope:
        query = query.filter(model.agg_scope == agg_scope)
    # rpt_type 用 is not None 判（与过滤条件一致），避免将来出现 0 值时误判成「无筛选」
    has_filter = bool(symbol or rpt_type is not None or start_date or end_date or sec_type or agg_scope)
    total, total_estimated = resolve_total(db, query, model, has_filter)

    id_rows = (
        query.with_entities(model.id)
        .order_by(model.rpt_date.desc(), model.pub_date.desc(), model.id.desc())
        .offset(offset).limit(limit).all()
    )
    ids = [r[0] for r in id_rows]

    by_id = {}
    if ids:
        by_id = {item.id: item for item in db.query(model).filter(model.id.in_(ids)).all()}
    items = [by_id[i] for i in ids if i in by_id]

    return {
        "items": [item.to_dict() for item in items],
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.get("/fund-balances", response_model=PageResponse[FundBalanceOut])
def list_fund_balances(
    symbol: Optional[str] = Query(default=None, description="股票代码精确匹配"),
    rpt_type: Optional[int] = Query(default=None, description="报表类型 1/6/9/12"),
    start_date: Optional[date] = Query(default=None, description="报告期间起始日"),
    end_date: Optional[date] = Query(default=None, description="报告期间截止日"),
    sec_type: Optional[str] = Query(
        default=None,
        description="主体类型筛选: stock=个股 / index=指数成分股聚合；不传=不过滤",
    ),
    agg_scope: Optional[str] = Query(
        default=None,
        description="汇总口径筛选: all=全部成分 / exfin=剔除金融；不传=不过滤",
    ),
    limit: int = Query(default=10, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询资产负债表数据，支持代码精确匹配、报表类型和报告期间筛选。"""
    return _query_fund_reports(FundBalance, db, symbol, rpt_type, start_date, limit, offset,
                               sec_type=sec_type, end_date=end_date, agg_scope=agg_scope)


@router.post("/sync/fund-income")
def sync_fund_income(
    symbol: str = Query(..., description="股票代码，精确匹配单个标的"),
    force: bool = Query(False, description="True=跳过「已是最新报告期」判断，强制按增量同步"),
):
    """同步利润表数据，接收单个股票代码，获取并入库。

    默认先比对库内该标的 MAX(rpt_date) 与 bds_symbol_info.latest_rpt_date，
    已追平则判定数据已最新，不调 gm 直接返回 no_data；force=True 可绕过该判断。

    🔴 批量同步落点：sync_runner 逐标的 POST 本端点（table='fund-income'），
    前端列表页已无同步入口（统一走批量同步），但本端点不可删除。
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空"}
    steps, errors = upsert_fund_income_sql([symbol], force=force)
    return _build_sync_response(symbol, steps, errors)


@router.get("/fund-incomes", response_model=PageResponse[FundIncomeOut])
def list_fund_incomes(
    symbol: Optional[str] = Query(default=None, description="股票代码精确匹配"),
    rpt_type: Optional[int] = Query(default=None, description="报表类型 1/6/9/12"),
    start_date: Optional[date] = Query(default=None, description="报告期间起始日"),
    end_date: Optional[date] = Query(default=None, description="报告期间截止日"),
    sec_type: Optional[str] = Query(
        default=None,
        description="主体类型筛选: stock=个股 / index=指数成分股聚合；不传=不过滤",
    ),
    agg_scope: Optional[str] = Query(
        default=None,
        description="汇总口径筛选: all=全部成分 / exfin=剔除金融；不传=不过滤",
    ),
    limit: int = Query(default=10, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询利润表数据，支持代码精确匹配、报表类型和报告期间筛选。"""
    return _query_fund_reports(FundIncome, db, symbol, rpt_type, start_date, limit, offset,
                               sec_type=sec_type, end_date=end_date, agg_scope=agg_scope)


@router.post("/sync/fund-cashflow")
def sync_fund_cashflow(
    symbol: str = Query(..., description="股票代码，精确匹配单个标的"),
    force: bool = Query(False, description="True=跳过「已是最新报告期」判断，强制按增量同步"),
):
    """同步现金流量表数据，接收单个股票代码，获取并入库。

    默认先比对库内该标的 MAX(rpt_date) 与 bds_symbol_info.latest_rpt_date，
    已追平则判定数据已最新，不调 gm 直接返回 no_data；force=True 可绕过该判断。

    🔴 批量同步落点：sync_runner 逐标的 POST 本端点（table='fund-cashflow'），
    前端列表页已无同步入口（统一走批量同步），但本端点不可删除。
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空"}
    steps, errors = upsert_fund_cashflow_sql([symbol], force=force)
    return _build_sync_response(symbol, steps, errors)


@router.get("/fund-cashflows", response_model=PageResponse[FundCashflowOut])
def list_fund_cashflows(
    symbol: Optional[str] = Query(default=None, description="股票代码精确匹配"),
    rpt_type: Optional[int] = Query(default=None, description="报表类型 1/6/9/12"),
    start_date: Optional[date] = Query(default=None, description="报告期间起始日"),
    end_date: Optional[date] = Query(default=None, description="报告期间截止日"),
    sec_type: Optional[str] = Query(
        default=None,
        description="主体类型筛选: stock=个股 / index=指数成分股聚合；不传=不过滤",
    ),
    agg_scope: Optional[str] = Query(
        default=None,
        description="汇总口径筛选: all=全部成分 / exfin=剔除金融；不传=不过滤",
    ),
    limit: int = Query(default=10, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询现金流量表数据，支持代码精确匹配、报表类型和报告期间筛选。"""
    return _query_fund_reports(FundCashflow, db, symbol, rpt_type, start_date, limit, offset,
                               sec_type=sec_type, end_date=end_date, agg_scope=agg_scope)


@router.post("/sync/finance-deriv")
def sync_finance_deriv(
    symbol: str = Query(..., description="股票代码，精确匹配单个标的"),
    force: bool = Query(False, description="True=跳过「已是最新报告期」判断，强制按增量同步"),
):
    """同步财务指标数据，接收单个股票代码，获取并入库。

    默认先比对库内该标的 MAX(rpt_date) 与 bds_symbol_info.latest_rpt_date，
    已追平则判定数据已最新，不调 gm 直接返回 no_data；force=True 可绕过该判断。

    🔴 批量同步落点：sync_runner 逐标的 POST 本端点（table='finance-deriv'），
    前端列表页已无同步入口（统一走批量同步），但本端点不可删除。
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空"}
    steps, errors = upsert_finance_deriv_sql([symbol], force=force)
    return _build_sync_response(symbol, steps, errors)


@router.get("/finance-derivs", response_model=PageResponse[FinanceDerivOut])
def list_finance_derivs(
    symbol: Optional[str] = Query(default=None, description="股票代码精确匹配"),
    rpt_type: Optional[int] = Query(default=None, description="报表类型 1/6/9/12"),
    start_date: Optional[date] = Query(default=None, description="报告期间起始日"),
    end_date: Optional[date] = Query(default=None, description="报告期间截止日"),
    sec_type: Optional[str] = Query(
        default=None,
        description="主体类型筛选: stock=个股 / index=指数成分股聚合；不传=不过滤",
    ),
    agg_scope: Optional[str] = Query(
        default=None,
        description="汇总口径筛选: all=全部成分 / exfin=剔除金融；不传=不过滤",
    ),
    limit: int = Query(default=10, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询财务指标数据，支持代码精确匹配、报表类型和报告期间筛选。"""
    return _query_fund_reports(FinanceDeriv, db, symbol, rpt_type, start_date, limit, offset,
                               sec_type=sec_type, end_date=end_date, agg_scope=agg_scope)


@router.post("/sync/daily-valuation")
def sync_daily_valuation(symbol: str = Query(..., description="股票代码，精确匹配单个标的")):
    """同步估值指标数据，接收单个股票代码，获取并入库。

    目标交易日取「交易日且 ≥17:00（盘后数据出齐）的当日，否则前一交易日」；
    库内已追平则跳过、返回 no_data（未调 gm）。
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空"}
    steps, errors = upsert_daily_valuation_sql([symbol])
    return _build_sync_response(symbol, steps, errors, skip_label="交易日")


@router.get("/daily-valuations", response_model=PageResponse[DailyValuationOut])
def list_daily_valuations(
    symbol: Optional[str] = Query(default=None, description="股票代码精确匹配"),
    start_date: Optional[date] = Query(default=None, description="交易期间起始日"),
    end_date: Optional[date] = Query(default=None, description="交易期间截止日"),
    limit: int = Query(default=10, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询估值指标数据，支持代码精确匹配和交易日期范围筛选。

    排序规则：trade_date 降序。
    symbol 使用精确匹配（走 uk(symbol, trade_date) 复合索引最左前缀，~3ms），
    原 LIKE '%xxx%' 前导通配无法走 B+Tree 索引，120 万行下需全表扫描 ~7s。

    ⚠️ 无筛选时 total 不数全表（643 万行 COUNT(*) 需 5~8s，占首屏 87%），改读
    bds_table_stat 缓存（批量同步收尾重算，见 services/table_stat.py）；缓存缺失/过旧
    则回落 information_schema 估算并置 total_is_estimated=true。有筛选走精确 COUNT(*)。
    ⚠️ offset 受 MAX_LIST_OFFSET 护栏限制（深翻页会退化为全表扫描 + filesort）。
    """
    _guard_list_offset(offset)
    query = db.query(DailyValuation)
    if symbol:
        query = query.filter(DailyValuation.symbol == symbol)
    if start_date:
        query = query.filter(DailyValuation.trade_date >= start_date)
    if end_date:
        query = query.filter(DailyValuation.trade_date <= end_date)
    total, total_estimated = resolve_total(db, query, DailyValuation, bool(symbol or start_date or end_date))
    items = (
        query.order_by(DailyValuation.trade_date.desc())
        .offset(offset).limit(limit).all()
    )
    return {
        "items": [item.to_dict() for item in items],
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.post("/sync/daily-mktvalue")
def sync_daily_mktvalue(symbol: str = Query(..., description="股票代码，精确匹配单个标的")):
    """同步每日市值数据，接收单个股票代码，获取并入库。

    目标交易日取「交易日且 ≥17:00（盘后数据出齐）的当日，否则前一交易日」；
    库内已追平则跳过、返回 no_data（未调 gm）。
    """
    if not symbol:
        return {"status": "error", "message": "symbol 不能为空"}
    steps, errors = upsert_daily_mktvalue_sql([symbol])
    return _build_sync_response(symbol, steps, errors, skip_label="交易日")


@router.get("/daily-mktvalues", response_model=PageResponse[DailyMktvalueOut])
def list_daily_mktvalues(
    symbol: Optional[str] = Query(default=None, description="股票代码精确匹配"),
    start_date: Optional[date] = Query(default=None, description="交易期间起始日"),
    end_date: Optional[date] = Query(default=None, description="交易期间截止日"),
    limit: int = Query(default=10, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询每日市值数据，支持代码精确匹配和交易日期范围筛选。

    排序规则：trade_date 降序。
    symbol 使用精确匹配（走 uk(symbol, trade_date) 复合索引最左前缀，~3ms）。

    无筛选时 total 同 /daily-valuations：读 bds_table_stat 缓存，不数全表。
    ⚠️ offset 同受 MAX_LIST_OFFSET 护栏限制。
    """
    _guard_list_offset(offset)
    query = db.query(DailyMktvalue)
    if symbol:
        query = query.filter(DailyMktvalue.symbol == symbol)
    if start_date:
        query = query.filter(DailyMktvalue.trade_date >= start_date)
    if end_date:
        query = query.filter(DailyMktvalue.trade_date <= end_date)
    total, total_estimated = resolve_total(db, query, DailyMktvalue, bool(symbol or start_date or end_date))
    items = (
        query.order_by(DailyMktvalue.trade_date.desc())
        .offset(offset).limit(limit).all()
    )
    return {
        "items": [item.to_dict() for item in items],
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.post("/refresh-table-stat")
def refresh_table_stat_endpoint(
    tables: Optional[List[str]] = Query(
        None, description="同步目标名列表（如 daily-valuation）；留空=全部登记表"
    ),
    db: Session = Depends(get_db),
):
    """手工重算列表页总数缓存（bds_table_stat）。

    正常由批量同步收尾自动刷新；本端点用于手工校准，例如批量同步没跑而数据已变，
    或想让「共 N 条」立刻变准（2026-10-16 建立的 L1-b 计数表）。

    ⚠️ 一次全表精确 COUNT(*)：600 万行级每表 5~8s，串行执行。
    返回 {表名: 精确行数}，如 {"bds_daily_valuation": 6442891}。
    """
    if tables:
        unknown = [t for t in tables if t not in STAT_TABLES]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"未知同步目标名：{unknown}，可选：{list(STAT_TABLES)}",
            )
    return {"status": "ok", "tables": refresh_table_stat(db, targets=tables)}


@router.get("/economic-indicators", response_model=PageResponse[EconomicIndicatorOut])
def list_economic_indicators(
    indicator_code: Optional[str] = Query(default=None, description="指标代码精确匹配"),
    category: Optional[str] = Query(default=None, description="类别精确匹配"),
    country: Optional[str] = Query(default=None, description="国别精确匹配"),
    start_date: Optional[date] = Query(default=None, description="报告日期起始日"),
    end_date: Optional[date] = Query(default=None, description="报告日期结束日"),
    limit: int = Query(default=100, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询经济指标数据，支持指标代码/类别/国别精确匹配和报告日期范围筛选。

    排序规则：report_date 降序，同 report_date 按 indicator_code 升序。

    ⚠️ 无筛选时 total 读 bds_table_stat 缓存（宏观分段同步 wscn 段收尾重算），缓存缺失/过旧
    回落 information_schema 估算并置 total_is_estimated=true；有筛选走精确 COUNT(*)。
    offset 受 MAX_LIST_OFFSET 护栏限制，前端 setPaginationTotal 同步截断可达页数。
    """
    _guard_list_offset(offset)
    query = db.query(EconomicIndicator)
    # indicator_code 精确匹配
    if indicator_code:
        query = query.filter(EconomicIndicator.indicator_code == indicator_code)
    # category 精确匹配
    if category:
        query = query.filter(EconomicIndicator.category == category)
    # country 精确匹配
    if country:
        query = query.filter(EconomicIndicator.country == country)
    # 报告日期范围过滤
    if start_date:
        query = query.filter(EconomicIndicator.report_date >= start_date)
    if end_date:
        query = query.filter(EconomicIndicator.report_date <= end_date)
    has_filter = bool(indicator_code or category or country or start_date or end_date)
    total, total_estimated = resolve_total(db, query, EconomicIndicator, has_filter)
    items = (
        query.order_by(EconomicIndicator.report_date.desc(), EconomicIndicator.indicator_code.asc())
        .offset(offset).limit(limit).all()
    )
    return {
        "items": [item.to_dict() for item in items],
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.get("/economic-indicator-codes")
def list_economic_indicator_codes():
    """返回经济指标配置列表（数据源 Config.ECONOMIC_INDICATORS，无数据库查询）。

    每项包含 indicator_code、indicator_name、category、country、unit、frequency，
    供前端下拉选项使用。
    """
    indicators = [
        {
            "indicator_code": code,
            "indicator_name": info["name"],
            "indicator_short_name": info["short_name"],
            "category": info["category"],
            "country": info["country"],
            "unit": info["unit"],
            "frequency": info["frequency"],
        }
        for code, info in Config.ECONOMIC_INDICATORS.items()
    ]
    return indicators


@router.post("/sync/economic-indicator-wscn")
def sync_economic_indicator_wscn():
    """通过华尔街见闻日历接口同步经济指标数据。

    数据源：https://api-one-wscn.awtmt.com/apiv1/finance/macrodatas
    覆盖 Config.WSCN_INDICATOR_MAP 中 11 个可映射的美国指标，
    补充 FRED 缺失的 forecast/importance/revised/pub_date 字段。

    返回值说明：
    - status: success/no_data/error
    - message: 同步结果描述信息
    - count: 插入/更新条数（-1 表示失败）
    """
    count = upsert_economic_indicator_from_wscn_sql()
    if count == -1:
        return {"status": "error", "message": "wscn 同步失败，请查看后端日志", "count": count}
    if count == 0:
        return {"status": "no_data", "message": "wscn 无新数据可导入", "count": count}
    return {"status": "success", "message": f"wscn 同步完成，更新 {count} 条", "count": count}


@router.get("/gold-reserve-countries")
def list_gold_reserve_countries():
    """返回央行黄金储备主要持有国列表。

    数据源为 Config.GOLD_RESERVE_COUNTRIES 字典，确保前端下拉选项与后端配置
    保持一致，无需依赖数据库查询。每项包含 country_code、country_name、imf_code。
    """
    countries = [
        {"country_code": code, "country_name": info["country_name"], "imf_code": info["imf_code"]}
        for code, info in Config.GOLD_RESERVE_COUNTRIES.items()
    ]
    return {"countries": countries}


@router.get("/gold-reserves", response_model=PageResponse[GoldReserveOut])
def list_gold_reserves(
    country_code: Optional[List[str]] = Query(None, description="国家代码多选精确匹配"),
    start_date: Optional[str] = Query(None, description="开始日期 YYYY-MM-DD"),
    end_date: Optional[str] = Query(None, description="结束日期 YYYY-MM-DD"),
    limit: int = Query(100, ge=1),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """查询黄金储备数据，支持国家多选和日期范围筛选。

    按 rpt_date 降序、country_code 升序排序。

    ⚠️ 无筛选时 total 读 bds_table_stat 缓存（宏观分段同步 gold 段收尾重算），缓存缺失/过旧
    回落 information_schema 估算并置 total_is_estimated=true；有筛选走精确 COUNT(*)。
    offset 受 MAX_LIST_OFFSET 护栏限制，前端 setPaginationTotal 同步截断可达页数。
    """
    _guard_list_offset(offset)
    query = db.query(GoldReserve)
    if country_code:
        query = query.filter(GoldReserve.country_code.in_(country_code))
    if start_date:
        query = query.filter(GoldReserve.rpt_date >= start_date)
    if end_date:
        query = query.filter(GoldReserve.rpt_date <= end_date)
    has_filter = bool(country_code or start_date or end_date)
    total, total_estimated = resolve_total(db, query, GoldReserve, has_filter)
    items = query.order_by(GoldReserve.rpt_date.desc(), GoldReserve.country_code.asc()).offset(offset).limit(limit).all()
    return {
        "items": [item.to_dict() for item in items],
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.post("/sync/gold-reserve")
def sync_gold_reserve(country_code: str = Query(..., description="国家代码，精确匹配单个国家")):
    """同步单个国家央行黄金储备数据。

    返回值说明：
    - status: success/no_data/error
    - country_code: 同步的国家代码
    - count: 更新条数（-1 表示失败）
    - message: 同步结果说明，失败时含代理配置指引
    """
    if country_code not in Config.GOLD_RESERVE_COUNTRIES:
        raise HTTPException(status_code=400, detail=f"未知国家代码：{country_code}")
    try:
        count = upsert_gold_reserve_sql(country_code)
        if count == -1:
            # 同步失败：通常是 IMF SDMX API 不可达（DNS/SSL），提示用户配置代理
            return {
                "status": "error",
                "country_code": country_code,
                "count": -1,
                "message": (
                    f"同步失败：{country_code}。IMF SDMX API 不可达，"
                    "请在 server_fast/.env 中配置 HTTPS_PROXY 后重试"
                ),
            }
        if count == 0:
            return {"status": "no_data", "country_code": country_code, "count": 0, "message": f"无数据可导入：{country_code}"}
        return {"status": "success", "country_code": country_code, "count": count, "message": f"同步完成：{country_code}，更新 {count} 条"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sync/gold-reserves-all")
def sync_gold_reserves_all():
    """全量同步所有国家央行黄金储备数据。

    单国家失败不中断，返回各国同步结果字典。
    若全部失败，通常为网络无法访问 IMF API，需在 .env 配置 HTTPS_PROXY。
    """
    try:
        steps = upsert_all_gold_reserves_sql()
        # 全部失败时附加提示
        all_failed = all(v == -1 for v in steps.values())
        message = "全量同步完成"
        if all_failed:
            message = "全部国家同步失败，IMF SDMX API 不可达，请在 server_fast/.env 中配置 HTTPS_PROXY"
        return {"status": "ok", "steps": steps, "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/daily-indicator-codes")
def list_daily_indicator_codes():
    """返回美债收益率指标配置列表（数据源 Config.DAILY_INDICATORS，无数据库查询）。

    每项包含 indicator_code、indicator_name、indicator_short_name、category、
    country、unit、frequency，供前端下拉选项使用。
    """
    indicators = [
        {
            "indicator_code": code,
            "indicator_name": info["name"],
            "indicator_short_name": info["short_name"],
            "category": info["category"],
            "country": info["country"],
            "unit": info["unit"],
            "frequency": info["frequency"],
        }
        for code, info in Config.DAILY_INDICATORS.items()
    ]
    return indicators


@router.get("/daily-indicators", response_model=PageResponse[DailyIndicatorOut])
def list_daily_indicators(
    indicator_code: Optional[List[str]] = Query(default=None, description="指标代码多选 IN 匹配"),
    start_date: Optional[date] = Query(default=None, description="报告日期起始日"),
    end_date: Optional[date] = Query(default=None, description="报告日期结束日"),
    limit: int = Query(default=100, ge=1),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """查询美债收益率指标数据，支持指标代码多选 IN、报告日期范围筛选与分页。

    排序规则：report_date 降序，同 report_date 按 indicator_code 升序。

    ⚠️ 无筛选时 total 读 bds_table_stat 缓存（宏观分段同步 daily 段收尾重算），缓存缺失/过旧
    回落 information_schema 估算并置 total_is_estimated=true；有筛选走精确 COUNT(*)。
    offset 受 MAX_LIST_OFFSET 护栏限制，前端 setPaginationTotal 同步截断可达页数。
    """
    _guard_list_offset(offset)
    query = db.query(DailyIndicator)
    # indicator_code 多选 IN 过滤
    if indicator_code:
        query = query.filter(DailyIndicator.indicator_code.in_(indicator_code))
    # 报告日期范围过滤
    if start_date:
        query = query.filter(DailyIndicator.report_date >= start_date)
    if end_date:
        query = query.filter(DailyIndicator.report_date <= end_date)
    has_filter = bool(indicator_code or start_date or end_date)
    total, total_estimated = resolve_total(db, query, DailyIndicator, has_filter)
    items = (
        query.order_by(DailyIndicator.report_date.desc(), DailyIndicator.indicator_code.asc())
        .offset(offset).limit(limit).all()
    )
    return {
        "items": [item.to_dict() for item in items],
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.post("/sync/daily-indicator")
def sync_daily_indicator(indicator_code: str = Query(..., description="指标代码，精确匹配单个指标")):
    """同步单个日频经济指标数据。

    返回值说明：
    - status: success/no_data/error
    - message: 同步结果描述信息
    - indicator_code: 指标代码
    - count: 插入/更新条数（-1 表示失败）
    """
    if not indicator_code:
        return {"status": "error", "message": "indicator_code 不能为空",
                "indicator_code": indicator_code, "count": -1}
    if indicator_code not in Config.DAILY_INDICATORS:
        return {"status": "error", "message": f"未知收益率指标代码：{indicator_code}",
                "indicator_code": indicator_code, "count": -1}
    count = upsert_daily_indicator_sql(indicator_code)
    if count == -1:
        return {"status": "error", "message": f"同步失败：{indicator_code}",
                "indicator_code": indicator_code, "count": -1}
    if count == 0:
        return {"status": "no_data", "message": f"无数据可导入：{indicator_code}",
                "indicator_code": indicator_code, "count": 0}
    return {"status": "success", "message": f"同步完成：{indicator_code}，更新 {count} 条",
            "indicator_code": indicator_code, "count": count}


@router.post("/sync/daily-indicators-all")
def sync_daily_indicators_all():
    """全量同步所有美债收益率指标数据。

    遍历 Config.DAILY_INDICATORS 全部指标（当前 6 个，含 2 个信用利差），逐个调用同步函数。
    单指标失败不中断，返回 steps 包含每个指标的结果。

    返回值说明：
    - status: success
    - message: 同步结果描述信息
    - steps: {indicator_code: count, ...} 各指标同步条数字典
    """
    try:
        steps = upsert_all_daily_indicators_sql()
        return {"status": "success", "message": "美债收益率指标全量同步完成", "steps": steps}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# 一键同步（基础数据 + 宏观数据）：十段固定顺序执行，复用 bds_sync_task 轮询进度
# 方案：docs/基础数据并入同步卡片方案_2026-10-22.md
#       docs/宏观同步合并一键顺序执行方案_2026-10-21.md（初版，仅宏观三段）
#
# 与各单段端点（/sync/trade-date、/sync/symbol-info、/sync/history-market-index、
# /sync/economic-indicator-wscn、/sync/daily-indicators-all、/sync/gold-reserves-all）
# 的关系：那些端点**原样保留**（各自列表页仍在用），这里只是把它们内部的
# **单项函数**按固定顺序再串一遍，并逐项写进度。
#
# ⚠️ scope 字符串仍是 "macro_sync"（名字已不准，但不能改）：历史任务 #144/#145/#148
#    都靠它被前端卡片接管，改了历史任务就再也刷不出来。
# ============================================================================

# 固定执行顺序：基础在前（下游依赖）+ 快 → 慢
# 实测耗时（2026-10-22 盘前）：trade_date 0.17s / symbol_info 8.5s / history_market 0.22s
#                             option_market 3 组约 5s（2026-10-26 实测，6 合约）
#                             wscn 约 15s / daily 约 13s / gold 20 国约 5.5min（每国 16.4s）
#
# 🔴 option_info 必须排在 option_market **之前**：行情同步要从字典取「逐合约乘数」
#    与「权威到期日」，当天新挂牌的合约若还没进字典，行情会 MISS 跳过。
# 🔴 underlying_quote / position_quote 必须紧跟 option_market：两步吃的是期权快照
#    更新后的价，且不必等 wscn / gold 这些慢段（gold 20 国约 5.5min）。这两段由
#    irs / bills 实现，经 sync_task_utils 的注册表注入，bds 不反向 import（规则 4.12）。
# 🔴 underlying_hlc 必须排在 underlying_quote **之前**（2026-11-20 新增）：它写的是
#    py_close/y_high/y_low 三个年度基准，而 pv_* 全部由 price 与这三个基准在钩子里算出。
#    先基准后现价，pv_* 才算在新口径上；反过来要等下一次 price 更新才纠偏。
SYNC_STAGE_ORDER = ["trade_date", "symbol_info", "history_market", "option_info",
                    "option_market", "underlying_hlc", "underlying_quote", "position_quote",
                    "wscn", "daily", "gold"]

# 非 bds 域同步段：执行器由 irs / bills 在 router 加载期注册到 bds.sync_task_utils。
# 这三段不报写入行数（unit=symbol / step），前端分段摘要按 unit 显示「N 个标的 / N 步」。
EXTRA_STAGE_KEYS = {"underlying_hlc", "underlying_quote", "position_quote"}

SYNC_STAGE_NAMES = {
    "trade_date": "交易日历",
    "symbol_info": "证券信息",
    "history_market": "历史行情",
    "option_info": "期权合约字典",
    "option_market": "期权行情",
    "underlying_hlc": "标的年度行情（年初至今高低收）",
    "underlying_quote": "标的行情（监测标的价）",
    "position_quote": "持仓行情（bills 四步汇总）",
    "wscn": "经济指标（华尔街见闻）",
    "daily": "美债收益率（FRED）",
    "gold": "黄金储备（IMF）",
}

# 前端勾选分组用：基础数据（证券/行情/日历） vs 宏观数据
SYNC_STAGE_GROUPS = {
    "trade_date": "basic",
    "symbol_info": "basic",
    "history_market": "basic",
    "option_info": "basic",
    "option_market": "basic",
    "underlying_hlc": "basic",
    "underlying_quote": "basic",
    "position_quote": "basic",
    "wscn": "macro",
    "daily": "macro",
    "gold": "macro",
}


def _sync_stage_items(stage: str) -> list:
    """该段的可计数条目 [(key, 显示名)]。

    - trade_date：原子操作（一年只在跨年时真写库），整体 1 项
    - symbol_info：东财 Excel / gm 两条通道各 1 项（与 sync_symbol_info_all 的步骤划分一致）
    - history_market：`industry='A股指数'` ∪ `irs_underlying_monitor`（去重合集），逐标的 1 项
      （清单由 get_macro_history_targets 运行时推导；Config 仅在信息表为空时兜底）
    - option_market：按「品种 × 到期月」逐组（= 一次接口请求），与 /option-market/sync 的分组口径一致；
      清单为空时给一个 `__no_config__` 伪项，让失败明细能说清原因，而不是 0 项静默通过
    - underlying_hlc / underlying_quote / position_quote：整体各 1 项。持仓行情内部是 4 步流水线且
      **必须整段原子**（任一步失败即终止，带病续跑会把错误状态算进汇总表），拆成
      4 个计项会破坏该语义；4 个子步明细由执行器写进 result.stages[].steps。
    - wscn：service 内部按自然月分批（首次全量 141 批起）**不可切分** ⇒ 整体 1 项
    - daily / gold：按配置逐项，与前端 store 列出的条目同源
    """
    if stage == "trade_date":
        return [("trade_date", "交易日历")]
    if stage == "symbol_info":
        return [("excel", "东财Excel"), ("gm", "gm证券信息")]
    if stage == "history_market":
        # 范围 = A股指数 ∪ 监测标的（去重合集），运行时推导、不落配置
        return get_macro_history_targets()
    if stage == "option_info":
        # 整批刷新只算 1 项：25,910 行是一次 HTTP + 一批 UPSERT，拆成「按品种」计项
        # 只会让进度条显得很长而实际没有可并行的东西。
        return [("all", "全量刷新合约字典")]
    if stage == "option_market":
        groups = option_market.build_sync_plan()["groups"]
        if not groups:
            return [("__no_config__", "未配置合约")]
        return [
            (f"{g['option_name']}|{g['end_month']}", f"{g['option_name']}/{g['end_month'] or 'ALL'}")
            for g in groups
        ]
    if stage == "underlying_hlc":
        # 整批一次 gm history 请求 + 一批 UPSERT，拆项只会让进度条变长
        return [("all", "刷新年初至今高低收")]
    if stage == "underlying_quote":
        return [("all", "刷新监测标的价")]
    if stage == "position_quote":
        return [("all", "实时估值→清零→账户→标的汇总")]
    if stage == "wscn":
        return [("wscn", "全部指标")]
    if stage == "daily":
        return [(code, info.get("short_name") or code) for code, info in Config.DAILY_INDICATORS.items()]
    if stage == "gold":
        return [(code, info.get("country_name") or code) for code, info in Config.GOLD_RESERVE_COUNTRIES.items()]
    raise ValueError(f"未知同步段: {stage}")


def _run_sync_item(stage: str, key: str) -> int:
    """执行单项，返回条数（-1=失败）。

    各 service 单项函数内部已 try/except（宏观三个返回 -1，history_market 由
    sync_history_market 的 status 映射成 0/-1/行数）；这里再兜一层：任何意外异常
    都只算该项失败，不得中断整段或整个任务。

    ⚠️ symbol_info 刻意**不走** sync_symbol_info_all()：它的语义是「任一通道失败即抛」，
    放进一键任务会把东财已写入的五千余条一起算失败。这里两条通道各自计项、各自兜异常。
    """
    try:
        if stage == "trade_date":
            return insert_trade_date_em_sql()
        if stage == "symbol_info":
            if key == "excel":
                return upsert_symbol_info_excel_sql()
            return upsert_symbol_info_gm_sql()
        if stage == "history_market":
            # 段内标的统一走单标的端点同一实现：个股后复权 / 指数不复权由证券信息表判定，
            # 并复用 SKIP_SYMBOL_REASONS 与「已追平目标交易日不调 gm」的跳过逻辑。
            # status → count：success=行数 / no_data|skipped=0 / error=-1（写 errors 明细）
            res = sync_history_market(key)
            status = res.get("status")
            if status == "success":
                return int(res.get("count") or 0)
            if status in ("no_data", "skipped"):
                if status == "skipped":
                    print(f"[sync] history_market/{key} 按规则跳过：{res.get('reason', '')}")
                return 0
            return -1
        if stage == "option_info":
            # 返回「本次解析并写入的行数」；桶水位（哨兵跳过、撞码）写进服务的 log
            st = option_info.fetch_and_store()
            return int(st.get("parsed_rows", 0))
        if stage == "option_market":
            if key == "__no_config__":
                return -1
            option_name, _, end_month = key.partition("|")
            return option_market.sync_one_group(option_name, end_month)
        if stage == "wscn":
            return upsert_economic_indicator_from_wscn_sql()
        if stage == "daily":
            return upsert_daily_indicator_sql(key)
        if stage == "gold":
            return upsert_gold_reserve_sql(key)
        if stage in EXTRA_STAGE_KEYS:
            # 执行器由 irs / bills 注入；未注册必须显式失败，否则「勾了却没跑」无法发现
            runner = get_stage_runner(stage)
            if runner is None:
                raise RuntimeError(
                    f"执行器未注册：{stage}（irs / bills router 未被加载？禁止静默跳过）"
                )
            return runner()
        return -1
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        print(f"[sync] {stage}/{key} 异常: {msg}")
        # 跨模块段把具体异常回传给任务线程，让 errors 明细能定位，而不是通用「取数失败」
        if stage in EXTRA_STAGE_KEYS:
            set_stage_runtime(stage, error=msg)
        return -1


def _run_sync_thread(task_id: int, stages: list):
    """后台线程：按 stages 固定顺序逐项执行，每完成一项写一次进度。

    与 HTTP 请求完全隔离（自建 SessionLocal）；进度更新另开短 session 并每项 commit，
    既避免长事务，也刷新 update_time 防止 5 分钟僵尸清理把长任务误标 failed。
    """
    db = SessionLocal()
    task = db.query(BdsSyncTask).get(task_id)
    errors = []
    try:
        task.status = "running"
        task.start_time = datetime.now()
        db.commit()

        stop_event = _stop_events.get(task_id)
        plan = [(s, _sync_stage_items(s)) for s in stages]
        total = sum(len(items) for _, items in plan)

        # 每段的统计包：result.stages 直接给前端渲染段摘要表
        stats = {}
        for s, items in plan:
            stats[s] = {"key": s, "name": SYNC_STAGE_NAMES[s], "group": SYNC_STAGE_GROUPS[s],
                        "total": len(items), "done": 0, "ok": 0, "no_data": 0, "error": 0, "rows": 0}
            if s in EXTRA_STAGE_KEYS:
                # 跨模块段不报写入行数：年度行情 / 标的行情报「更新标的数」，持仓行情报「完成步数」。
                # 前端「条数合计」列按 unit 换算成「N 个标的 / N 步」，避免口径失真。
                stats[s]["unit"] = "step" if s == "position_quote" else "symbol"

        done = ok = no_data = err = 0

        def flush(current_stage):
            s = SessionLocal()
            try:
                t = s.query(BdsSyncTask).get(task_id)
                t.done_count = done
                t.success_count = ok
                t.no_data_count = no_data
                t.error_count = err
                t.progress = round(done / total * 100, 2) if total else 100
                t.result = {"stages": [stats[k] for k in stages], "stage": current_stage}
                s.commit()
            finally:
                s.close()

        flush(stages[0])

        for stage, items in plan:
            if stop_event and stop_event.is_set():
                break
            for key, _name in items:
                if stop_event and stop_event.is_set():
                    break
                count = _run_sync_item(stage, key)
                # 跨模块段回传的子步明细 / 异常原因：每项完成后取走，避免污染下一项
                runtime = pop_stage_runtime(stage) if stage in EXTRA_STAGE_KEYS else {}
                done += 1
                st = stats[stage]
                st["done"] += 1
                if runtime.get("steps"):
                    st["steps"] = runtime["steps"]
                if count > 0:
                    ok += 1
                    st["ok"] += 1
                    st["rows"] += count
                elif count == 0:
                    no_data += 1
                    st["no_data"] += 1
                else:
                    err += 1
                    st["error"] += 1
                    # option_market 伪项 / 跨模块执行器异常各给明确原因，别只写通用「取数失败」
                    if key == "__no_config__":
                        msg = "期权同步清单为空，请先在「期权同步清单」里配置要同步的合约"
                    elif runtime.get("error"):
                        msg = runtime["error"]
                    else:
                        msg = "取数失败（count=-1，详见后端日志）"
                    errors.append({
                        "symbol": key,
                        "table": SYNC_STAGE_NAMES[stage],
                        "message": msg,
                    })
                print(f"[sync #{task_id}] {stage}/{key} -> {count} ({done}/{total})")
                flush(stage)

        stopped = bool(stop_event and stop_event.is_set())
        task.status = "stopped" if stopped else ("failed" if err else "done")
        task.done_count = done
        task.success_count = ok
        task.no_data_count = no_data
        task.error_count = err
        task.progress = round(done / total * 100, 2) if total else 100
        task.errors = errors or None
        task.result = {"stages": [stats[k] for k in stages], "stage": None, "stopped": stopped}
        task.end_time = datetime.now()
        db.commit()
        print(f"[sync #{task_id}] {task.status}: {done}/{total} 成功={ok} 无数据={no_data} 失败={err}")
    except Exception as e:
        errors.append({"symbol": "", "table": "", "message": f"线程异常: {type(e).__name__}: {e}"})
        task.status = "failed"
        task.errors = errors
        task.end_time = datetime.now()
        db.commit()
        print(f"[sync #{task_id}] 失败: {e}")
    finally:
        # 本次涉及的列表页计数缓存：宏观 stage 名多数直接就是 STAT_TABLES 的 key，
        # 未登记的段（symbol_info）由 refresh_table_stat 静默跳过；
        # history_market 同名会被顺带刷新（该段确实写这张表）。
        # option_market 是唯一别名：STAT_TABLES 的 key 沿用独立期权线程任务 tables 的
        # option-market，这里映射一次，保证宏观卡片跑期权行情段后计数也刷新。
        # best-effort：失败不影响已定型的任务终态，写法对齐批量同步收尾 §7 与期权行情线程。
        try:
            stat_targets = ["option-market" if s == "option_market" else s for s in stages]
            refreshed = refresh_table_stat(db, targets=stat_targets)
            if refreshed:
                print(f'[sync #{task_id}] 已重算总数缓存: {refreshed}')
        except Exception as e:  # noqa: BLE001
            db.rollback()
            print(f'[sync #{task_id}] 重算总数缓存失败（不影响任务）: {type(e).__name__}: {e}')
        _stop_events.pop(task_id, None)
        db.close()


@router.post("/sync/macro", response_model=BdsSyncTaskOut)
def sync_macro(req: MacroSyncRequest):
    """一键同步（后台线程异步执行，返回 task 供轮询进度）。

    请求体：`{"stages": ["symbol_info", "history_market", "wscn", "daily"]}`，只跑传入的段。
    **执行顺序固定**（不按入参数组顺序）：trade_date → symbol_info → history_market →
    option_info → option_market → underlying_hlc → underlying_quote → position_quote →
    wscn → daily → gold。
    基础数据是下游依赖排在前面；三段行情链紧跟 option_market 吃新快照（年度基准先于现价，
    否则 pv_* 会算在旧基准上）；整体快 → 慢，中途停止的代价最小。后三段由 irs / bills
    注入执行器（见 sync_task_utils 注册表）。

    进度：`total_count` = 各段条目数之和（trade_date 1 + symbol_info 2 + history_market
    「A股指数 ∪ 监测标的」每标的 1 + option_info 1 + option_market 按品种×到期月逐组 +
    underlying_hlc 1 + underlying_quote 1 + position_quote 1 + wscn 1 + daily 每指标 1 +
    gold 每国 1），每完成一项 `done_count` +1。
    `result.stages` 存各段 total/done/ok/no_data/error/rows（含 group 供前端分组）；
    三段行情链额外带 `unit`（symbol=更新标的数 / step=完成步数）与 `steps` 子步明细，
    前端「条数合计」列据此换算，不与「写入行数」混用。
    `result.stage` 存当前段 —— wscn 首轮全量时进度条会停在该段，靠它显示"正在跑哪一段"。

    计数口径：`count>0`→success / `count==0`→no_data / `count==-1`→error（同时写 errors 明细）。
    跨模块段的异常原因会写进 errors.message，不再是通用「取数失败」。

    停止：`POST /bds/stop/batch-sync?task_id=<id>`，项间生效（当前项是 HTTP 请求，最坏再等一国约 16s）。
    ⚠️ 与 /run/batch-sync、/sync/index-constituent 共用 bds_sync_task ⇒ **全局互斥**（有 running 则 409）。
    """
    db = next(get_db())
    try:
        # 清理僵尸任务 + 互斥检查（与批量同步/成分股同步同一口径）
        _cleanup_zombies(db, minutes=5)
        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409, detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        # 建任务（stages 校验在 _create_macro_sync_task 内）
        task = _create_macro_sync_task(db, req.stages or [])

        # 注册停止信号（复用 /stop/batch-sync）
        _stop_events[task.id] = threading.Event()
        threading.Thread(target=_run_sync_thread, args=(task.id, task.tables), daemon=True).start()
        return task
    finally:
        db.close()


def _create_macro_sync_task(db: Session, stages: list) -> BdsSyncTask:
    """校验 stages + 建一键同步任务行（POST /bds/sync/macro 与串联同步链复用）。

    校验失败抛 HTTPException；互斥检查由调用方负责（链线程内联调用时全局锁本就只被链持有）。
    """
    picked = set(stages)
    unknown = picked - set(SYNC_STAGE_ORDER)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"非法 stages: {sorted(unknown)}（应为 {SYNC_STAGE_ORDER} 的子集）",
        )
    # 固定顺序，忽略入参数组顺序
    ordered = [s for s in SYNC_STAGE_ORDER if s in picked]
    if not ordered:
        raise HTTPException(status_code=400, detail="stages 不能为空（至少选一段）")

    total = sum(len(_sync_stage_items(s)) for s in ordered)
    task = BdsSyncTask(
        scope="macro_sync",
        scope_params={"stages": ordered},
        tables=ordered,
        mark_synced=0,
        trading_status="trading",
        max_symbols=0,
        status="pending",
        total_count=total,
        done_count=0,
        success_count=0,
        no_data_count=0,
        error_count=0,
        progress=0,
        errors=None,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task



# ============================================================================
# 批量同步：后台线程异步执行，进度实时写 bds_sync_task 表
# ============================================================================

def _run_batch_sync_thread(task_id: int, req: BatchSyncRequest):
    """后台线程：执行批量同步并实时写进度到 DB。

    与 HTTP 调用完全隔离：本线程内部创建独立 SessionLocal，
    不复用请求的 db 依赖。异常时将 task 状态置为 failed 并记录错误。
    """
    db = SessionLocal()
    task = db.query(BdsSyncTask).get(task_id)
    tables = req.tables or TABLES
    errors = []

    try:
        # 1. 解析 symbol 列表
        syms = resolve_symbols(
            req.scope,
            explicit=req.symbols,
            industry=req.industry,
            index_code=req.index_codes,  # 多选清单；resolve_symbols 兼容 str / list，list 时取成分合集
            max_symbols=req.max_symbols,
            exclude_synced_since=req.exclude_synced_since,
            trading_status=req.trading_status,
        )

        tasks = [(s, t) for s in syms for t in tables]
        total_count = len(tasks)
        print(f'[batch-sync #{task_id}] 任务总数 {total_count} (symbols={len(syms)}, tables={len(tables)})')

        # 2. 更新 task 状态为 running
        task.status = "running"
        task.total_count = total_count
        task.start_time = date.today()  # DB 列是 DateTime，但这里只需要日期精度
        db.commit()

        # 3. 定义进度回调
        def on_progress(symbol, table, status, done_count, total, message=''):
            # 每次回调都开独立 session，避免长事务
            s = SessionLocal()
            try:
                t = s.query(BdsSyncTask).get(task_id)
                t.done_count = done_count
                if status == "success":
                    t.success_count += 1
                elif status in ("no_data", "skipped"):
                    # skipped = 按规则确定性不处理（类型无法判定 / 上市日为空 / 明确跳过清单），
                    # 不是失败：计入 no_data 计数，原因在收尾统一写入 errors
                    t.no_data_count += 1
                else:
                    t.error_count += 1
                    t.errors = (t.errors or []) + [{"symbol": symbol, "table": table, "message": ""}]
                t.progress = round(done_count / total_count * 100, 2) if total_count else 100
                s.commit()
            finally:
                s.close()

        # 4. 执行同步（复用 sync_runner，限速 + 重试 + 连续失败退避 + 当日标记 全在 run_tasks 内）
        stop_event = _stop_events.get(task_id)
        results = run_tasks(
            tasks,
            mark_synced_when_done=req.mark_synced,
            on_progress=on_progress,
            stop_event=stop_event,
            # 跳过报告期校验：财务四张表不再比对 latest_rpt_date，强制调 gm 接口
            force_fund=req.skip_latest_rpt_check,
        )

        # 5. 收集失败明细（error + fatal 都收）
        #    终态只看 fatal_escalated：零星 fatal 属「疑似断连但未熔断」，归入 done + errors，
        #    对应动作是「只补失败项」；只有连续 N 笔触发的熔断才是 failed（修终端整体重跑）。
        fatal_hit = False
        for r in results:
            if r["status"] == "fatal":
                if r.get("fatal_escalated"):
                    fatal_hit = True
                    errors.append({"symbol": r["symbol"], "table": r["table"],
                                   "message": f"[致命] gm 终端不可用，已熔断中止：{r.get('message', '')}"})
                else:
                    errors.append({"symbol": r["symbol"], "table": r["table"],
                                   "message": f"[gm 异常] 疑似终端断连，未达熔断阈值：{r.get('message', '')}"})
            elif r["status"] == "error":
                errors.append({"symbol": r["symbol"], "table": r["table"], "message": r.get("message", "")})
            elif r["status"] == "skipped":
                # 跳过原因入库（用户要求）：与失败明细同表存放，[跳过] 前缀区分；
                # 不计入 error_count，任务终态也不因它变 failed。
                errors.append({"symbol": r["symbol"], "table": r["table"],
                               "message": f"[跳过] {r.get('message') or r.get('reason') or ''}"})

        # 6. 结束终态判断（优先级：gm 断连 > 用户停止 > 正常完成）
        if fatal_hit:
            task.status = "failed"
        elif stop_event is not None and stop_event.is_set():
            task.status = "stopped"
        else:
            task.status = "done"
        task.errors = errors or None
        task.end_time = date.today()
        db.commit()
        print(f'[batch-sync #{task_id}] {task.status}：success={task.success_count}, no_data={task.no_data_count}, error={task.error_count}')

        # 7. 重算列表页总数缓存（bds_table_stat）：best-effort，失败不影响已成型的任务终态。
        #    只重算本次批量同步覆盖到的表（两张 6M 日频表各 5~8s，跑批内可忽略）。
        #    放在终态 commit 之后，前端轮询不会被这段耗时拖住。
        try:
            refreshed = refresh_table_stat(db, targets=tables)
            if refreshed:
                print(f'[batch-sync #{task_id}] 已重算总数缓存: {refreshed}')
        except Exception as e:
            db.rollback()
            print(f'[batch-sync #{task_id}] 重算总数缓存失败（不影响任务）: {type(e).__name__}: {e}')

    except Exception as e:
        # 兜底：线程异常也要把 task 状态置为 failed
        errors.append({"symbol": "", "table": "", "message": f"线程异常: {type(e).__name__}: {e}"})
        task.status = "failed"
        task.errors = errors
        task.end_time = date.today()
        db.commit()
        print(f'[batch-sync #{task_id}] 失败: {e}')
    finally:
        # 清理停止信号，避免内存泄漏
        _stop_events.pop(task_id, None)


# ============================================================================
# 指数成分股同步 / 历史回填：后台线程异步执行，进度实时写 bds_sync_task 表
# ============================================================================

def _run_constituent_thread(task_id: int, index_codes: list, start_date):
    """后台线程：执行指数成分股同步/回填并实时写进度到 DB。

    与 HTTP 调用完全隔离：线程内部自建 SessionLocal，不复用请求 db。
    复用 bds_sync_task 与 _stop_events ⇒ 与批量同步全局互斥。
    """
    db = SessionLocal()
    task = db.query(BdsSyncTask).get(task_id)
    errors = []

    try:
        task.status = "running"
        task.start_time = datetime.now()
        db.commit()

        # 进度回调：每次开独立 session，避免长事务；每轮 commit 刷新 update_time，
        # 防止 5 分钟僵尸清理把仍在跑的长任务误标为 failed
        def on_progress(index_code, trade_date, done_count, total, counts):
            s = SessionLocal()
            try:
                t = s.query(BdsSyncTask).get(task_id)
                t.done_count = done_count
                t.progress = round(done_count / total * 100, 2) if total else 100
                # 计数必须逐日实时落库：全量回填要跑一两个小时，若只在结束时写，
                # 前端看到的会是「已完成 N 天」而 saved/skipped/失败 全是 0，像卡死。
                t.success_count = counts.get("saved", 0)
                t.skipped_count = counts.get("skipped", 0)
                t.dirty_count = counts.get("dirty", 0)
                t.no_data_count = counts.get("no_data", 0)
                t.error_count = counts.get("failed", 0)
                s.commit()
            finally:
                s.close()

        stop_event = _stop_events.get(task_id)
        counters = upsert_index_constituent_sql(
            index_codes,
            start_date=start_date,
            on_progress=on_progress,
            stop_event=stop_event,
        )

        # 计数映射：saved=留存快照数（success）、skipped=名单未变/已存跳过、
        # dirty=被拒存的伪快照日、no_data=gm 空返回、failed=失败、aborted=提前中止的指数个数
        task.success_count = sum(c.get("saved", 0) for c in counters.values())
        task.skipped_count = sum(c.get("skipped", 0) for c in counters.values())
        task.dirty_count = sum(c.get("dirty", 0) for c in counters.values())
        task.no_data_count = sum(c.get("no_data", 0) for c in counters.values())
        task.error_count = sum(c.get("failed", 0) for c in counters.values())
        task.aborted_count = sum(1 for c in counters.values() if c.get("aborted"))
        gm_fatal_hit = False
        for code, c in counters.items():
            if c.get("gm_fatal"):
                gm_fatal_hit = True
                errors.append({
                    "symbol": code,
                    "table": "index-constituent",
                    "message": "[致命] gm 终端不可用，回填已中止",
                })
            elif c.get("aborted"):
                errors.append({
                    "symbol": code,
                    "table": "index-constituent",
                    "message": "提前中止（被停止，或连续调用失败超限）",
                })
            # 历史补录改动了成分 ⇒ 该区间的指数估值必须重算，必须显式提示（不能靠记性）
            if c.get("reval_from"):
                errors.append({
                    "symbol": code,
                    "table": "index-valuation",
                    "message": (f"历史成分已变更（{c['reval_from']} ~ {c['reval_to']}，"
                                f"新增 {c.get('saved', 0)} 个快照），需重算该区间的指数估值"
                                f"（批量同步页 →「指数估值重算」卡片，起止日期填该区间）"),
                })

        # 终态：gm 断连 > 用户停止 > 全部 error 无 success > 正常完成
        if gm_fatal_hit:
            task.status = "failed"
        elif stop_event is not None and stop_event.is_set():
            task.status = "stopped"
        elif task.error_count and not task.success_count:
            task.status = "failed"
        else:
            task.status = "done"
        task.errors = errors or None
        task.end_time = datetime.now()
        db.commit()
        print(f'[index-constituent #{task_id}] {task.status}：saved={task.success_count}, '
              f'skipped={task.skipped_count}, dirty={task.dirty_count}, '
              f'no_data={task.no_data_count}, failed={task.error_count}, '
              f'aborted={task.aborted_count}')

    except Exception as e:
        # 兜底：线程异常也要把 task 状态置为 failed
        errors.append({"symbol": "", "table": "index-constituent",
                       "message": f"线程异常: {type(e).__name__}: {e}"})
        task.status = "failed"
        task.errors = errors
        task.end_time = datetime.now()
        db.commit()
        print(f'[index-constituent #{task_id}] 失败: {e}')
    finally:
        # 指数成分已登记 bds_table_stat：无论成功/失败/停止都要刷新（失败也可能已写入部分行）。
        # best-effort：缓存失败不影响已定型的任务终态，写法对齐批量同步收尾 §7。
        try:
            refreshed = refresh_table_stat(db, targets=["index-constituent"])
            if refreshed:
                print(f'[index-constituent #{task_id}] 已重算总数缓存: {refreshed}')
        except Exception as e:  # noqa: BLE001
            db.rollback()
            print(f'[index-constituent #{task_id}] 重算总数缓存失败（不影响任务）: {type(e).__name__}: {e}')
        _stop_events.pop(task_id, None)
        db.close()


def _run_index_fund_agg_thread(task_id: int, index_codes: list, start_date=None):
    """后台线程：逐指数聚合三大报表并实时写进度（与 _run_constituent_thread 同构）。

    与 HTTP 调用完全隔离：线程内部自建 SessionLocal，不复用请求 db。
    复用 bds_sync_task 与 _stop_events ⇒ 与批量同步全局互斥。

    计数口径：success_count=落库聚合行数（含覆盖旧行）；no_data_count=整指数
    无产出（无成分快照 / 全部报告期被跳过）的指数个数；error_count=异常指数个数。
    跳过原因（无成分快照 / 报告期早于首份快照）一律写入 errors 列表。
    start_date（可选）：重算起点，仅聚合该日及之后的报告期，更早报告期不重算不覆盖。
    """
    db = SessionLocal()
    task = db.query(BdsSyncTask).get(task_id)
    errors = []

    try:
        task.status = "running"
        task.start_time = datetime.now()
        db.commit()

        stop_event = _stop_events.get(task_id)
        counts = {"success": 0, "no_data": 0, "error": 0}
        total = len(index_codes)

        def on_progress(done_count):
            """逐指数实时落进度：每次开独立 session，避免长事务；commit 刷新
            update_time，防止 5 分钟僵尸清理把仍在跑的长任务误标为 failed。"""
            s = SessionLocal()
            try:
                t = s.query(BdsSyncTask).get(task_id)
                t.done_count = done_count
                t.success_count = counts["success"]
                t.no_data_count = counts["no_data"]
                t.error_count = counts["error"]
                t.progress = round(done_count / total * 100, 2) if total else 100
                s.commit()
            finally:
                s.close()

        done = 0
        for code in index_codes:
            if stop_event is not None and stop_event.is_set():
                break
            steps, agg_errors = aggregate_index_fund([code], start_date=start_date)
            done += 1
            rows = steps.get(code, 0)
            msg = agg_errors.get(code)
            if rows < 0:
                counts["error"] += 1
                errors.append({"symbol": code, "table": "index-fund-agg",
                               "message": msg or "聚合失败"})
            elif rows == 0:
                # 无成分快照 / 全部报告期早于首份快照 ⇒ no_data 类型，原因入 errors
                counts["no_data"] += 1
                if msg:
                    errors.append({"symbol": code, "table": "index-fund-agg", "message": msg})
            else:
                counts["success"] += rows
                if msg:
                    # 部分报告期被跳过等原因照实记录，不影响该指数的成功计数
                    errors.append({"symbol": code, "table": "index-fund-agg", "message": msg})
            on_progress(done)

        # 终态：用户停止 > 全部指数失败 > 正常完成
        if stop_event is not None and stop_event.is_set():
            task.status = "stopped"
        elif counts["error"] and not counts["success"]:
            task.status = "failed"
        else:
            task.status = "done"
        task.done_count = done
        task.success_count = counts["success"]
        task.no_data_count = counts["no_data"]
        task.error_count = counts["error"]
        task.progress = round(done / total * 100, 2) if total else 100
        task.errors = errors or None
        task.end_time = datetime.now()
        db.commit()
        print(f'[index-fund-agg #{task_id}] {task.status}：rows={task.success_count}, '
              f'no_data={task.no_data_count}, failed={task.error_count}')

    except Exception as e:
        # 兜底：线程异常也要把 task 状态置为 failed
        errors.append({"symbol": "", "table": "index-fund-agg",
                       "message": f"线程异常: {type(e).__name__}: {e}"})
        task.status = "failed"
        task.errors = errors
        task.end_time = datetime.now()
        db.commit()
        print(f'[index-fund-agg #{task_id}] 失败: {e}')
    finally:
        # 三张财务表均已登记 bds_table_stat：无论成功/失败/停止都要刷新（失败也可能已写入部分行）。
        # best-effort：缓存失败不影响已定型的任务终态，写法对齐 _run_constituent_thread 收尾。
        try:
            refreshed = refresh_table_stat(
                db, targets=["fund-balance", "fund-income", "fund-cashflow"])
            if refreshed:
                print(f'[index-fund-agg #{task_id}] 已重算总数缓存: {refreshed}')
        except Exception as e:  # noqa: BLE001
            db.rollback()
            print(f'[index-fund-agg #{task_id}] 重算总数缓存失败（不影响任务）: {type(e).__name__}: {e}')
        _stop_events.pop(task_id, None)
        db.close()


def _run_valuation_thread(task_id: int, plan: dict, start_date=None,
                          end_date=None, with_median: bool = True):
    """后台线程：逐指数重算指数估值，实时写进度，结束时把审计结果写进 task.result。

    与 `_run_constituent_thread` 同构：自建 SessionLocal、复用 `_stop_events`、
    每轮 commit 刷新 `update_time`（防 5 分钟僵尸清理把长任务误判为 failed）。

    **为什么逐指数调用而不是一次传全部 codes**：每个指数要用自己的增量起点
    （`plan["per_index"][code]["start_date"]`）—— 否则落后的指数补不上中间的洞
    （见 `index_valuation.resolve_incremental_start`）。

    计数口径：`done_count` = 已完成快照区间数；`success_count` = 已算交易日数
    （= upsert 行数，**含覆盖旧行**，不等于"新增行数"）。
    覆盖率被门禁拦下**不算失败**，写进 `result.gated` 由前端标黄。
    """
    db = SessionLocal()
    task = db.query(BdsSyncTask).get(task_id)
    errors = []
    per_index, gated, aborted_codes = {}, {}, []
    acc = {"done": 0, "rows": 0}
    total_ranges = int(plan.get("total_ranges") or 0)

    try:
        task.status = "running"
        task.start_time = datetime.now()
        db.commit()

        def on_stats(code, snap, rows_this, done_this, total_this):
            """每个快照区间算完调一次；跨指数累加靠 acc（已完结指数的基数）。"""
            s = SessionLocal()
            try:
                t = s.query(BdsSyncTask).get(task_id)
                d = acc["done"] + done_this
                t.done_count = d
                t.success_count = acc["rows"] + rows_this
                t.progress = round(d / total_ranges * 100, 2) if total_ranges else 100
                s.commit()
            finally:
                s.close()

        stop_event = _stop_events.get(task_id)

        for item in plan["per_index"]:
            code = item["code"]
            if stop_event is not None and stop_event.is_set():
                # 停止后剩余指数**从未开始**：标 skipped 而不是 aborted。
                # 否则「中止指数 5」会让人以为 5 个都跑了一半（实际只有 1 个被打断）。
                per_index[code] = {"rows": 0, "ranges": 0, "aborted": False, "skipped": True,
                                   "gated": [], "start_date": item.get("start_date")}
                continue

            # 起点一律取 plan 的结果（它已按「两端都空/只传起点/只传终点/都传」分好流），
            # 这里再判一次 start_date 会与 plan 分叉
            this_start = (date.fromisoformat(item["start_date"])
                          if item.get("start_date") else None)
            try:
                res = index_valuation.backfill_index_valuation(
                    [code], start_date=this_start, end_date=end_date,
                    with_median=with_median, stop_event=stop_event, on_stats=on_stats)
                r = res.get(code) or {}
            except Exception as ex:      # 单指数失败不拖垮其余指数
                logger.exception("指数估值重算失败 %s", code)
                errors.append({"symbol": code, "table": "index-valuation",
                               "message": f"{type(ex).__name__}: {ex}"})
                per_index[code] = {"rows": 0, "ranges": 0, "aborted": False, "gated": [],
                                   "start_date": item.get("start_date"), "error": str(ex)}
                continue

            if r.get("gated"):
                gated[code] = r["gated"]
            if r.get("aborted"):
                aborted_codes.append(code)
                errors.append({"symbol": code, "table": "index-valuation",
                               "message": "提前中止（被停止）"})
            per_index[code] = {
                "rows": r.get("rows", 0),
                "ranges": r.get("ranges", 0),
                "aborted": bool(r.get("aborted")),
                "gated": r.get("gated") or [],
                "start_date": this_start.isoformat() if this_start else None,
                "audit": r.get("audit"),
            }
            acc["done"] += r.get("ranges", 0)
            acc["rows"] += r.get("rows", 0)

        # 终态：用户停止 > 全无产出且有失败 > 正常完成
        stopped = stop_event is not None and stop_event.is_set()
        if stopped:
            task.status = "stopped"
        elif errors and acc["rows"] == 0:
            task.status = "failed"
        else:
            task.status = "done"

        task.done_count = acc["done"]
        task.success_count = acc["rows"]
        task.progress = round(acc["done"] / total_ranges * 100, 2) if total_ranges else 100
        task.aborted_count = len(aborted_codes)
        task.error_count = len(errors)
        gated_total = sum(len(v) for v in gated.values())
        task.no_data_count = gated_total       # 复用该列：覆盖率不足而未出数的交易日数
        task.errors = errors or None
        # 结构化结果：审计（每指数 compared/changed/max_pct/samples）、门禁明细、落后指数
        task.result = {
            "per_index": per_index,
            "gated": gated,
            "gated_total": gated_total,
            "lagging": plan.get("lagging") or {},
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "latest_trade_date": plan.get("latest_trade_date"),
            "used_calendar": plan.get("used_calendar"),
            "total_ranges": total_ranges,
            "rows_total": acc["rows"],
        }
        task.end_time = datetime.now()
        db.commit()
        print(f'[index-valuation #{task_id}] {task.status}：区间 {acc["done"]}/{total_ranges}, '
              f'已算 {acc["rows"]} 天, 门禁 {gated_total}, 中止 {len(aborted_codes)}, '
              f'失败 {len(errors)}')

    except Exception as e:
        # 兜底：线程异常也要把 task 状态置为 failed
        errors.append({"symbol": "", "table": "index-valuation",
                       "message": f"线程异常: {type(e).__name__}: {e}"})
        task.status = "failed"
        task.errors = errors
        task.end_time = datetime.now()
        db.commit()
        print(f'[index-valuation #{task_id}] 失败: {e}')
    finally:
        # 指数估值已登记 bds_table_stat：重算会改写行数，收尾必须刷新，否则 24h 后
        # /index-valuations/paged 的 total 会回落 information_schema 估算并显示「≈」。
        # best-effort：缓存失败不影响已定型的任务终态，写法对齐批量同步收尾 §7。
        try:
            refreshed = refresh_table_stat(db, targets=["index-valuation"])
            if refreshed:
                print(f'[index-valuation #{task_id}] 已重算总数缓存: {refreshed}')
        except Exception as e:  # noqa: BLE001
            db.rollback()
            print(f'[index-valuation #{task_id}] 重算总数缓存失败（不影响任务）: {type(e).__name__}: {e}')
        _stop_events.pop(task_id, None)
        db.close()


@router.post("/run/batch-sync", response_model=BdsSyncTaskOut)
def run_batch_sync(req: BatchSyncRequest):
    """启动批量同步任务（后台线程异步执行）。

    启动前检查是否已有 status='running' 的任务：有则返回 409，防止重复启动。
    立即返回 task 对象（status=pending），前端可轮询 GET /sync-tasks/{id} 查看进度。
    """
    db = next(get_db())  # 获取请求 session（用于查 + 建 task，线程内另起 session）
    try:
        # 清理僵尸任务（running 超 5 分钟未更新 = 后端崩溃残留）
        _cleanup_zombies(db, minutes=5)

        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409, detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        # scope 参数校验 + 建任务（串联同步链复用同一辅助函数）
        task = _create_batch_sync_task(db, req)

        # 注册停止信号（后台线程从 _stop_events[task.id] 取；/stop/batch-sync 端点 set）
        _stop_events[task.id] = threading.Event()

        # 启动后台线程（daemon=True：进程退出时自动终止）
        t = threading.Thread(target=_run_batch_sync_thread, args=(task.id, req), daemon=True)
        t.start()

        return task

    finally:
        db.close()


def _create_batch_sync_task(db: Session, req: BatchSyncRequest) -> BdsSyncTask:
    """批量同步 scope 校验 + 建任务行（POST /bds/run/batch-sync 与串联同步链复用）。

    校验失败抛 HTTPException；互斥检查由调用方负责（链线程内联调用时全局锁本就只被链持有）。
    """
    # scope 参数校验
    if req.scope not in ("all", "index", "industry", "explicit", "watch"):
        raise HTTPException(status_code=400, detail=f"非法 scope: {req.scope}")
    if req.scope == "index":
        # 指数多选：index_codes 为准，index_code 单值写法兼容折成列表；
        # 归一化后写回 req.index_codes ⇒ 后台线程只认这一个字段（不再读 index_code）
        codes = [c.strip() for c in (req.index_codes or []) if c and c.strip()]
        if not codes and req.index_code and req.index_code.strip():
            codes = [req.index_code.strip()]
        seen, uniq = set(), []
        for c in codes:
            if c not in seen:
                seen.add(c)
                uniq.append(c)
        if not uniq:
            raise HTTPException(status_code=400, detail="scope=index 时 index_codes 必填（至少选一个指数）")
        req.index_codes = uniq
    if req.scope == "industry" and not req.industry:
        raise HTTPException(status_code=400, detail="scope=industry 时 industry 必填")
    if req.scope == "explicit" and not req.symbols:
        raise HTTPException(status_code=400, detail="scope=explicit 时 symbols 必填")
    if req.scope == "watch" and not req.symbols:
        # 旧「监测标的」档（前端选项 2026-11-15 取消），仅为 API / 历史任务兼容保留
        raise HTTPException(
            status_code=400,
            detail="scope=watch 时 symbols 必填（旧档，前端选项已取消）",
        )
    # 退市口径校验（schema 未加 pattern ⇒ 由这里统一返 400，与 scope 的校验方式保持一致）
    if req.trading_status not in ("trading", "delisted", "all"):
        raise HTTPException(
            status_code=400,
            detail=f"非法 trading_status: {req.trading_status}（应为 trading/delisted/all）",
        )

    # 组装 scope_params
    scope_params = {}
    if req.scope == "index":
        # 多选：存清单而不是单值（前端「运行中回填」按 index_codes 还原勾选）
        scope_params["index_codes"] = req.index_codes
    elif req.scope == "industry":
        scope_params["industry_name"] = req.industry
    elif req.scope == "explicit":
        scope_params["symbols"] = req.symbols
    elif req.scope == "watch":
        # 旧档兼容：清单仍由调用方显式提交（宏观卡片已改为后端自行读监测表）
        scope_params["symbols"] = req.symbols
        scope_params["source"] = "irs.underlying-monitors"
    # 行为参数存进 JSON 而不是新增表列：历史任务缺该键 ⇒ 一律按 False（不跳过）解读，
    # 无需 DDL、无需回填历史行；前端「运行中回填」也从这里还原开关状态
    scope_params["skip_latest_rpt_check"] = bool(req.skip_latest_rpt_check)

    task = BdsSyncTask(
        scope=req.scope,
        scope_params=scope_params,
        tables=req.tables or TABLES,
        mark_synced=1 if req.mark_synced else 0,
        exclude_synced_since=req.exclude_synced_since,
        trading_status=req.trading_status,
        max_symbols=req.max_symbols,
        status="pending",
        total_count=0,
        done_count=0,
        success_count=0,
        no_data_count=0,
        error_count=0,
        progress=0,
        errors=None,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@router.get("/sync-tasks", response_model=List[BdsSyncTaskOut])
def list_sync_tasks(limit: int = Query(10, ge=1, le=100), db: Session = Depends(get_db)):
    """查询批量同步任务列表。顺带清理僵尸任务（running 超 5 分钟未更新）。"""
    _cleanup_zombies(db, minutes=5)
    items = db.query(BdsSyncTask).order_by(BdsSyncTask.create_time.desc()).limit(limit).all()
    return items


@router.get("/sync-tasks/latest", response_model=BdsSyncTaskOut)
def get_latest_sync_task(db: Session = Depends(get_db)):
    """查询最新一条批量同步任务（供前端轮询进度）。顺带清理僵尸任务。"""
    _cleanup_zombies(db, minutes=5)
    task = db.query(BdsSyncTask).order_by(BdsSyncTask.create_time.desc()).first()
    if not task:
        raise HTTPException(status_code=404, detail="暂无同步任务记录")
    return task


@router.get("/sync-tasks/{task_id}", response_model=BdsSyncTaskOut)
def get_sync_task(task_id: int, db: Session = Depends(get_db)):
    """查询单条批量同步任务详情（含 progress / errors）。顺带清理僵尸任务。"""
    _cleanup_zombies(db, minutes=5)
    task = db.query(BdsSyncTask).get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"任务 #{task_id} 不存在")
    return task


@router.post("/stop/batch-sync")
def stop_batch_sync(task_id: int = Query(..., description="要停止的任务 ID"), db: Session = Depends(get_db)):
    """停止正在运行的批量同步任务。

    原理：对该任务对应的 threading.Event.set()。后台线程每次 sync_one 返回后检查，
    发现 set 就跳出循环，不再启动下一次 sync_one。正在执行的 HTTP 请求无法中断，
    等它自然返回后就停。任务状态最终会被置为 stopped。

    - pending（还没开始跑）：Event.set() 后线程进入 run_tasks 会立即停止，状态=stopped
    - running（正在跑）：等当前 symbol×table 的 sync_one 返回后停止
    - done/failed/stopped：返回 400，任务已结束，无需停止
    - 僵尸任务（后端重启残留）：Event 不存在但 DB 里 status=running → 直接置为 stopped
    """
    ev = _stop_events.get(task_id)
    if ev is None:
        # Event 不存在：查 DB 判断是"任务不存在"还是"后端重启残留的僵尸任务"
        task = db.query(BdsSyncTask).get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"任务 #{task_id} 不存在")
        if task.status in ("done", "failed", "stopped"):
            return {"status": "already_done",
                    "message": f"任务 #{task_id} 已结束（{task.status}），无需停止"}
        # 僵尸任务：DB 里还是 running/pending，但内存 Event 已丢失（后端重启残留）
        # 无法真的停止了，直接标记为 stopped 让前端不再显示运行中
        task.status = "stopped"
        task.end_time = task.end_time or datetime.now()
        db.commit()
        print(f'[batch-sync] 僵尸任务 #{task_id}：Event 已丢失，直接置为 stopped')
        return {"status": "stopped", "message": f"任务 #{task_id} 是后端重启残留的僵尸任务，已标记为已停止"}

    if ev.is_set():
        return {"status": "already_stopped", "message": f"任务 #{task_id} 已发出停止信号"}

    ev.set()
    print(f'[batch-sync] 已发送停止信号 task #{task_id}')

    # 串联链级停止：同时停掉「当前正在跑的子卡」（项间生效），链线程会在
    # 当前卡结束后终止剩余卡片（失败继续语义下唯一的中断入口就是这里）。
    # 子卡定位走库内查询（全局互斥 ⇒ 非链任务里 running/pending 的最新一行即当前子卡），
    # 不依赖内存态，后端重启后照样能联动。
    task = db.query(BdsSyncTask).get(task_id)
    if task is not None and task.scope == "chained_sync":
        child = (db.query(BdsSyncTask)
                 .filter(BdsSyncTask.status.in_(("running", "pending")),
                         BdsSyncTask.scope != "chained_sync")
                 .order_by(BdsSyncTask.id.desc())
                 .first())
        if child is not None:
            child_ev = _stop_events.get(child.id)
            if child_ev is not None:
                child_ev.set()
                print(f'[batch-sync] 串联链 #{task_id} 联动停止当前子卡 #{child.id}')

    return {"status": "stopping", "message": f"任务 #{task_id} 停止信号已发出，正在等待当前请求返回..."}

# ============================================================================
# 指数分位（P0-1）与成分核查水位（P0-0）
# 方案：docs/指数分位方案_2026-10-20.md
# ============================================================================

@router.get("/index-valuations")
def list_index_valuations(
    start_date: Optional[str] = Query(default=None, description="起始日期 YYYY-MM-DD，默认近 10 年"),
    end_date: Optional[str] = Query(default=None, description="结束日期 YYYY-MM-DD，默认今天"),
    metric: str = Query(default="pe_ttm",
                        description="指标: pe_ttm / pb_mrq / dy_ttm / pe_median / ps_ttm / pcf_ttm_oper"),
    index_codes: Optional[List[str]] = Query(default=None, description="指数代码（可多值），不传=默认 5 个宽基"),
):
    """指数加权估值日序列（画图用）。

    结构对齐 `/index-cum-returns`：`trade_dates` + `series`，前端可复用图表逻辑。
    返回里另带 `last_change_dates`（成分名单末次变化日）——它和 `trade_dates` 无关，
    是「用的成分是哪天确定的」，页面标注新鲜度用。
    """
    try:
        s = date.fromisoformat(start_date) if start_date else None
        e = date.fromisoformat(end_date) if end_date else None
        return index_valuation.get_series(index_codes, s, e, metric)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@router.get("/index-valuations/paged", response_model=PageResponse[IndexValuationRow])
def list_index_valuations_paged(
    index_codes: Optional[List[str]] = Query(
        default=None, description="指数代码（可多值，如 ?index_codes=A&index_codes=B），不传=默认 5 个宽基"),
    start_date: Optional[date] = Query(default=None, description="起始日期 YYYY-MM-DD"),
    end_date: Optional[date] = Query(default=None, description="结束日期 YYYY-MM-DD"),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    """指数估值原始数据（行式分页），供 `/bds/index-valuation` 表格页使用。

    与 `/index-valuations` 的区别：那个是 pivot（`trade_dates[]` + `series{}`）给图表画线，
    中间量全被压掉；这里**一行 = 一个指数的一天**，保留 `n_total`/`n_valid`/`n_loss`/
    `snapshot_date`/`calc_at`，可以核对「这个 PE 是怎么算出来的、用的是哪天确认的成分」。

    排序 `trade_date DESC, index_code ASC`：首页固定是「最新交易日 × 5 个指数」，
    与 `/index-valuation-percentiles` 的当前值对得上。
    """
    _guard_list_offset(offset)
    try:
        return index_valuation.list_paged(
            index_codes, start_date, end_date, limit=limit, offset=offset)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@router.get("/index-valuation-percentiles")
def list_index_valuation_percentiles(
    index_codes: Optional[List[str]] = Query(default=None, description="指数代码（可多值），不传=默认 5 个宽基"),
    metric: str = Query(default="pe_ttm",
                        description="指标: pe_ttm / pb_mrq / dy_ttm / pe_median / ps_ttm / pcf_ttm_oper"),
):
    """指数分位汇总（卡片/表格用）。

    **历史分位已按 `as_of` 落 `bds_valuation_percentile`**；本端点保留实时计算，
    供任意指数 / 6 指标分析与影子校验。原「窗口每天滑动、存下次日过期」的理由
    已被 `as_of` 参数化消解（分位是标的×日期的纯函数，时间推移只追加新行）。
    窗口口径唯一：**日历对日**回溯 3/5/10 年（如 as_of=2025-10-23 的 10 年窗口
    左界 2015-10-23；2/29 clamp 到 2/28），锚点是各指数最后一个有值的交易日。

    陈旧度：每项带 `as_of`（当前值所属交易日）、`is_stale`、`stale_days`，与顶层
    `latest_trade_date`（个股估值源末日）比较 —— 估值序列没跟上时必须让页面知道
    "这是 T-N 的值"，不能当最新值展示。
    另带 `constituent_stale`：成分核查水位是否落后于估值序列末日（落后则分位可信度打折）。
    """
    try:
        return index_valuation.get_percentiles(index_codes, metric)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@router.get("/valuation-percentiles", response_model=PageResponse[ValuationPercentileRow])
def list_valuation_percentiles(
    subject_type: Optional[str] = Query(default=None, description="index / stock，不传=全部"),
    symbols: Optional[List[str]] = Query(default=None, description="标的 gm 代码（可多值），不传=全部"),
    start_date: Optional[date] = Query(default=None, description="观察日起始 YYYY-MM-DD"),
    end_date: Optional[date] = Query(default=None, description="观察日结束 YYYY-MM-DD"),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """估值分位落盘原始数据（行式分页），供 /bds/market-data/percentile 表格页。

    一行 = 一个标的的一个观察日；排序 `as_of DESC, subject_type, symbol`——
    首页固定是最新观察日 × 全部标的，与 um 截面表当前值对得上。
    窗口口径 A：有效样本 n<250 的窗口分位为 NULL（前端显示 —）。
    """
    _guard_list_offset(offset)
    q = db.query(ValuationPercentile)
    if subject_type:
        q = q.filter(ValuationPercentile.subject_type == subject_type)
    if symbols:
        q = q.filter(ValuationPercentile.symbol.in_(symbols))
    if start_date:
        q = q.filter(ValuationPercentile.as_of >= start_date)
    if end_date:
        q = q.filter(ValuationPercentile.as_of <= end_date)
    # 总数缓存（2026-11-25 对齐 history_market）：全市场落盘后 1,800 万行级 + JSON
    # 宽列，无筛选 COUNT(*) 预计 5~10s 级；有筛选走组合索引精确计数，仍用精确值
    total, total_estimated = resolve_total(
        db, q, ValuationPercentile,
        bool(subject_type or symbols or start_date or end_date))
    # 延迟关联取数（2026-11-25）：k_bvp_list 只解决排序，OFFSET N 仍要逐条回表
    # （offset=10 万实测 28s 超时）；子查询只取 id 走覆盖索引（叶子含隐式 PK），
    # 回表从 N 次降到 20 次——offset=178 万（末页）实测 2.99s。外层 join 需重排序
    sub = (
        q.with_entities(ValuationPercentile.id)
        .order_by(
            ValuationPercentile.as_of.desc(),
            ValuationPercentile.subject_type,
            ValuationPercentile.symbol,
        )
        .offset(offset).limit(limit)
        .subquery()
    )
    rows = (
        db.query(ValuationPercentile)
        .join(sub, ValuationPercentile.id == sub.c.id)
        .order_by(
            ValuationPercentile.as_of.desc(),
            ValuationPercentile.subject_type,
            ValuationPercentile.symbol,
        )
        .all()
    )
    return {"items": rows, "total": total, "limit": limit, "offset": offset,
            "total_is_estimated": total_estimated}


@router.get("/stock-valuations")
def list_stock_valuations(
    symbols: List[str] = Query(..., description="证券代码（可多值，如 ?symbols=A&symbols=B），1~10 只"),
    start_date: Optional[str] = Query(default=None, description="起始日期 YYYY-MM-DD，默认近 10 年"),
    end_date: Optional[str] = Query(default=None, description="结束日期 YYYY-MM-DD，默认今天"),
    metric: str = Query(default="pe_ttm",
                        description="指标: pe_ttm / pb_mrq / ps_ttm / pcf_ttm_oper / dy_ttm（无 pe_median）"),
):
    """个股估值日序列（画图用，`/irs/valuation-percent` 个股模式）。

    结构与 `/index-valuations` 对齐：`trade_dates` + `series`，前端图表原样复用。
    序列已按指标口径清洗（亏损期负 PE / 负 PB / 负 PCF 置 null 断线），
    `data_ranges` 另给**原始**覆盖区间供前端标注。
    """
    try:
        s = date.fromisoformat(start_date) if start_date else None
        e = date.fromisoformat(end_date) if end_date else None
        return stock_valuation.get_series(symbols, s, e, metric)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@router.get("/stock-valuation-percentiles")
def list_stock_valuation_percentiles(
    symbols: List[str] = Query(..., description="证券代码（可多值），1~10 只"),
    metric: str = Query(default="pe_ttm",
                        description="指标: pe_ttm / pb_mrq / ps_ttm / pcf_ttm_oper / dy_ttm（无 pe_median）"),
):
    """个股分位汇总（`/irs/valuation-percent` 个股模式，卡片/表格用）。

    **历史分位已按 `as_of` 落 `bds_valuation_percentile`**；本端点保留实时计算，
    任意 1~10 只 A 股 × 5 指标均不受落表范围限制，同时作影子双跑的参照系。
    单标的直接查 `bds_daily_valuation` 自身历史（唯一键 symbol+trade_date 前缀）。
    窗口口径与 `/index-valuation-percentiles` 完全一致：**日历对日**回溯 3/5/10 年
    （2/29 clamp 到 2/28），锚点 = 该标的最后一个有值交易日。

    与指数项的差异：无效当前值（亏损 PE / 负 PB / 负 PCF）不算分位，
    给 `status='loss'` + `status_note`；上市不足窗口期给 `windows_short`。
    `dy_ttm` 返回**原始**分位（高=股息高=便宜），反向染色由前端做。
    """
    try:
        return stock_valuation.get_percentiles(symbols, metric)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@router.post("/sync/index-valuation", response_model=BdsSyncTaskOut)
def sync_index_valuation(req: IndexValuationSyncRequest):
    """启动指数估值重算（后台任务），立即返回 task，进度用 GET /sync-tasks/{id} 轮询。

    **入口唯一**：原 `/run/index-valuation-backfill` 已删除 —— 它和本接口只差
    「强制传 start_date」3 行代码，任务化后这个保护没有意义（增量用 `days`、
    区间重建用 `start_date`，同一次调用里按传参分流）。
    全历史重建（36 分钟）仍走命令行 `scripts/backfill_index_valuation.py`，HTTP 必超时。

    区间语义见 `IndexValuationSyncRequest`（four 种组合）；`start_date` / `end_date`
    都是**闭区间**，`end_date` 当天必算（内部 `+1 天` 转成 SQL 的左闭右开）。

    停止：POST /bds/stop/batch-sync?task_id=<id>（在当前快照区间结束后生效）。

    ⚠️ 顺序：应先跑 `/sync/index-constituent` 增量，否则会用旧成分算新日期。
    ⚠️ 与批量同步、成分同步共用 bds_sync_task 与停止信号 ⇒ 全局互斥（有 running 则 409）。
    这是要的：估值读 `bds_daily_valuation`，批量同步正在写它时必须不能并发。
    """
    db = next(get_db())
    try:
        # 1. 参数校验（先于建任务，避免非法入参在任务表里留下垃圾记录）
        plan = _validate_index_valuation_req(req)

        # 2. 僵尸清理 + 互斥检查
        _cleanup_zombies(db, minutes=5)
        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409,
                                detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        # 3. 建任务（scope=index_valuation，与 index_backfill 区分开）
        task = _create_index_valuation_task(db, req, plan)

        # 4. 注册停止信号并启动后台线程
        _stop_events[task.id] = threading.Event()
        threading.Thread(
            target=_run_valuation_thread,
            args=(task.id, plan, req.start_date, req.end_date, req.with_median),
            daemon=True,
        ).start()

        return task

    finally:
        db.close()


def _validate_index_valuation_req(req: IndexValuationSyncRequest) -> dict:
    """指数估值重算参数校验 + 生成计划（POST /bds/sync/index-valuation 与串联同步链复用）。

    校验失败抛 HTTPException；返回 plan_index_valuation_backfill 的计划 dict。
    """
    today = date.today()
    if req.start_date and req.start_date < date(2005, 1, 1):
        raise HTTPException(status_code=400,
                            detail="start_date 不能早于 2005-01-01（该表最早数据起点）")
    if req.end_date is not None:
        if req.end_date > today:
            raise HTTPException(status_code=400,
                                detail=f"end_date 不能晚于今天（{today}）：未来日期无数据，跑了只会空转")
        if req.start_date and req.end_date < req.start_date:
            raise HTTPException(status_code=400, detail="end_date 不能早于 start_date")
    try:
        plan = index_valuation.plan_index_valuation_backfill(
            req.index_codes, req.start_date, req.end_date, req.days)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    if plan["total_ranges"] == 0:
        raise HTTPException(
            status_code=400,
            detail="该区间内没有可算的交易日（各指数最早成分快照晚于 end_date？）")
    return plan


def _create_index_valuation_task(db: Session, req: IndexValuationSyncRequest, plan: dict) -> BdsSyncTask:
    """建指数估值重算任务行（POST /bds/sync/index-valuation 与串联同步链复用）。

    plan 为 plan_index_valuation_backfill 的产物；参数校验由调用方先完成（校验在
    端点里先于建任务，避免非法入参在任务表里留下垃圾记录），本函数只落任务行。
    """
    task = BdsSyncTask(
        scope="index_valuation",
        scope_params={
            "index_codes": [p["code"] for p in plan["per_index"]],
            "start_date": req.start_date.isoformat() if req.start_date else None,
            "end_date": req.end_date.isoformat() if req.end_date else None,
            # days 只在「两端都不传」的纯增量模式下参与计算（指定任一端点时
            # 起点由 start_date 或最早快照决定）。此处写 null 而非原值，
            # 否则审计时会把 days=5 误读成「本次重算了 5 个交易日」
            # —— 实际只传 end_date 时会从最早快照算起（如 #140 实算 110 行）。
            "days": req.days if (req.start_date is None and req.end_date is None) else None,
            "with_median": req.with_median,
        },
        tables=["index-valuation"],
        status="running",
        total_count=plan["total_ranges"],
        done_count=0,
        success_count=0,
        no_data_count=0,
        error_count=0,
        progress=0,
        errors=None,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _run_valuation_pct_thread(task_id: int, mode: str,
                              subjects: Optional[list[str]],
                              from_date, total_count: int,
                              prune_orphans: bool = False,
                              scope: Optional[str] = None,
                              industry: Optional[str] = None,
                              trading_status: str = "trading"):
    """后台线程：估值分位按日落盘重算，结束时把结构化审计写进 task.result。

    与 `_run_valuation_thread` 同构：自建 SessionLocal、复用 `_stop_events`、
    每轮 commit 刷新 `update_time`（防 5 分钟僵尸清理把长任务误判为 failed）。
    审计只写 `result`，不写 `errors`（🔒4.8）；`no_data_count` 保持 0 不借用（🔒七·5）。
    """
    db = SessionLocal()
    task = db.query(BdsSyncTask).get(task_id)
    try:
        task.status = "running"
        task.start_time = datetime.now()
        db.commit()

        def on_progress(done: int, total: int, stats: Optional[dict] = None):
            """逐 subject 刷进度；total_count 的语义是「待算标的数」（2026-11-26
            起 plan 不再统计源表行数——旧行数分母 1,790 万 vs 标的分子使进度条
            恒 0.03% 失真，且 COUNT 半连接是点击启动后长时间无反应的主因）。
            stats 为实时统计，运行中写 result.live 供前端展示写入行数/跳过标的
            （此前这两格读完整 result，结束才更新、运行中恒 0），结束时被
            完整 result 覆盖。"""
            s = SessionLocal()
            try:
                t = s.query(BdsSyncTask).get(task_id)
                t.done_count = done
                t.progress = round(done / total * 100, 2) if total else 100
                if stats is not None:
                    t.result = {"live": stats}
                s.commit()
            finally:
                s.close()

        stop_event = _stop_events.get(task_id)
        result = percentile_store.rebuild(
            mode=mode, subjects=subjects, from_date=from_date,
            prune_orphans=prune_orphans, on_progress=on_progress,
            should_stop=stop_event.is_set if stop_event is not None else None,
            scope=scope, industry=industry, trading_status=trading_status)

        stopped = bool(stop_event is not None and stop_event.is_set())
        task.status = "stopped" if stopped else "done"
        # 与批量同步一致：停止时进度停在最后一次 on_progress 的位置，不伪装成 100%
        if not stopped:
            task.done_count = total_count
            task.progress = 100
        task.success_count = result["subject_count"]  # 标的维度（skip 计入完成）
        task.no_data_count = 0
        task.error_count = 0
        task.errors = None
        task.result = result
        task.end_time = datetime.now()
        db.commit()
        print(f'[valuation-pct #{task_id}] {task.status}：{result["rows_upserted"]} 行, '
              f'跳过 {result.get("skipped_count", 0)} 个标的, '
              f'强制全量 {result.get("forced_full_count", 0)} 个, '
              f'清理孤儿 {result["orphans_deleted"]} (prune={result.get("prune_orphans")}), '
              f'变更 {result["audit"]["changed"]}, {result["duration_ms"]} ms')

    except Exception as e:
        logger.exception("估值分位落盘失败 #%s", task_id)
        task.status = "failed"
        task.errors = [{"symbol": "", "table": "valuation-percentile",
                       "message": f"{type(e).__name__}: {e}"}]
        task.end_time = datetime.now()
        db.commit()
        print(f'[valuation-pct #{task_id}] 失败: {e}')
    finally:
        _stop_events.pop(task_id, None)
        # 收尾刷新总数缓存（2026-11-25 对齐批量同步收尾）：成功/失败/停止均无条件，
        # 失败不影响任务终态；1,800 万行级全表 COUNT 约数秒，任务线程内可接受
        try:
            refreshed = refresh_table_stat(db, targets=["valuation-percentile"])
            print(f'[valuation-pct #{task_id}] 已重算总数缓存: {refreshed}')
        except Exception as e:
            print(f'[valuation-pct #{task_id}] 重算总数缓存失败（不影响任务）: '
                  f'{type(e).__name__}: {e}')
        db.close()


@router.post("/sync/valuation-percentile", response_model=BdsSyncTaskOut)
def sync_valuation_percentile(req: ValuationPctSyncRequest):
    """启动估值分位按日落盘重算（后台任务），立即返回 task 供轮询。

    **独立端点，不塞 SYNC_MAP / 一键同步 stage**：`bds_sync_task` 是全库一把锁
    （任意一条 running 即 409，不按 scope），一键同步自己 running 时内部再建任务必然自撞。

    ⚠️ 顺序（§7.4）：批量同步 → 成分增量 → 指数估值增量 → **本任务最后**。
    系统没有 scheduler/cron，日频靠人工按序点卡片或外部定时调 HTTP。
    停止：POST /bds/stop/batch-sync?task_id=<id>。

    口径：`as_of` 按上游估值表实际交易日落行，窗口是**日历对日** 3/5/10 年，
    4 指标 PE(TTM)/PB(MRQ)/PS(TTM)/股息率(%)；`pct_all` 仍由分位专页实时算、不落库。
    口径由 365 天改对日属 **M2 全量重建强制触发事件**。

    P0（2026-11-04）：`input_fp` 变化或窗口口径陈旧 ⇒ 该标的强制全量重建（含 M1/M3）；
    `prune_orphans` 默认 False，只有「范围档清单 + M2/auto + 显式开启」才删孤儿行，
    传 `subjects`（单标的/子集）一律不删，避免误删其余标的全历史（方案 §1）。

    **标的范围由 SymbolInfo 驱动（2026-11-24）**：不传 subjects 时按 `scope` 运行时
    从 `bds_symbol_info` 解析——all=A股指数∪A股个股（默认）/ index / stock / industry，
    退市口径 `trading_status` 仅作用个股档；无估值数据的标的逐只 no_data 跳过，
    不做预过滤。显式 `subjects`（单标的/子集/串联链）优先级最高。`result` 带
    `scope / subject_source / subject_count / index_count / stock_count /
    orphan_in_store` 供核查；清单超 AUDIT_CAP 时逐标的明细截断为 null。
    """
    db = next(get_db())
    try:
        # 1. 参数校验（先于建任务，避免非法入参在任务表里留下垃圾记录）
        p = _validate_valuation_pct_req(req)

        # 2. 僵尸清理 + 全局互斥
        _cleanup_zombies(db, minutes=5)
        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409,
                                detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        # 3. 建任务（scope=valuation_pct，14 字符 ≤ String(16)）
        task = _create_valuation_pct_task(db, req, p)

        # 4. 注册停止信号并启动后台线程
        # 🔴 线程收 `req.subjects`（原始值，可为 None）与范围档原始 spec，不能收
        #    `p["subjects"]`：plan() 会把 None 展开成运行时范围清单，传展开值会让
        #    rebuild 永远认为「用户显式指定了标的」⇒ prune_orphans 在 HTTP 路径被
        #    静默忽略（P0-1 失效）；范围档在 rebuild 内运行时解析，保证清单新鲜。
        _stop_events[task.id] = threading.Event()
        threading.Thread(
            target=_run_valuation_pct_thread,
            args=(task.id, req.mode, req.subjects, req.from_date,
                  p["total_count"], req.prune_orphans,
                  req.scope, req.industry, req.trading_status),
            daemon=True,
        ).start()
        return task
    finally:
        db.close()


def _validate_valuation_pct_req(req: ValuationPctSyncRequest) -> dict:
    """估值分位落盘参数校验 + 生成计划（POST /bds/sync/valuation-percentile 与串联同步链复用）。

    校验失败抛 HTTPException；返回 percentile_store.plan 的计划 dict。
    """
    try:
        p = percentile_store.plan(
            subjects=req.subjects, mode=req.mode, from_date=req.from_date,
            scope=req.scope, industry=req.industry,
            trading_status=req.trading_status)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    if p["total_count"] == 0:
        raise HTTPException(status_code=400, detail="所选范围内没有任何标的（请检查范围档/行业/清单）")
    return p


def _create_valuation_pct_task(db: Session, req: ValuationPctSyncRequest, p: dict) -> BdsSyncTask:
    """建估值分位落盘任务行（POST /bds/sync/valuation-percentile 与串联同步链复用）。"""
    explicit = req.subjects is not None
    task = BdsSyncTask(
        scope="valuation_pct",
        scope_params={
            "mode": req.mode,
            "from_date": req.from_date.isoformat() if req.from_date else None,
            "prune_orphans": req.prune_orphans,
            "subjects_explicit": explicit,
            # 显式清单才落 JSON；范围档（全市场 ~5,926 标的）只落 spec + 规模快照，
            # 清单本身在 rebuild 运行时重新解析，回溯规模看 subject_count
            "subjects": p["subjects"] if explicit else None,
            "scope": p["scope"], "industry": req.industry,
            "trading_status": req.trading_status,
            "subject_count": p["subject_count"],
            "index_count": p["index_count"], "stock_count": p["stock_count"],
            "subject_source": p["subject_source"],
        },
        tables=["valuation-percentile"],
        status="running",
        total_count=p["total_count"],
        done_count=0, success_count=0, no_data_count=0, error_count=0,
        progress=0, errors=None,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@router.get("/valuation-percentile/subjects", response_model=List[ValuationPctSubjectOut])
def list_valuation_pct_subjects(db: Session = Depends(get_db)):
    """估值分位落盘候选标的（只读，供批量同步卡片 / 新查询页下拉）。

    2026-11-25 性能重写：全市场落盘（1,790 万行 / 5,586 标的）后旧实现三处
    全表扫描合计 137s，远超前端 10s 超时 ⇒
    - 落表统计改 loose index scan（uk_bvp 上 MIN+MAX 一次出 5,586 组，3.1s），
      不再 GROUP BY COUNT(*) 全表扫（42s）⇒ row_count 不再逐标的统计，
      前端 label 改用 first_date 展示
    - has_data 恢复「点查仅用于差集」原假设：落表有行 ⟹ 曾有非空 pe（空壳行
      不落盘）⇒ 直接 True；仅对 (监测 ∪ 指数源表) − 落表 的十来个点查（旧
      实现对 5,588 个候选逐只 EXISTS，60.7s）
    - in_default / 孤儿白名单对齐五档化口径：SymbolInfo 有效清单（不再用
      监测表口径的 subject_diagnostics——落表 − 监测表会把 343 只退市股
      全误标孤儿；真孤儿 = 落表 − SymbolInfo 任意档位 − 监测表）
    - 旧实现内部的 DISTINCT symbol 全扫（34.8s）随 subject_diagnostics
      一起退出该端点
    """
    # 落表统计：loose index scan，标的集合 + 首末 as_of 一次拿（输出已按索引序）
    store_rows = db.execute(text(
        "SELECT subject_type, symbol, MIN(as_of), MAX(as_of) "
        "FROM bds_valuation_percentile GROUP BY subject_type, symbol")).all()
    seen = {r[1] for r in store_rows}

    # 白名单：默认档（仅在市）与任意档位（含退市）
    whitelist_default, _ = percentile_store.resolve_scope_subjects(
        db, scope="all", trading_status="trading")
    whitelist_any, _ = percentile_store.resolve_scope_subjects(
        db, scope="all", trading_status="all")
    mon = percentile_store.monitor_subjects(db)

    # has_data：落表直接 True；仅差集（十来个）EXISTS 点查
    index_codes = set(db.execute(text(
        "SELECT DISTINCT index_code FROM bds_index_valuation")).scalars().all())
    pending = sorted((set(mon) | index_codes) - seen)
    has = percentile_store.subjects_with_data(db, pending)

    # 落表标的（store_rows 天然 index 在前、各按 symbol 升序）
    items = [ValuationPctSubjectOut(
        subject_type=r[0], symbol=r[1], first_date=r[2], last_date=r[3],
        in_store=True,
        in_default=(r[1] in whitelist_default),
        has_data=True,
        orphan_in_store=(r[1] not in whitelist_any and r[1] not in set(mon)),
    ) for r in store_rows]

    # 监测表里尚未落盘的（含 SPX / GC00Y 这类无数据标的，仍列出便于理解）
    for code in mon:
        if code not in seen:
            items.append(ValuationPctSubjectOut(
                subject_type=("index" if code in index_codes else "stock"),
                symbol=code, in_store=False,
                in_default=(code in whitelist_default), has_data=(code in has),
                orphan_in_store=False))
            seen.add(code)

    # 指数源表里有、既不在监测表也未落盘 ⇒ 供将来扩到「全部指数」时选
    for code in sorted(index_codes):
        if code not in seen:
            items.append(ValuationPctSubjectOut(
                subject_type="index", symbol=code, in_store=False,
                in_default=(code in whitelist_default), has_data=(code in has),
                orphan_in_store=False))
    return sorted(items, key=lambda x: (x.subject_type != "index", x.symbol))


@router.get("/index-constituent-sync-status")
def get_index_constituent_sync_status(db: Session = Depends(get_db)):
    """各指数成分核查水位（只读，实时聚合）。

    用途：① 批量同步页「成分」卡片顶部摘要；② 估值页成分新鲜度标注；
    ③ 脏数据体检——`current_rows` 为 0 但 `checked_to` 有值，说明成分行被手工删过
    （如 SHSE.000001），此时水位行也应当一起删。
    """
    counts = dict(
        db.query(IndexConstituent.index_code, func.count(IndexConstituent.id))
        .group_by(IndexConstituent.index_code)
        .all()
    )
    rows = db.query(IndexConstituentSync).order_by(IndexConstituentSync.index_code).all()

    items = []
    for r in rows:
        info = Config.INDEX_CODE.get(r.index_code, {})
        items.append({
            "index_code": r.index_code,
            "sec_name": info.get("sec_name"),
            "checked_to": r.checked_to.isoformat() if r.checked_to else None,
            "last_change_date": r.last_change_date.isoformat() if r.last_change_date else None,
            "constituent_count": r.constituent_count,
            "gap_days": r.gap_days,
            "first_gap": r.first_gap.isoformat() if r.first_gap else None,
            "no_data_days": r.no_data_days,
            "dirty_days": r.dirty_days,
            "first_dirty": r.first_dirty.isoformat() if r.first_dirty else None,
            "last_check_at": r.last_check_at.strftime("%Y-%m-%d %H:%M:%S") if r.last_check_at else None,
            "current_rows": counts.get(r.index_code, 0),
        })
    return {"items": items, "total": len(items)}


# ============================================================================
# 期权行情（bds_option_market）与同步清单（bds_option_config）
#
# 需求：① 单独建 bds_option_market 存行情；② bds 增加期权行情查询页；
#      ③ 搜索区一键同步「配置的全部期权」。
#
# 关于「搜索区放同步按钮」与 bds 既有惯例（数据页不放写操作）的张力：
# 这是**搜索区的批量任务按钮**，不针对某一行、走 bds_sync_task 任务化、有审计（写 result），
# 性质与 batch-sync 页的卡片一致；行内仍然一个写按钮都没有 ⇒ 不违背铁律 4.8 的本意。
# ============================================================================

# 品种属性（und_key / 标的 / 乘数 / 到期规则）统一从 Config.option_meta() 取，
# 此前这里手抄过一份 `_OPT_UND_KEY = {'SHSE.000300': 'csi300', ...}` 的反查表，
# 与 Config 里的 und_key 重复且两处可各自漂移 —— 10-27 合并配置表时一并删掉。


def _opt_meta_by_name(option_name: str) -> dict:
    """按品种名取品种属性（标的/乘数/到期规则/und_key/品种ID）。

    🔄 2026-10-27 读 `Config.option_meta()`（`OPTIONS_MARCH` + `MAP_OPTION_LEDGER`
    已合并为 `OPTION_VARIETIES`）。未登记即 400 —— 本函数只服务配置类端点，
    未知品种属于入参错误，与 `option_info.resolve()` 的「返回 None」分工不同。
    """
    meta = Config.option_meta(option_name)
    if meta is None:
        raise HTTPException(
            status_code=400,
            detail=f"未知期权品种「{option_name}」，须是 Config.OPTION_VARIETIES 里的 option_name"
                   f"（{'、'.join(Config.option_names())}）")
    return meta


# ---- 期权合约字典（bds_option_info）----
#
# 这张表回答「合约是什么」（乘数 / 权威到期日 / A 类调整行权价），
# 与 `bds_option_config`（要同步哪些合约）、`bds_option_market`（多少价）职责不重叠。
# 设计见 `docs/bds期权合约字典方案_2026-10-27.md`。

@router.get("/option-info", response_model=PageResponse[OptionInfoOut])
def list_option_info(
    product_id: Optional[str] = Query(default=None, description="品种ID：IO/au_o/ETF_O/..."),
    exchange: Optional[str] = Query(
        default=None,
        description="交易所ID：CFFEX/SHFE/DCE/CZCE/INE/GFEX/SSE/SZSE（大小写不敏感）"),
    option_name: Optional[str] = Query(
        default=None, description="中文品种名（经台账换算成 品种ID+标的）"),
    underlying_contract_id: Optional[str] = Query(
        default=None, description="标的合约ID（模糊）：5105 → 510500，IO26 → IO2611"),
    expire_year_month: Optional[str] = Query(
        default=None, description="到期年月 YYYYMM（模糊）：2612 → 202612"),
    cp: Optional[str] = Query(default=None, description="C / P"),
    is_listed: Optional[int] = Query(default=None, description="1=仅在挂 0=仅退市；不传=全部"),
    keyword: Optional[str] = Query(
        default=None,
        description="全域模糊搜：合约ID / 标准码 / 合约名称 / 标的合约ID / 品种ID / 交易所"
                    "（台账中文名如「股指/黄金」也命中；支持 8 位券商码）"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """分页查询合约字典（25,910 行，必须服务端分页）。

    ⚠️ **标准码 `symbol` 不是全局唯一**：ETF 沿用交易所「合约简称」口径、不含标的
    6 位，9 个 ETF 标的的行权价区间大量重叠 ⇒ 跨标的会返回多行（实测 422 组）。
    这是口径决定的，不是数据错误；前端展示时要带标的名。

    ⚠️ 排序必须显式给出：服务端 offset/limit 缺 ORDER BY 时 MySQL 不保证顺序，
    会翻页跳行/重复行。11-15 起改为**到期日倒序**（关键词搜索时名称命中仍优先、
    组内再按到期日倒序），末尾 `contract_id` 唯一键兜底全序。

    ⚠️ 无筛选时 total 读 bds_table_stat 缓存（宏观分段同步 option_info 段收尾重算），
    缓存缺失/过旧回落 information_schema 估算并置 total_is_estimated=true；有任一筛选
    一律走精确 COUNT(*)。offset 受 MAX_LIST_OFFSET 护栏限制，前端 setPaginationTotal
    同步截断可达页数。
    """
    _guard_list_offset(offset)
    query = db.query(OptionInfo)

    if product_id:
        query = query.filter(OptionInfo.product_id == product_id)
    if exchange:
        # 交易所ID 全大写（openctp `交易所ID` 原样），前端传小写也能命中
        query = query.filter(OptionInfo.exchange == exchange.strip().upper())
    if option_name:
        # 中文名 → 台账（品种ID + 标的）。ETF 必须带标的，否则 9 个 ETF 会串在一起
        entry = option_info.resolve(option_name)
        if entry is None:
            raise HTTPException(status_code=400, detail=f"未知品种（不在台账里）：{option_name}")
        query = query.filter(OptionInfo.product_id == entry["product_id"])
        if entry["ctp_underlying"]:
            query = query.filter(
                OptionInfo.underlying_contract_id == entry["ctp_underlying"])
    if underlying_contract_id:
        # 模糊匹配：'5105' 命中 510500/510500 系列，'IO26' 命中 IO2611/IO2612
        query = query.filter(
            OptionInfo.underlying_contract_id.contains(underlying_contract_id.strip()))
    if expire_year_month:
        # 模糊匹配：'2612' 等价于 '202612'；全量 25,910 行 LIKE 全扫代价可忽略
        query = query.filter(
            OptionInfo.expire_year_month.contains(expire_year_month.strip()))
    if cp:
        query = query.filter(OptionInfo.cp == cp.upper())
    if is_listed is not None:
        query = query.filter(OptionInfo.is_listed == is_listed)
    if keyword:
        kw = keyword.strip()
        # 全域模糊：一个框同时扫 代码/标准码/名称/标的/品种ID/交易所。
        # MySQL utf8mb4 默认 CI 排序规则 ⇒ LIKE 大小写不敏感，'sse' 能命中 'SSE'。
        conds = [
            OptionInfo.contract_id.contains(kw),
            OptionInfo.symbol.contains(kw),
            OptionInfo.contract_name.contains(kw),
            OptionInfo.underlying_contract_id.contains(kw),
            OptionInfo.product_id.contains(kw),
            OptionInfo.exchange.contains(kw),
        ]
        # 中文品种名模糊 → 经台账映射成 product_id 集合（如「股指」→ IO）。
        # 台账只有 3 个带中文名的品种；其余品种中文名无数据源，搜不到属预期。
        ledger_pids = {e["product_id"] for e in option_info.products() if kw in e["option_name"]}
        if ledger_pids:
            conds.append(OptionInfo.product_id.in_(ledger_pids))
        query = query.filter(or_(*conds))

    has_filter = bool(
        product_id or exchange or option_name or underlying_contract_id
        or expire_year_month or cp or (is_listed is not None) or keyword
    )
    total, total_estimated = resolve_total(db, query, OptionInfo, has_filter)
    order = [
        # 相关性优先：合约名称直接命中的排前面（否则搜「500ETF」时，
        # 台账路径带进来的全量 ETF 会把名称命中的 290 行压到后面）
        OptionInfo.contract_name.contains(kw).desc(),
    ] if keyword else []
    # 到期日倒序（11-15）：原先以 product_id 升序打头，首屏由品种字母序决定、
    # 与到期日无关；现按日期值从大到小（远月在前），与 /option-config 口径一致。
    # 同款「NULL 布尔位 + 末尾唯一键」写法见 /option-config。
    # `expire_year_month` 由 last_trade_date 派生，同一到期日恒定，不再作为排序键。
    # 关键词命中仍优先（搜索时名称命中比到期日更重要），组内再按到期日倒序。
    items = (
        query.order_by(
            *order,
            OptionInfo.last_trade_date.is_(None).asc(),
            OptionInfo.last_trade_date.desc(),
            OptionInfo.product_id.asc(),
            OptionInfo.underlying_contract_id.asc(),
            OptionInfo.cp.asc(),
            OptionInfo.strike.asc(),
            OptionInfo.contract_id.asc())
        .offset(offset).limit(limit).all()
    )
    return {"items": [i.to_dict() for i in items], "total": total,
            "total_is_estimated": total_estimated,
            "limit": limit, "offset": offset}


@router.get("/option-info/products", response_model=List[OptionInfoProductOut])
def list_option_info_products():
    """字典品种下拉：只返回台账已登记的品种（92 个品种里只有这几个有中文名）。"""
    return option_info.products()


@router.get("/option-info/latest-date")
def get_option_info_latest_date():
    """字典新鲜度：最近拉取日期 / 总行数 / 在挂张数 / 写入时刻（页面头部展示）。"""
    return option_info.latest_info()


# 2026-10-27 晚：`POST /bds/option-info/sync` 与其后台线程已删除。
# 单刷字典不需要独立端点——批量同步（`POST /bds/sync`）的 `option_info` 段调的是同一个
# `option_info.fetch_and_store()`，传 `{"stages": ["option_info"]}` 就是「只刷字典」。
# 任务化、全局互斥、行数哨兵那三样在批量同步里同样生效；独立端点只是把同一段逻辑
# 再包一层（唯一差别是进度粒度：那边按「1 项」0→100，这边按批次百分比）。
# ⚠️ 别顺手把 `SYNC_STAGE_ORDER` 里的 option_info 也删了——行情同步要从字典取逐合约乘数。


# ---- 行情读路径（2026-10-27 瘦身后：身份只剩 contract_id，其余全部现算）----
#
# `bds_option_market` 现在只有「当日价 + 身份」：品种属性（und_key / 标的）、规格
# （乘数 / 到期日 / 剩余天数）、方向（call/put）全部由 `bds_option_info` 现算，
# 券商码由 `bds_option_config` 取。**响应字段名一个没改**，前端零改动。
#
# 🔴 必须 **outer join**：内连接会让「字典缺行的历史行」凭空消失（看起来像数据丢了），
#    这类行用 `info_missing=true` 标出来，派生字段留空。

_CALL_PUT = {"C": "call", "P": "put"}


def _option_scope_filter(option_names: list[str]):
    """一组品种名 → `bds_option_info` 上的过滤条件（`(品种ID, 标的)` 对）。

    `ETF_O` 一个品种ID覆盖 9 个标的 ⇒ 只按 `product_id` 过滤会把 510050 的合约
    串进 510500。品种全部未登记时返回 None（调用方据此不追加条件）。
    """
    conds = []
    for name in option_names:
        meta = Config.option_meta(name)
        if meta is None:
            continue
        cond = OptionInfo.product_id == meta["product_id"]
        if meta["ctp_underlying"]:
            cond = and_(cond, OptionInfo.underlying_contract_id == meta["ctp_underlying"])
        conds.append(cond)
    return or_(*conds) if conds else None


def _broker_map(db: Session, contract_ids: set[str]) -> dict[str, Optional[str]]:
    """`contract_id` → 券商码，取自 `bds_option_config`。

    行情表已不存 `broker_symbol` 副本：券商码是**人工维护的唯一来源**，只该有一个地方，
    配置页改了就立刻生效（PUT /option-config 的 broker_symbol 因此仍然有用）。
    按 `contract_id` 直查即可 —— 它同时是两张表的身份，不再需要 (品种, 标准码) 二元组。
    """
    if not contract_ids:
        return {}
    rows = (db.query(OptionConfig.contract_id, OptionConfig.broker_symbol)
            .filter(OptionConfig.contract_id.in_(contract_ids)).all())
    return {cid: bs for cid, bs in rows}


def _market_out(row: OptionMarket, info: Optional[OptionInfo],
                broker_symbol: Optional[str]) -> OptionMarketOut:
    """行情行 + 字典行 → 响应体（派生字段现算，不落库）。"""
    if info is None:
        # 字典缺行：派生字段一律留空，不让整页 500（并用 info_missing 标出来）
        return OptionMarketOut(
            id=row.id, contract_id=row.contract_id,
            broker_symbol=broker_symbol, trade_date=row.trade_date,
            price_strike=row.price_strike,
            price=row.price, pre_settle=row.pre_settle, settle=row.settle,
            price_ud=row.price_ud, value_i=row.value_i, value_t=row.value_t,
            atm_i=row.atm_i, ratio_t=row.ratio_t, ratio_i=row.ratio_i,
            ratio_t_y=row.ratio_t_y, ratio_i_y=row.ratio_i_y,
            delta_opt=row.delta_opt, volume=row.volume, open_interest=row.open_interest,
            quote_time=row.quote_time, source=row.source, sync_time=row.sync_time,
            info_missing=True,
            create_time=row.create_time, update_time=row.update_time,
        )
    name = option_info.option_name_of(info.product_id, info.underlying_contract_id)
    meta = Config.option_meta(name) if name else None
    return OptionMarketOut(
        id=row.id, contract_id=row.contract_id,
        broker_symbol=broker_symbol, trade_date=row.trade_date,
        underlying_symbol=meta["underlying_symbol"] if meta else None,
        und_key=meta["und_key"] if meta else None,
        option_type=_CALL_PUT.get(info.cp),
        price_strike=row.price_strike,
        delisted_date=info.last_trade_date,
        days_left=(info.last_trade_date - row.trade_date).days,
        multiplier=info.multiplier,
        price=row.price, pre_settle=row.pre_settle, settle=row.settle,
        price_ud=row.price_ud, value_i=row.value_i, value_t=row.value_t,
        atm_i=row.atm_i, ratio_t=row.ratio_t, ratio_i=row.ratio_i,
        ratio_t_y=row.ratio_t_y, ratio_i_y=row.ratio_i_y,
        delta_opt=row.delta_opt, volume=row.volume, open_interest=row.open_interest,
        quote_time=row.quote_time, source=row.source, sync_time=row.sync_time,
        info_missing=False,
        create_time=row.create_time, update_time=row.update_time,
    )


@router.get("/option-market", response_model=PageResponse[OptionMarketOut])
def list_option_market(
    und_key: Optional[str] = Query(default=None, description="情景分组键: csi300/csi500etf/au"),
    option_name: Optional[str] = Query(default=None, description="品种名（换算成 品种ID+标的 后过滤）"),
    end_month: Optional[str] = Query(default=None, description="到期年月 YYYYMM（比 info.expire_year_month）"),
    option_type: Optional[str] = Query(default=None, description="call / put"),
    contract_id: Optional[str] = Query(default=None, description="合约ID（openctp），模糊匹配"),
    trade_date: Optional[date] = Query(
        default=None,
        description="**起始**行情日期（含当日，筛到最新）；不传=全部历史，按交易日倒序"),
    trade_date_end: Optional[date] = Query(
        default=None,
        description="**截止**行情日期（含当日，2026-11-17 加，与起始日组成交易期间）；不传=筛到最新"),
    latest_only: bool = Query(
        default=False,
        description="只取当前筛选范围内最新交易日的快照（T 型报价页用，品种级最新）"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """分页查询期权行情。

    **日期口径（2026-10-27 改，2026-11-17 加截止日）**：
    - 不传 `trade_date` ⇒ 返回**全部历史**（按 `trade_date` 倒序，最新日在前）；
    - 传 `trade_date` ⇒ 它是**起始日**（`>=`），从该日起一直筛到最新；
    - 传 `trade_date_end` ⇒ **截止日**（`<=`），与起始日组成闭区间（前端「交易期间」）；
    - `latest_only=true` ⇒ 在上述筛选之上只保留**当前筛选范围内最新交易日**的快照
      （供 T 型报价页取「各品种自己的最新」，与全局最新日解耦）。

    旧口径（同日 13:00 前）是「不传=只给最新交易日」+「传了=精确某一天」，两个方向都
    和核账需求相反：默认看不到历史，选日期又只能看单日。新口径下「最近 N 天」只需选
    一次起始日，且首屏就是最新数据。

    ⚠️ 排序必须显式给出：服务端 offset/limit 分页缺少 ORDER BY 时 MySQL 不保证顺序，
    会出现翻页跳行/重复行（`/bills/bills` 踩过）。

    ⚠️ `trade_date` 必须排在最前：跨日混排时不按日期分组，同一合约的前后两天会交替出现，
    读起来像重复行（表实际有 `(contract_id, trade_date)` 唯一键，重复是真数据不是脏数据）。

    ⚠️ 后续排序口径（原 `und_key → 到期日 → 行权价 → 方向`，现 `品种ID → 标的 →
    到期日 → 行权价 → 方向`）：`und_key` 已不在本表，排序键只能落到 join 出来的 info 上。
    对当前 3 个品种，两种口径都是「同品种、同标的、近月在前、行权价升序」，
    只是品种之间的先后由 `und_key` 字母序变成 `product_id` 字母序
    （`ETF_O` < `IO` < `au_o`）。ETF 第一个仍是 510500（唯一启用标的）。

    ⚠️ 无筛选时 total 读 `bds_table_stat` 缓存（期权同步收尾重算），缓存缺失/过旧回落
    information_schema 估算并置 total_is_estimated=true；有任一筛选（含 latest_only）
    一律走精确 COUNT(*)，前端据此标 ≈。offset 受 MAX_LIST_OFFSET 护栏限制，
    前端 setPaginationTotal 同步截断可达页数。
    """
    _guard_list_offset(offset)
    # outer join：字典缺行的历史行必须保留（内连接会让它凭空消失）
    query = (db.query(OptionMarket, OptionInfo)
             .outerjoin(OptionInfo, OptionInfo.contract_id == OptionMarket.contract_id))

    if und_key:
        names = [m["option_name"] for m in Config.option_varieties()
                 if m["und_key"] == und_key]
        if not names:
            raise HTTPException(status_code=400, detail=f"未知分组键：{und_key}")
        query = query.filter(_option_scope_filter(names))
    if option_name:
        if Config.option_meta(option_name) is None:
            raise HTTPException(status_code=400, detail=f"未知品种：{option_name}")
        query = query.filter(_option_scope_filter([option_name]))
    if option_type:
        # 兼容 call/put 与 C/P 两种写法（前端传小写 call/put）
        ot = option_type.strip().upper()
        ot = {"CALL": "C", "PUT": "P"}.get(ot, ot)
        if ot not in ("C", "P"):
            raise HTTPException(
                status_code=400, detail=f"option_type 应为 call/put（或 C/P）：{option_type}")
        query = query.filter(OptionInfo.cp == ot)
    if contract_id:
        # 🔴 2026-10-27：`symbol` 参数已删除（本表/响应都不再有标准码），搜索改为按
        #    `contract_id` 模糊匹配 —— 它是唯一身份，三品种写法统一，且字典缺行时也能搜到。
        query = query.filter(OptionMarket.contract_id.contains(contract_id))
    if end_month:
        # 到期月直接比 info 的 expire_year_month（它由 last_trade_date 派生），
        # 不必再拆日期算区间 —— 原先按 delisted_date 落在该月筛，两种口径等价
        em = end_month.strip()
        if len(em) != 6 or not em.isdigit():
            raise HTTPException(status_code=400, detail=f"end_month 格式应为 YYYYMM：{end_month}")
        query = query.filter(OptionInfo.expire_year_month == em)

    # 🔴 2026-10-27 语义变更（第二次）：日期是**起始日**，从该日筛到最新；不传=全部历史。
    #    第一次修（同日早些时候）是「不传=最新日、传了=精确单日」，仍与核账需求相反：
    #    默认看不到历史行，选日期又只能看一天。这里不再用 max(trade_date) 兜底
    #    —— 兜底会让「全部历史」永远无法通过接口表达（日期为空即被强制收窄）。
    if trade_date is not None:
        query = query.filter(OptionMarket.trade_date >= trade_date)
    # 截止日（2026-11-17 加）：前端「交易期间」区间选择器的右端点，闭区间；
    # 与起始日独立可选——只填截止日 = 从全部历史筛到该日
    if trade_date_end is not None:
        query = query.filter(OptionMarket.trade_date <= trade_date_end)

    # latest_only：只取「当前筛选范围内」最新交易日的快照（2026-10-29 加，供 T 型报价页）。
    # 为什么不用全局 latest-date 端点：某品种当日漏同步时（如 au 已同步、ETF 停在昨日），
    # 全局最新日会让该品种查询直接空 —— 品种内 MAX 才是「各品种自己最新」的正确口径。
    if latest_only:
        latest = query.with_entities(func.max(OptionMarket.trade_date)).scalar()
        if latest is None:
            return {"items": [], "total": 0, "total_is_estimated": False,
                    "limit": limit, "offset": offset}
        query = query.filter(OptionMarket.trade_date == latest)

    # latest_only 把查询收窄到「当前范围内最新日」，此时绝不能读全表总数缓存；
    # 其余任一筛选同理，只有完全无筛选才走 bds_table_stat。
    has_filter = bool(und_key or option_name or end_month or option_type
                      or contract_id or trade_date is not None
                      or trade_date_end is not None or latest_only)
    total, total_estimated = resolve_total(db, query, OptionMarket, has_filter)
    rows = (
        # trade_date 必须排最前：跨日混排先按日分组，最新在前
        query.order_by(OptionMarket.trade_date.desc(),
                       OptionInfo.product_id.asc(),
                       OptionInfo.underlying_contract_id.asc(),
                       OptionInfo.last_trade_date.asc(),
                       OptionInfo.strike.asc(),
                       OptionInfo.cp.asc(),
                       # 末位排序键用 contract_id（symbol 已不在本表、也不再返回）
                       OptionMarket.contract_id.asc())
        .offset(offset).limit(limit).all()
    )

    # 券商码：按 contract_id 批量取一次，别在循环里查库
    broker = _broker_map(db, {row.contract_id for row, _ in rows})

    items = [_market_out(row, info, broker.get(row.contract_id)) for row, info in rows]
    return {
        "items": items,
        "total": total,
        "total_is_estimated": total_estimated,
        "limit": limit,
        "offset": offset,
    }


@router.put("/option-market/{market_id}", response_model=OptionMarketOut)
def update_option_market(
    market_id: int,
    req: OptionMarketUpdate,
    db: Session = Depends(get_db),
):
    """手工修改某条期权行情（用于接口偶发取错、需人工修正）。

    只允许改「原始输入」列（价格类 + delta / 成交量 / 持仓量），**身份字段**
    （contract_id / trade_date / price_strike / source）一律不可改 —— 改了就是
    另一条事实，应删行重建。

    请求体中 **None 表示不改**，传值才覆盖。已同步时 `sync_time` 会自动刷新。
    `value_i / value_t / atm_i / ratio_*` 等衍生字段由模型钩子在 flush 前
    自动按唯一口径重算，调用方无需传。
    """
    row = db.query(OptionMarket).filter(OptionMarket.id == market_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"行情记录不存在: id={market_id}")

    # 只更新请求体中显式传值的字段（None=不改）
    update_fields = ["price", "pre_settle", "settle", "price_ud",
                     "delta_opt", "volume", "open_interest"]
    changed = False
    for field in update_fields:
        val = getattr(req, field)
        if val is not None:
            setattr(row, field, val)
            changed = True

    if not changed:
        # 没有任何字段改动也返回当前行，保持幂等
        db.refresh(row)
    else:
        row.sync_time = datetime.now()
        db.commit()
        db.refresh(row)

    # 组装响应体（复用 _market_out 逻辑：join info + broker）
    info = db.query(OptionInfo).filter(OptionInfo.contract_id == row.contract_id).first()
    broker_rows = _broker_map(db, {row.contract_id})
    broker_symbol = broker_rows.get(row.contract_id)
    return _market_out(row, info, broker_symbol)


@router.get("/option-market/latest-date")
def get_option_market_latest_date(db: Session = Depends(get_db)):
    """最新行情日期 + 各品种在该日的行数（页面默认值与新鲜度提示）。

    键名仍叫 `und_key`（前端零改动），值由 `info.(product_id, 标的)` 经品种台账换算。
    字典里查不到的行归到 `未匹配字典` 之下 —— 宁可让人看见这一格，也不要静默少算。
    """
    latest = db.query(func.max(OptionMarket.trade_date)).scalar()
    if latest is None:
        return {"latest_trade_date": None, "by_und": {}, "sync_time": None}
    rows = (
        db.query(OptionInfo.product_id, OptionInfo.underlying_contract_id,
                 func.count(OptionMarket.id), func.max(OptionMarket.sync_time))
        .join(OptionMarket, OptionMarket.contract_id == OptionInfo.contract_id)
        .filter(OptionMarket.trade_date == latest)
        .group_by(OptionInfo.product_id, OptionInfo.underlying_contract_id).all()
    )
    by_und: dict[str, int] = {}
    for pid, und, cnt, _st in rows:
        name = option_info.option_name_of(pid, und)
        key = (Config.und_key_of(name) if name else None) or f"{pid}/{und or '-'}"
        by_und[key] = by_und.get(key, 0) + int(cnt)

    total_rows = (db.query(func.count(OptionMarket.id))
                  .filter(OptionMarket.trade_date == latest).scalar() or 0)
    missing = int(total_rows) - sum(by_und.values())
    if missing > 0:
        by_und["未匹配字典"] = missing
    return {
        "latest_trade_date": latest.isoformat(),
        "by_und": by_und,
        "sync_time": max((r[3] for r in rows if r[3]), default=None),
    }


@router.get("/option-market/filters")
def get_option_market_filters(db: Session = Depends(get_db)):
    """下拉选项：品种 / 到期月 / 分组键。

    - 品种：配置清单里出现过的（清单空时回退到品种台账）
    - 到期月：**行情表里真有数据的月份**（join info 取 `expire_year_month`）。
      不用 info 全量月份，是保持「选了就有结果」的旧语义 —— 否则会把 92 个品种
      上百个到期月全铺进下拉框
    - 分组键：品种台账
    """
    cfg_names = [r[0] for r in db.query(OptionConfig.option_name).distinct().all()]
    if not cfg_names:
        cfg_names = Config.option_names()
    end_months = sorted({
        r[0] for r in db.query(OptionInfo.expire_year_month)
        .join(OptionMarket, OptionMarket.contract_id == OptionInfo.contract_id)
        .distinct().all() if r[0]
    })
    return {
        "option_names": sorted(cfg_names),
        "end_months": end_months,
        "und_keys": sorted({m["und_key"] for m in Config.option_varieties()}),
    }


@router.post("/option-market/sync", response_model=BdsSyncTaskOut)
def sync_option_market_now():
    """一键同步「配置的全部期权」（后台线程 + 任务化 + 全局互斥）。

    - 与批量同步 / 成分同步 / 估值重算**共用** `bds_sync_task` 与 `_stop_events`：
      同时跑两批会打满 akshare 请求，且 `_cleanup_zombies` 机制可直接复用。
    - 立即返回 task（status=running），前端轮询 `GET /bds/sync-tasks/{id}`。
    - `total_count` 写**组数**而不是合约张数：实际耗时在接口请求上，
      进度条必须能显示「第几组/共几组」，按行数报进度会长时间停在 0%。
    """
    db = next(get_db())
    try:
        plan = option_market.build_sync_plan()
        if plan["symbol_count"] == 0:
            raise HTTPException(status_code=400,
                                detail="配置清单为空，请先在「期权同步清单」里配置要同步的合约")

        _cleanup_zombies(db, minutes=5)
        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409,
                                detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        task = BdsSyncTask(
            scope="option_market",          # 12 字符，列宽 String(16) 之内
            scope_params={"groups": plan["groups"]},
            tables=["option-market"],
            status="running",
            total_count=plan["group_count"],
            done_count=0,
            success_count=0,
            no_data_count=0,
            error_count=0,
            progress=0,
            errors=None,
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        _stop_events[task.id] = threading.Event()
        threading.Thread(target=_run_option_market_thread,
                         args=(task.id, plan["group_count"]), daemon=True).start()
        return task
    finally:
        db.close()


def _run_option_market_thread(task_id: int, group_total: int):
    """后台线程：执行期权行情同步，逐组回写进度，收尾写 result。"""
    db = SessionLocal()
    task = db.query(BdsSyncTask).filter(BdsSyncTask.id == task_id).first()
    if task is None:
        db.close()
        return
    stop_event = _stop_events.get(task_id)

    def on_progress(done: int, total: int, label: str):
        """按「组」报进度；顺带检查停止信号，避免停不下来。"""
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError(f"用户停止（已完成 {done}/{total} 组，最后一组：{label}）")
        task.done_count = done
        task.progress = round(done / total * 100, 2) if total else 100
        db.commit()

    try:
        # start_time 必须自己写：本线程不走 _run_sync_thread 的初始化，漏写会让审计表出现
        # 「有 end_time 没有 start_time」的半截记录（历史 #167/#168/#169 三例）
        task.start_time = datetime.now()
        db.commit()

        stats = option_market.sync_option_market(on_progress=on_progress)
        errors = stats.pop("errors", []) or []
        stopped = stop_event is not None and stop_event.is_set()

        task.status = "stopped" if stopped else ("failed" if stats["group_ok"] == 0 else "done")
        task.done_count = group_total
        task.progress = 100
        # 口径：本任务 success_count = **写入行数**（与 macro_sync 任务里「项数」不同，
        # 但与该任务 result.stages[].rows 同义）——前端文案统一写「行」
        task.success_count = stats["row_insert"] + stats["row_update"]
        task.error_count = len(errors)
        # 跳过行数只留在 result.row_skip，**不再借用 no_data_count**：
        # 该列在 macro_sync / index_valuation 里分别表示「无数据项数」「未出数交易日数」，
        # 同一列三种语义会让前端把「跳过 6 行」读成「6 项无数据」
        task.no_data_count = 0
        task.errors = errors or None
        task.result = stats
        task.end_time = datetime.now()
        db.commit()
        print(f"[option-market #{task_id}] {task.status}："
              f"组 {stats['group_ok']}/{stats['group_total']}，"
              f"新增 {stats['row_insert']}、更新 {stats['row_update']}、跳过 {stats['row_skip']}")
    except Exception as e:  # noqa: BLE001
        task.status = "failed"
        task.errors = (task.errors or []) + [
            {"symbol": "", "table": "option-market",
             "message": f"线程异常: {type(e).__name__}: {e}"}]
        task.end_time = datetime.now()
        db.commit()
        print(f"[option-market #{task_id}] 失败: {e}")
    finally:
        # 期权行情已登记 bds_table_stat：无论成功/失败/停止都要刷新（失败也可能已写入部分行）。
        # 漏刷则 24h 后列表页 total 会回落 information_schema 估算并显示「≈」。
        # best-effort：缓存失败不影响已定型的任务终态，写法对齐批量同步收尾 §7。
        try:
            refreshed = refresh_table_stat(db, targets=list(task.tables or ["option-market"]))
            if refreshed:
                print(f'[option-market #{task_id}] 已重算总数缓存: {refreshed}')
        except Exception as e:  # noqa: BLE001
            db.rollback()
            print(f'[option-market #{task_id}] 重算总数缓存失败（不影响任务）: {type(e).__name__}: {e}')
        _stop_events.pop(task_id, None)
        db.close()


# ---- 同步清单 CRUD ----
#
# 🔴 2026-10-27 起，本表**只剩「同步意图」**：contract_id / broker_symbol / option_name /
#    end_month / is_enabled。原来那 7 列（cp / strike / multiplier /
#    margin_type / expiry_date / underlying_symbol / und_key）已物理删除，
#    响应体里只剩下面这些**现算后只读返回**的字段：
#        contract_id                      ← 本表实列（唯一身份，与 info 1:1）
#        symbol                           ← bds_option_info（按 contract_id join）
#        und_key                          ← Config.OPTION_VARIETIES[option_name]['und_key']
#        underlying_symbol                ← 品种表 `_opt_meta_by_name`
#        expiry_date                      ← bds_option_info.last_trade_date（10-27 五次变更加回）
#        option_type                      ← bds_option_info.cp（11-10 加回，C→call/P→put）
#        days_left                        ← 到期日 − **今天**（11-10 加回，非行情日口径）
#        strike                           ← bds_option_info.strike（11-10 二次加回，交易所原始值）
#    ⇒ `POST /option-config/backfill-spec` 已删除（没有可回填的列了）。
#    设计与验收见 `docs/bds期权合约字典方案_2026-10-27.md` §5。
#
# ⚠️ 2026-10-27 四次变更：`source` / `note` 也已物理删除（`import-holding` 下线后
#    前者恒 holding、后者恒为券商码的复述）。本表 8 列，可写的只有 broker_symbol /
#    is_enabled 两个人字段，其余全是身份与入参。
#
# ⚠️ 2026-10-27 三次变更：`cp` / `strike` / `multiplier` / `margin_type` / `expiry_date`
#    这五个派生字段**已从响应体删除**（前端「规格」列整列下线，原因见
#    `schemas.OptionConfigOut` 文档），本接口回到纯「同步意图」清单。
#    🔄 2026-11-10 例外：`cp`（→ `option_type`）与 `expiry_date`（→ `days_left`）
#    按**只读派生**重新回到响应体 —— 清单要按合约ID 看方向与「还剩几天」。
#    仍然不落库、PUT 仍然改不了，权威依旧在 `bds_option_info`。
#    🔴 `days_left` 基准是**今天**，与行情表 `days_left`（基准 = trade_date）
#    口径不同，别把两处数字对齐。
#    🔄 2026-11-10 二次变更：`strike`（→「行权价」列）也按只读派生加回，同时前端
#    「到期月」列下线 —— 到期月可由到期日推出，行权价才是选合约真正要看的。
#    ⚠️ 字典 `strike` 与行情表 `price_strike`（当日接口口径）来源不同，别强行对齐。
#    乘数 / 保证金族等其余规格要看请走 `GET /option-info`。
#
# ⚠️ 2026-10-27 二次变更：`symbol` → `contract_id`。config 的身份换成 openctp 合约ID 后，
#    ETF「跨标的同码」在结构上消失（不同标的的同码合约 contract_id 不同），
#    唯一键从 (option_name, symbol) 收回到 contract_id 单列。


def _info_map_for(rows: list[OptionConfig]) -> dict[str, Optional[dict]]:
    """批量查合约字典，返回 `{contract_id: info|None}`。

    按 `contract_id` 一次 `IN` 查询即可：它 1:1 对应一个交易所合约，不需要品种分组，
    也不会出现「同码跨标的取错行」。相比先前 `{(option_name, symbol): info}` 的二元组，
    这里少一层上下文，且字典键与表的主键同构。
    """
    got = option_info.lookup_contracts([r.contract_id for r in rows])
    return {r.contract_id: got.get(r.contract_id) for r in rows}


def _config_out(row: OptionConfig, info: Optional[dict]) -> OptionConfigOut:
    """config 行 + 字典行 → 响应体（标准码与品种级字段只读派生）。

    `info` 用来取 `symbol`、`cp`、`strike` 与 `last_trade_date`：
    - `expiry_date`（10-27 五次变更加回）：清单要看「哪天到期」；
    - `option_type`（11-10）：ETF 的 8 位数字 contract_id 不含方向，只能取字典 `cp`；
    - `days_left`（11-10）：`last_trade_date − 今天`，**基准是今天**，与行情表
      `days_left`（`last_trade_date − trade_date`）口径不同，别去对齐那个数；
    - `strike`（11-10 二次）：字典的交易所原始行权价，**不从标准码解析**（A 类调整
      合约拼出来会错），与行情表 `price_strike`（当日接口口径）来源不同。
    其余规格（multiplier）与 `margin_type` 仍不回传（后者是品种级派生）。
    """
    try:
        meta = _opt_meta_by_name(row.option_name)
    except HTTPException:
        meta = {}                       # 品种已下架：派生字段留空，不让列表整体 500
    # 字典缺该合约时三个派生值一律留空，不让整页 500（前端显示 '-'）
    expiry = info.get("last_trade_date") if info else None
    return OptionConfigOut(
        id=row.id,
        contract_id=row.contract_id,
        symbol=info["symbol"] if info else None,
        broker_symbol=row.broker_symbol,
        underlying_symbol=meta.get("underlying_symbol"),
        und_key=option_info.und_key_of(row.option_name),
        option_name=row.option_name,
        end_month=row.end_month,
        is_enabled=row.is_enabled,
        expiry_date=expiry,
        option_type=_CALL_PUT.get(info.get("cp")) if info else None,
        days_left=(expiry - date.today()).days if expiry else None,
        strike=info.get("strike") if info else None,
        create_time=row.create_time,
        update_time=row.update_time,
    )


@router.get("/option-config", response_model=List[OptionConfigOut])
def list_option_config(
    is_enabled: Optional[int] = Query(default=None, description="1=仅启用 0=仅停用"),
    db: Session = Depends(get_db),
):
    """同步清单（**到期日 → 品种 → 行权价 三键倒序**，字典缺行的排最后）。

    🔄 2026-10-27 由「品种+到期月+合约ID」改为到期日倒序：清单页已展示「到期日」列
    （join 字典的 `last_trade_date`），排序跟着展示走。

    🔄 2026-11-10 三次变更：到期日之后再加「品种、行权价」两个倒序键。清单已上线
    「行权价」列，同一到期日的合约要按品种聚组、组内按行权价从高到低排，
    实值/虚值一眼分清。三个键都是 DESC ⇒ ⚠️ **最快到期的排在最后**，
    临期续月要看末页（本次按用户指定的倒序实现；要临期在前只需把日期改 ASC）。
    到期日 / 行权价取自 outer join 的字典，品种取自 config 表；
    MySQL 无 NULLS LAST，用「IS NULL」布尔位把字典查不到的排最后、不让它们消失，
    最后用 contract_id 升序稳定兜底（同品种+到期日+行权价的 call/put 两行）。

    `symbol` 是 join `bds_option_info` 的**只读派生值**，为 None 说明字典里查不到
    这个合约（没刷新字典 / 该合约已退市被清），不是数据错误。
    11-10 起另返回 `option_type`（字典 `cp`）、`days_left`（到期日 − 今天）、
    `strike`（字典行权价）三个只读派生值；⚠️ `days_left` 与行情表同名列口径不同
    （那边基准是 `trade_date`），`strike` 与 `price_strike` 来源也不同。
    其余规格（乘数 / 保证金族）要看请用 `GET /option-info`。
    """
    query = (db.query(OptionConfig)
             .outerjoin(OptionInfo, OptionInfo.contract_id == OptionConfig.contract_id))
    if is_enabled is not None:
        query = query.filter(OptionConfig.is_enabled == is_enabled)
    # 三键倒序（11-10）：到期日 DESC → 品种 DESC → 行权价 DESC。
    # 布尔位把「字典查不到（last_trade_date IS NULL）」顶到最后；
    # DECIMAL 的 NULL 在 MySQL DESC 下本就排最后，不必再兜一层。
    # 末尾 contract_id ASC 只做稳定兜底：同品种+到期日+行权价还有 call/put 两行。
    rows = query.order_by(OptionInfo.last_trade_date.is_(None).asc(),
                          OptionInfo.last_trade_date.desc(),
                          OptionConfig.option_name.desc(),
                          OptionInfo.strike.desc(),
                          OptionConfig.contract_id.asc()).all()
    infos = _info_map_for(rows)
    return [_config_out(r, infos.get(r.contract_id)) for r in rows]


@router.post("/option-config", response_model=OptionConfigOut)
def create_option_config(req: OptionConfigCreate, db: Session = Depends(get_db)):
    """新增同步配置：合约必须先在 `bds_option_info` 里查得到。

    🔴 **不再接受手工拼码**（方案 §5.4）。10-26 那次「ETF symbol 多 6 位」事故的根因
    就是 `normalize_symbol()` 对 `SHQQ.` 前缀有专门保护、会原样返回 `SHQQ.10012562`，
    于是清单里存了一个永远匹配不上行情的码。现在改成「从字典里选合约」，
    整类拼写错误在结构上不可能再发生。

    两种入参写法（`contract_id` 优先）：

    - `{"contract_id": "10012562", "option_name": "南方中证500ETF期权"}` ← 推荐
    - `{"symbol": "P2611M06250", "option_name": "南方中证500ETF期权"}`
      （ETF 标准码跨标的会撞，`option_name` **必须**带，否则可能取到别的标的）

    `end_month` 留空时按字典的 `expire_year_month` 自动推；商品期权恒 `ALL`。
    """
    meta = _opt_meta_by_name(req.option_name)          # 品种表校验（未知品种 400）
    if option_info.resolve(req.option_name) is None:
        raise HTTPException(
            status_code=400,
            detail=f"品种「{req.option_name}」未在品种台账（Config.OPTION_VARIETIES）登记，"
                   f"无法确定 und_key / 保证金公式族。加品种见 option_info.py 的「三步」说明")

    # ---- ① 在字典里解析合约：合同必须真实存在 ----
    if req.contract_id:
        info = option_info.lookup_contract(req.contract_id)
        if info is None:
            raise HTTPException(
                status_code=400,
                detail=f"合约字典里没有 contract_id={req.contract_id}，"
                       f"请先刷新合约字典（批量同步勾选「期权合约字典」）")
        owner = option_info.option_name_of(info["product_id"], info["underlying_contract_id"])
        if owner != req.option_name:
            raise HTTPException(
                status_code=400,
                detail=f"contract_id={req.contract_id} 属于「{owner}」，"
                       f"与传入的「{req.option_name}」不符")
    else:
        if not req.symbol:
            raise HTTPException(
                status_code=400,
                detail="必须给 contract_id 或 symbol（推荐 contract_id：从合约字典页勾选）")
        sym = option_market.normalize_symbol(req.symbol)
        if not sym:
            raise HTTPException(status_code=400, detail="symbol 不能为空")
        info = option_info.lookup_symbols([sym], option_name=req.option_name).get(sym)
        if info is None:
            raise HTTPException(
                status_code=400,
                detail=f"合约字典里查不到 {sym}（品种={req.option_name}），"
                       f"请先刷新合约字典（批量同步勾选「期权合约字典」）")

    # ---- ② end_month：商品恒 ALL，其余留空按字典到期年月推 ----
    if meta["option_type"] == "商品期权":
        end_month = "ALL"          # 接口一次返回全部到期月，填实际月份会造成误解
    else:
        end_month = req.end_month or info["expire_year_month"]
        if not end_month:
            raise HTTPException(
                status_code=400,
                detail=f"{req.option_name} 必须指定 end_month，且字典里也没有到期年月")
        if len(end_month) != 6 or not end_month.isdigit():
            raise HTTPException(
                status_code=400, detail=f"end_month 格式应为 YYYYMM：{end_month}")

    # ---- ③ 去重：按 contract_id（单列唯一），不再需要品种上下文 ----
    cid = info["contract_id"]
    exists = db.query(OptionConfig).filter(OptionConfig.contract_id == cid).first()
    if exists:
        raise HTTPException(
            status_code=400,
            detail=f"该合约已在清单里：{info['symbol']}（contract_id={cid}，"
                   f"品种 {exists.option_name}）")

    row = OptionConfig(
        contract_id=cid,
        broker_symbol=req.broker_symbol,
        option_name=req.option_name,
        end_month=end_month,
        is_enabled=req.is_enabled,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _config_out(row, info)


@router.put("/option-config/{cfg_id}", response_model=OptionConfigOut)
def update_option_config(cfg_id: int, req: OptionConfigUpdate, db: Session = Depends(get_db)):
    """改人工列（券商码 / 启用开关）。**别的什么都改不了**。

    - 身份字段（`contract_id` / `option_name` / `end_month`）：改了就是另一个合约
      ⇒ 先 DELETE 再 POST，别在原地改
    - 规格字段（`cp` / `strike` / `multiplier` / `margin_type` / `expiry_date`）：
      **本表物理上没有这些列，PUT 一律改不了**。权威在 `bds_option_info`，
      要修它只有一条路——刷新字典（批量同步的 `option_info` 段）。人工修正恰是历史上
      填错到期日的成因（`au2612P840` 手填 11-23，权威值 11-24），这条通道已关闭。
      11-10 起响应体只读返回 `option_type` / `days_left` / `strike` 三个派生值，同样不可改。

    `broker_symbol` 原先只能新增时写死，写错只能删行重建；现在可改，**传空串即清空**。
    ⚠️ 清空它等于让该合约**退出风险情景推演**（`risk_scenario` 用券商码匹配账单持仓，
    匹配不上直接 raise），不是"少个备注"。

    ⚠️ **一律 None 视为「不改」**，绝不做全字段覆盖 —— 前端只改一个字段就只发一个，
    否则会把没传的列清空（这是 PUT 全字段覆盖踩过的坑）。
    """
    row = db.query(OptionConfig).filter(OptionConfig.id == cfg_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"配置不存在：{cfg_id}")
    if req.broker_symbol is not None:
        # 空串不等于 None：None 已经表示「不改」，清空必须有另一种表达方式
        row.broker_symbol = req.broker_symbol.strip() or None
    if req.is_enabled is not None:
        row.is_enabled = req.is_enabled
    db.commit()
    db.refresh(row)
    return _config_out(row, _info_map_for([row]).get(row.contract_id))


@router.delete("/option-config/{cfg_id}")
def delete_option_config(cfg_id: int, db: Session = Depends(get_db)):
    """删除配置。**不删行情**——行情是事实数据，删配置只影响后续同步范围。"""
    row = db.query(OptionConfig).filter(OptionConfig.id == cfg_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"配置不存在：{cfg_id}")
    db.delete(row)
    db.commit()
    return {"status": "ok", "message": f"已删除配置 {row.contract_id}（行情历史保留）"}


# ============================================================================
# 串联同步（/batch-sync 页面「串联同步」卡片，2026-11-22 方案）
#
# 需求：页面 7 张同步卡片原本各自启动独立进程且全局互斥，跑完一张要手动启动下一张；
#      改为单条后端链任务按固定依赖顺序依次执行用户勾选的卡片，关页面/刷新不中断。
#
# 设计（用户定稿）：
# - 后端编排：POST /bds/run/chained-sync 建一条 scope='chained_sync' 链任务行，
#   链线程逐卡「建子任务行 + 内联执行」——子任务行与单卡启动完全同构，
#   各卡片前端进度面板零改动即可认领展示；链行只记编排进度（result.cards）。
# - 失败继续：某卡校验失败/执行失败/被停不影响后续卡，仅链级停止中断整链。
# - 固定依赖顺序 CHAIN_CARD_ORDER（宏观→批量→成分→财务聚合→估值重算→
#   分位落盘→最新截面），估值分位卡片「必须最后跑」的依赖序由顺序保证。
# - 跨模块卡片经 CHAIN_CARD_RUNNERS 注册表依赖倒置（bds router 注册 bds 域 6 卡，
#   bills router 注册 bills_import，irs router 注册 um_pct_latest——bills/irs
#   依赖 bds 合规，规则 4.12），未注册显式报错禁止静默跳过（与 STAGE_RUNNERS 同规则）。
# - 心跳防僵尸：链行在单卡长执行期间可能 >5 分钟不更新，会被 cleanup_zombies
#   误杀（列表页/其它启动端点都会触发清理）——链线程起 daemon 心跳定期 touch 链行。
# ============================================================================

# 固定依赖顺序（链单元，非页面卡片数：宏观卡拆为 macro_sync + bills_import 两个单元）
CHAIN_CARD_ORDER = [
    "macro_sync",       # 宏观与基础数据（stages 减去 bills_import）
    "bills_import",     # 交易明细批量导入（宏观卡勾选时紧跟其后，对齐前端接续语义）
    "batch_sync",       # 财务及行情批量同步
    "index_backfill",   # 指数成分股同步/回填
    "index_fund_agg",   # 指数成分股财务聚合
    "index_valuation",  # 指数估值重算
    "valuation_pct",    # 估值分位按日落盘
    "um_pct_latest",    # 标的监测最新分位刷新
]


def _chain_heartbeat(chain_id: int, stop_event: Optional[threading.Event],
                     interval: float = 60.0):
    """链行心跳：每 60s touch 一次 update_time，防 cleanup_zombies 把「单卡长执行、
    链行不动」误判为僵尸（GET /sync-tasks 等都会触发清理）。链停止或终态后退出。"""
    while True:
        if stop_event is not None and stop_event.wait(interval):
            return  # 链停止信号已置位 → 心跳退出
        s = SessionLocal()
        try:
            t = s.query(BdsSyncTask).get(chain_id)
            if t is None or t.status not in ("running", "pending"):
                return
            t.update_time = datetime.now()
            s.commit()
        except Exception as e:  # noqa: BLE001
            s.rollback()
            print(f"[chained-sync #{chain_id}] 心跳 touch 失败（不中断）: {type(e).__name__}: {e}")
        finally:
            s.close()


def _update_chain_progress(db: Session, chain_id: int,
                           card_results: list, current_card: Optional[str]):
    """链行进度推进：done_count=已跑完卡片数，progress=百分比，result.cards 全量覆盖。

    每次赋新 dict 而非原地改（JSON 列检测不到内嵌 list 的原地变更）。
    """
    chain = db.query(BdsSyncTask).get(chain_id)
    total = chain.total_count or 0
    chain.done_count = len(card_results)
    chain.progress = round(len(card_results) / total * 100, 2) if total else 100
    chain.result = {"cards": card_results, "current_card": current_card}
    db.commit()


def _read_child_result(db: Session, card: str, child_id: Optional[int]) -> dict:
    """回读子任务行终态 → 链行 result.cards 的一个条目。"""
    if child_id is None:
        return {"card": card, "task_id": None, "status": "failed",
                "done": 0, "total": 0, "success": 0, "error": 0, "message": None}
    t = db.query(BdsSyncTask).get(child_id)
    if t is None:
        return {"card": card, "task_id": None, "status": "failed",
                "done": 0, "total": 0, "success": 0, "error": 0,
                "message": f"子任务 #{child_id} 行丢失"}
    # 错误摘要取最后一条 message（errors 为 list[dict]，含 symbol/table/message）
    msg = None
    if isinstance(t.errors, list) and t.errors:
        last = t.errors[-1]
        msg = last.get("message") if isinstance(last, dict) else str(last)
    return {"card": card, "task_id": t.id, "status": t.status,
            "done": t.done_count or 0, "total": t.total_count or 0,
            "success": t.success_count or 0, "error": t.error_count or 0,
            "message": msg}


def _run_chained_sync_thread(chain_id: int, cards: list, params_map: dict):
    """链线程：按固定顺序逐卡执行（内联调用，不开新线程），失败继续。

    每张卡作为独立子任务行执行（与单卡启动完全同构）；执行器抛异常（校验/建任务
    失败）由这里捕获记该卡 failed 并继续。链行终态：stopped / failed（有卡失败）/
    done（全部成功）。
    """
    stop_event = _stop_events.get(chain_id)
    threading.Thread(target=_chain_heartbeat, args=(chain_id, stop_event), daemon=True).start()

    card_results: list = []
    db = SessionLocal()
    try:
        chain = db.query(BdsSyncTask).get(chain_id)
        if chain is None:
            return
        chain.status = "running"
        chain.start_time = datetime.now()
        chain.result = {"cards": card_results, "current_card": None}
        db.commit()

        stopped = False
        for card in cards:
            # 链停止检查：卡间生效（当前卡内部的停止由链停止端点联动子卡完成）
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break

            runner = get_chain_card_runner(card)
            if runner is None:
                # 🔴 未注册显式报错记失败，禁止静默跳过（与 STAGE_RUNNERS 同规则）
                card_results.append({
                    "card": card, "task_id": None, "status": "failed",
                    "done": 0, "total": 0, "success": 0, "error": 0,
                    "message": f"链卡片执行器未注册：{card}（router 加载顺序或模块缺失）",
                })
                _update_chain_progress(db, chain_id, card_results, card)
                continue

            chain.result = {"cards": card_results, "current_card": card}
            db.commit()
            child_id = None
            try:
                child_id = runner(params_map.get(card, {}))
            except Exception as e:  # noqa: BLE001
                card_results.append({
                    "card": card, "task_id": None, "status": "failed",
                    "done": 0, "total": 0, "success": 0, "error": 0,
                    "message": f"{type(e).__name__}: {e}",
                })
                _update_chain_progress(db, chain_id, card_results, card)
                continue

            # 回读子任务终态（读前必 commit：REPEATABLE READ 下新事务才能看到子行最终提交）
            card_results.append(_read_child_result(db, card, child_id))
            _update_chain_progress(db, chain_id, card_results, card)

        if stopped:
            chain.status = "stopped"
        elif any(r["status"] == "failed" for r in card_results):
            chain.status = "failed"
        else:
            chain.status = "done"
        chain.done_count = len(card_results)
        chain.progress = 100
        chain.result = {"cards": card_results, "current_card": None}
        chain.end_time = datetime.now()
        db.commit()
        print(f"[chained-sync #{chain_id}] {chain.status}："
              f"{len(card_results)}/{len(cards)} 卡完成"
              + ("（链停止提前终止）" if stopped else ""))
    except Exception as e:  # noqa: BLE001
        db.rollback()
        # 兜底：链线程自身异常也要落终态，避免永久 running（僵尸清理 5 分钟再兜一层）
        try:
            s2 = SessionLocal()
            t2 = s2.query(BdsSyncTask).get(chain_id)
            if t2 is not None:
                t2.status = "failed"
                t2.errors = (t2.errors or []) + [{
                    "symbol": "", "table": "chained-sync",
                    "message": f"链线程异常: {type(e).__name__}: {e}"}]
                t2.end_time = datetime.now()
                s2.commit()
                s2.close()
        except Exception:  # noqa: BLE001
            pass
        print(f"[chained-sync #{chain_id}] 链线程异常: {e}")
    finally:
        _stop_events.pop(chain_id, None)
        db.close()


# ---- bds 域链卡片执行器（建任务辅助函数复用各启动端点抽取的版本）----
# 约定：fn(params: dict) -> 子任务 id；校验/建任务失败抛异常由链线程记 failed。


def _run_macro_sync_card(params: dict) -> int:
    """链卡片：宏观与基础数据同步（建任务行 + 内联执行，不开线程）。"""
    req = MacroSyncRequest(**params)
    db = SessionLocal()
    try:
        task = _create_macro_sync_task(db, req.stages or [])
        _stop_events[task.id] = threading.Event()
        _run_sync_thread(task.id, task.tables)
        return task.id
    finally:
        db.close()


def _run_batch_sync_card(params: dict) -> int:
    """链卡片：财务及行情批量同步。"""
    req = BatchSyncRequest(**params)
    db = SessionLocal()
    try:
        task = _create_batch_sync_task(db, req)
        _stop_events[task.id] = threading.Event()
        _run_batch_sync_thread(task.id, req)
        return task.id
    finally:
        db.close()


def _run_index_backfill_card(params: dict) -> int:
    """链卡片：指数成分股同步/回填。"""
    req = IndexConstituentSyncRequest(**params)
    plan = plan_index_constituent_backfill(req.index_codes, req.start_date)  # ValueError → 链记失败
    db = SessionLocal()
    try:
        task = _create_index_backfill_task(db, req, plan)
        _stop_events[task.id] = threading.Event()
        _run_constituent_thread(task.id, [p["code"] for p in plan["per_index"]], req.start_date)
        return task.id
    finally:
        db.close()


def _run_index_fund_agg_card(params: dict) -> int:
    """链卡片：指数成分股财务聚合。"""
    req = IndexFundAggSyncRequest(**params)
    codes = list(dict.fromkeys((c or "").strip() for c in req.index_codes if c and c.strip()))
    if not codes:
        raise ValueError("index_codes 不能为空，至少选择一个指数")
    unknown = [c for c in codes if c not in Config.INDEX_CODE]
    if unknown:
        raise ValueError(f"未知指数代码：{unknown}")
    db = SessionLocal()
    try:
        task = _create_index_fund_agg_task(db, codes, req.start_date)
        _stop_events[task.id] = threading.Event()
        _run_index_fund_agg_thread(task.id, codes, req.start_date)
        return task.id
    finally:
        db.close()


def _run_index_valuation_card(params: dict) -> int:
    """链卡片：指数估值重算。"""
    req = IndexValuationSyncRequest(**params)
    plan = _validate_index_valuation_req(req)
    db = SessionLocal()
    try:
        task = _create_index_valuation_task(db, req, plan)
        _stop_events[task.id] = threading.Event()
        _run_valuation_thread(task.id, plan, req.start_date, req.end_date, req.with_median)
        return task.id
    finally:
        db.close()


def _run_valuation_pct_card(params: dict) -> int:
    """链卡片：估值分位按日落盘重算。"""
    req = ValuationPctSyncRequest(**params)
    p = _validate_valuation_pct_req(req)
    db = SessionLocal()
    try:
        task = _create_valuation_pct_task(db, req, p)
        _stop_events[task.id] = threading.Event()
        # 与端点同口径：线程收原始 subjects / 范围档 spec 而非 plan 展开值（P0-1 prune 语义）
        _run_valuation_pct_thread(task.id, req.mode, req.subjects, req.from_date,
                                  p["total_count"], req.prune_orphans,
                                  req.scope, req.industry, req.trading_status)
        return task.id
    finally:
        db.close()


register_chain_card_runner("macro_sync", _run_macro_sync_card)
register_chain_card_runner("batch_sync", _run_batch_sync_card)
register_chain_card_runner("index_backfill", _run_index_backfill_card)
register_chain_card_runner("index_fund_agg", _run_index_fund_agg_card)
register_chain_card_runner("index_valuation", _run_index_valuation_card)
register_chain_card_runner("valuation_pct", _run_valuation_pct_card)


@router.post("/run/chained-sync", response_model=BdsSyncTaskOut)
def run_chained_sync(req: ChainSyncRequest):
    """启动串联同步链（后台线程按固定依赖顺序逐卡执行），返回链任务供轮询。

    请求体：`{"cards": [{"card": "<卡片标识>", "params": {...}}, ...]}`；
    后端按 CHAIN_CARD_ORDER 固定依赖顺序执行，忽略入参数组顺序；空清单/未知卡 → 400。

    - 每张卡作为独立子任务行（bds_sync_task 一行）串行执行，失败继续；
      链行 result.cards 记各卡结果（card/task_id/status/done/total/success/error/message）。
    - 互斥：与其它启动端点同口径（有 running 则 409）；链运行期间子任务 running
      同样让其它端点 409，全局互斥语义自然保持。
    - 停止：POST /bds/stop/batch-sync?task_id=<链id>——停当前卡（项间生效）并终止剩余。
    """
    db = next(get_db())
    try:
        picked = {c.card: (c.params or {}) for c in (req.cards or [])}
        unknown = set(picked) - set(CHAIN_CARD_ORDER)
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"未知卡片: {sorted(unknown)}（合法: {CHAIN_CARD_ORDER}）")
        # 固定依赖顺序，忽略入参数组顺序
        cards = [c for c in CHAIN_CARD_ORDER if c in picked]
        if not cards:
            raise HTTPException(status_code=400, detail="cards 不能为空（至少选择一张卡片）")

        # 僵尸清理 + 互斥检查（与其它启动端点同一口径）
        _cleanup_zombies(db, minutes=5)
        running = db.query(BdsSyncTask).filter(BdsSyncTask.status == "running").first()
        if running:
            raise HTTPException(status_code=409,
                                detail=f"已有进行中的任务 #{running.id}，请等待完成后再启动")

        task = BdsSyncTask(
            scope="chained_sync",           # 12 字符 ≤ String(16)
            scope_params={"cards": cards, "params": picked},
            tables=["chained-sync"],
            mark_synced=0,
            trading_status="trading",
            max_symbols=0,
            status="pending",
            total_count=len(cards),
            done_count=0,
            success_count=0,
            no_data_count=0,
            error_count=0,
            progress=0,
            errors=None,
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        _stop_events[task.id] = threading.Event()
        threading.Thread(target=_run_chained_sync_thread,
                         args=(task.id, cards, picked), daemon=True).start()
        return task
    finally:
        db.close()
