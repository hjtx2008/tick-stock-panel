"""缠论 HTTP 接口 (M1)。

契约见 docs/chan-theory-spec.md §5.2。

三条纪律:
1. **薄层**: 这里只做参数校验、数据取数、结果序列化; 全部算法在 ``core.py``。
2. **复用既有数据读取**: 日 K 走 ``repository.get_daily_asset``, 复权因子走
   DuckDB 视图 ``adj_factor`` / ``adj_factor_etf`` —— 不另建一套 parquet 读取。
3. **fail-closed**: 未实现的级别返回 501, 数据不足返回 ``status=insufficient_data``,
   不返回空数组冒充「没有信号」。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.custom.chan.core import (
    ChanLevel,
    ChanParams,
    ChanStructure,
    analyze_level,
)
from app.custom.chan.nested import NESTED_LEVELS, NestedNode, build_nested
from app.custom.chan.screener import (
    ChanScreenConditions,
    ChanScreenQuery,
    market_window_dates,
    scan_market,
)
from app.extensions import ExtensionContext

# 由 startup(context) 注入 (扩展契约: setup() 阶段拿不到运行时上下文)
_CONTEXT: ExtensionContext | None = None

# 交易日 ≈ 日历日 * 1.45 (含周末); 再留一点缓冲
_CALENDAR_PER_TRADING_DAY = 1.5
_MIN_BARS = 30
# 日线缠论结构统一在最近 ANALYSIS_DAYS 个交易日上计算 (2026-12-26)。
# ``days`` 参数 (120 / 250 / 500) 只决定显示范围, 不再决定计算样本:
# 先裁样本再计算时, 样本开头切在旧中枢中间会改变后面的中枢划分与买卖点
# (例: 603893.SH 2026-11-23 的三买, 500 日有、250 日没有)。
ANALYSIS_DAYS = 750
# days 参数上限 = 计算样本长度 (前端请求结构 / 选股时直接传 750)
_MAX_DAYS = ANALYSIS_DAYS

router = APIRouter(prefix="/api/chan", tags=["chan"])


def bind_context(context: ExtensionContext) -> None:
    """绑定运行时上下文 (startup 钩子调用)。"""
    global _CONTEXT
    _CONTEXT = context


def _repository():
    if _CONTEXT is None:
        raise HTTPException(status_code=503, detail="缠论扩展上下文尚未初始化")
    return _CONTEXT.repository


def _parse_anchor(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"adj_anchor_date 非法: {raw}") from exc


def _load_bars(repo, symbol: str, days: int | None) -> tuple[pl.DataFrame, str]:
    """取原始价日 K (raw_high/raw_low/raw_close 优先, 缺失时退回复权价列)。

    ``days=None``: 取该标的全部历史 (周线 / 月线用)。
    """
    asset_type = repo.resolve_asset_type(symbol)
    # 样本窗口 = 全市场最近 days 个交易日 (与选股器 scan_market 同一窗口):
    # 停牌股在窗口内的 K 线会少于 days 根, 但结构与选股结论一致。
    window = (
        market_window_dates(repo.store.data_dir / "kline_daily_enriched", days)
        if days is not None
        else []
    )
    if days is None:
        start, end = date(1990, 1, 1), repo.enriched_latest_date() or date.today()
    elif window:
        start, end = date.fromisoformat(window[0]), date.fromisoformat(window[-1])
    else:
        # 无股票交易日历 (仅有 ETF/指数数据等) → 退回按该标的自身最近 days 根
        end = repo.enriched_latest_date() or date.today()
        start = end - timedelta(days=int(days * _CALENDAR_PER_TRADING_DAY) + 30)

    wanted = ["date", "raw_high", "raw_low", "raw_close", "high", "low", "close", "volume"]
    df = repo.get_daily_asset(asset_type, symbol, start, end, columns=wanted)
    if df is None or df.is_empty():
        raise HTTPException(status_code=404, detail=f"没有 {symbol} 的日 K 数据")

    have = set(df.columns)
    if "raw_high" not in have or "raw_low" not in have or "raw_close" not in have:
        # ETF / 指数的 enriched 表可能没有 raw_* 列 → 用复权价当原始价
        if not {"high", "low", "close"} <= have:
            raise HTTPException(status_code=404, detail=f"{symbol} 缺少可用价格列")
        df = df.with_columns(
            [
                pl.col("high").alias("raw_high"),
                pl.col("low").alias("raw_low"),
                pl.col("close").alias("raw_close"),
            ]
        )
    # volume: 背驰的成交量力度 (czsc 口径); 缺列时 core 只按价差与长度判定并给出告警
    keep = ["date", "raw_high", "raw_low", "raw_close"] + (["volume"] if "volume" in have else [])
    df = df.select(keep).sort("date")
    # days 是**交易日数**: 日历窗口只是取数范围, 这里裁剪到最近 N 个交易日
    if days is not None and df.height > days:
        df = df.tail(days)
    return df, asset_type


def _load_factors(repo, symbol: str, asset_type: str) -> pl.DataFrame:
    """取该标的的除权因子序列 (事件型 ex_factor, 非累积)。"""
    view = "adj_factor_etf" if asset_type == "etf" else "adj_factor"
    try:
        rows = repo.execute_all(
            f"SELECT trade_date, ex_factor FROM {view} WHERE symbol = ?",
            [symbol],
        )
    except Exception:
        return pl.DataFrame()
    if not rows:
        return pl.DataFrame()
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(rows),
            "trade_date": [r[0] for r in rows],
            "ex_factor": [float(r[1]) for r in rows],
        }
    )


_SUPPORTED_LEVELS = (ChanLevel.DAY, ChanLevel.WEEK, ChanLevel.MONTH)


def _parse_level(level: str) -> ChanLevel:
    try:
        lv = ChanLevel(level)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"未知级别: {level}") from exc
    if lv not in _SUPPORTED_LEVELS:
        raise HTTPException(
            status_code=501,
            detail=f"级别 {level} 尚未实现 (当前支持 {', '.join(x.value for x in _SUPPORTED_LEVELS)})",
        )
    return lv


def _fractal_payload(f) -> dict:
    return {
        "kind": f.kind,
        "date": f.date,
        "price": round(f.price, 6),
        "bar_index": f.bar_index,
        "confirmed_date": f.confirmed_date,
    }


def _stroke_payload(s) -> dict:
    return {
        "direction": s.direction,
        "start_date": s.start.date,
        "end_date": s.end.date,
        "start_price": round(s.start.price, 6),
        "end_price": round(s.end.price, 6),
        "k_count": s.k_count,
        "amplitude": round(s.amplitude, 6),
        "strength": round(s.strength, 6),
        "confirmed_date": s.confirmed_date,
    }


def _segment_payload(s) -> dict:
    return {
        "direction": s.direction,
        "start_date": s.start_date,
        "end_date": s.end_date,
        "start_price": round(s.start_price, 6),
        "end_price": round(s.end_price, 6),
        "stroke_count": s.stroke_count,
        "k_count": s.k_count,
        "amplitude": round(s.amplitude, 6),
        "strength": round(s.strength, 6),
        "confirmed_date": s.confirmed_date,
        "confirmed": s.confirmed,
    }


def _pivot_payload(p) -> dict:
    return {
        "direction": p.direction,
        "zg": round(p.zg, 6),
        "zd": round(p.zd, 6),
        "start_date": p.start_date,
        "end_date": p.end_date,
        "stroke_count": p.stroke_count,
        "nested_level": p.nested_level,
        "confirmed_date": p.end_date,
    }


def _segment_divergence_payload(d, segments) -> dict:
    """段背驰标记 (段级别)。

    与笔背驰同构, 但比较单元是线段 —— ``segment_index`` 是**线段下标**。
    """
    cur = segments[d.segment_index]
    return {
        "segment_index": d.segment_index,
        "prev_index": d.prev_index,
        "date": cur.end_date,
        "price": round(cur.end_price, 6),
        "direction": cur.direction,
        "diverged": d.diverged,
        "scope": d.scope,
        "detail": d.detail(segments),
    }


def _signal_payload(s) -> dict:
    return {
        "kind": s.kind,
        "label": s.label,
        "date": s.date,
        "price": round(s.price, 6),
        "bar_index": s.bar_index,
        "confirmed_date": s.confirmed_date,
        "detail": s.detail,
    }


def _divergence_payload(d, strokes) -> dict:
    """背驰标记。

    ``diverged=False`` 的候选也一并吐出 (带 ``diverged`` 标志), 便于前端
    区分「力度衰减但未满足完整判据」与「确认背驰」。
    """
    cur = strokes[d.stroke_index]
    return {
        "stroke_index": d.stroke_index,
        "prev_index": d.prev_index,
        "date": cur.end.date,
        "price": round(cur.end.price, 6),
        "direction": cur.direction,
        "diverged": d.diverged,
        "scope": d.scope,
        "detail": d.detail(strokes),
    }


def _serialize(structure: ChanStructure, include: set[str]) -> dict:
    payload: dict = {
        "symbol": structure.symbol,
        "price_mode": structure.price_mode,
        "adj_anchor_date": structure.adj_anchor_date,
        "level": structure.level.value,
        "as_of": structure.dates[-1] if structure.dates else None,
        "dates": structure.dates,
        "closes": [round(c, 6) for c in structure.closes],
        "raw_closes": [round(c, 6) for c in structure.raw_closes],
        "summary": structure.summary(),
        "warnings": structure.warnings,
    }
    if "structure" in include:
        payload["fractals"] = [_fractal_payload(f) for f in structure.fractals]
        payload["strokes"] = [_stroke_payload(s) for s in structure.strokes]
        payload["segments"] = [_segment_payload(s) for s in structure.segments]
        payload["pivots"] = [_pivot_payload(p) for p in structure.pivots]
        payload["segment_pivots"] = [
            _pivot_payload(p) for p in structure.segment_pivots
        ]
    if "signals" in include:
        payload["signals"] = [_signal_payload(s) for s in structure.signals]
    if "divergences" in include:
        payload["divergences"] = [
            _divergence_payload(d, structure.strokes) for d in structure.divergences
        ]
        payload["segment_divergences"] = [
            _segment_divergence_payload(d, structure.segments)
            for d in structure.segment_divergences
        ]
    return payload


@router.get("/structure")
def get_structure(
    symbol: str = Query(..., min_length=4, max_length=16),
    days: int = Query(250, ge=30, le=_MAX_DAYS),
    price_mode: str = Query("qfq"),
    adj_anchor_date: str | None = Query(None),
    level: str = Query("1d"),
    include: str = Query("structure,signals,divergences"),
) -> dict:
    """缠论结构分析。

    ``price_mode``: qfq(默认) / raw / hfq —— 复权口径, 响应回显实际锚点。
    ``level``: 1d / 1w / 1M。周线、月线由日线先复权再合成, 取**全部历史**
    (``days`` 只对日线生效); 分钟级别返回 501 (fail-closed)。
    """
    lv = _parse_level(level)
    if price_mode not in ("qfq", "raw", "hfq"):
        raise HTTPException(status_code=400, detail=f"未知 price_mode: {price_mode}")

    repo = _repository()
    bars, asset_type = _load_bars(repo, symbol, ANALYSIS_DAYS if lv == ChanLevel.DAY else None)
    factors = _load_factors(repo, symbol, asset_type)

    params = ChanParams(
        level=lv,
        price_mode=price_mode,  # type: ignore[arg-type]
        adj_anchor_date=_parse_anchor(adj_anchor_date),
    )
    try:
        structure = analyze_level(bars, params, factors=factors, symbol=symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    include_set = {part.strip() for part in include.split(",") if part.strip()}
    payload = _serialize(structure, include_set)
    payload["asset_type"] = asset_type
    payload["analysis_days"] = ANALYSIS_DAYS if lv == ChanLevel.DAY else None
    payload["view_days"] = days if lv == ChanLevel.DAY else None
    payload["view_from"] = _view_from(repo, structure.dates, days) if lv == ChanLevel.DAY else None
    if len(structure.dates) < _MIN_BARS:
        payload["summary"]["status"] = "insufficient_data"
    return payload


def _view_from(repo, dates: list[str], days: int) -> str | None:
    """显示范围起点: 全市场最近 ``days`` 个交易日的第一天 (与旧版样本起点同一口径)。

    取不到交易日历时退回该标的自身最近 ``days`` 根。
    """
    if not dates:
        return None
    window = market_window_dates(repo.store.data_dir / "kline_daily_enriched", days)
    if window:
        return max(window[0], dates[0])
    return dates[max(0, len(dates) - days)]


def _nested_node_payload(node: NestedNode) -> dict:
    return {
        "level": node.level.value,
        "direction": node.direction,
        "scope": node.scope,
        "stroke_index": node.stroke_index,
        "start_date": node.start_date,
        "end_date": node.end_date,
        "start_price": round(node.start_price, 6),
        "end_price": round(node.end_price, 6),
        "depth": node.depth(),
        "next_level_covered": node.next_level_covered,
        "children": [_nested_node_payload(c) for c in node.children],
    }


@router.get("/nested")
def get_nested(
    symbol: str = Query(..., min_length=4, max_length=16),
    days: int = Query(250, ge=30, le=_MAX_DAYS),
    price_mode: str = Query("qfq"),
) -> dict:
    """区间套: 月线 → 周线 → 日线 逐级套背驰 (只展示, 不进选股与信号)。

    周线、月线取全部历史; 日线在最近 ``ANALYSIS_DAYS`` 个交易日上计算 (与日线结构页同口径),
    ``days`` 只是显示范围。
    ``higher_strokes`` 供日线图叠加高级别笔; ``chains`` 为各条链的根节点。
    """
    if price_mode not in ("qfq", "raw", "hfq"):
        raise HTTPException(status_code=400, detail=f"未知 price_mode: {price_mode}")

    repo = _repository()
    full, asset_type = _load_bars(repo, symbol, None)
    factors = _load_factors(repo, symbol, asset_type)
    # 日线与结构页同口径: 在最近 ANALYSIS_DAYS 个交易日上计算 (days 只是显示范围)
    window = market_window_dates(repo.store.data_dir / "kline_daily_enriched", ANALYSIS_DAYS)
    daily = (
        full.filter(pl.col("date").cast(pl.Utf8) >= window[0]) if window else full.tail(ANALYSIS_DAYS)
    )

    structures: dict[ChanLevel, ChanStructure] = {}
    summary: dict[str, dict] = {}
    for lv in NESTED_LEVELS:
        params = ChanParams(level=lv, price_mode=price_mode)  # type: ignore[arg-type]
        try:
            st = analyze_level(daily if lv == ChanLevel.DAY else full, params,
                               factors=factors, symbol=symbol)
        except ValueError as exc:
            summary[lv.value] = {"status": "insufficient_data", "detail": str(exc)}
            continue
        structures[lv] = st
        summary[lv.value] = {
            "status": "ok" if st.strokes else "insufficient_data",
            "bar_count": len(st.dates),
            "first_date": st.dates[0] if st.dates else None,
            "last_date": st.dates[-1] if st.dates else None,
            "stroke_count": len(st.strokes),
            "divergence_count": sum(1 for d in st.divergences if d.diverged),
        }

    chains = build_nested(structures)
    return {
        "symbol": symbol,
        "asset_type": asset_type,
        "price_mode": price_mode,
        "days": days,
        "levels": summary,
        "higher_strokes": {
            lv.value: [_stroke_payload(s) for s in structures[lv].strokes]
            for lv in (ChanLevel.MONTH, ChanLevel.WEEK)
            if lv in structures
        },
        "chains": [_nested_node_payload(n) for n in chains],
    }


# ================================================================
# 定时选股方案 (每天定时扫描, 命中推送飞书)
# ================================================================


class ScreenPlanIn(BaseModel):
    """方案请求体: 条件字段与 /screen 一致, 另加名称与启用开关。"""

    name: str = Field(..., min_length=1, max_length=40)
    enabled: bool = True
    days: int = Field(250, ge=30, le=_MAX_DAYS)
    signal_kinds: list[str] = Field(default_factory=list)
    trend: list[str] = Field(default_factory=list)
    divergence_scope: list[str] = Field(default_factory=list)
    require_divergence: bool = False
    require_segment_divergence: bool = False
    require_segment_pivot: bool = False
    max_signal_age: int = Field(0, ge=0, le=500)
    symbols: list[str] = Field(default_factory=list)
    notify_empty: bool = False
    """命中 0 只时也推送一条「今日无命中」提示。"""


class ScheduleTimeIn(BaseModel):
    hour: int = Field(..., ge=0, le=23)
    minute: int = Field(..., ge=0, le=59)


def _data_dir():
    if _CONTEXT is None:
        raise HTTPException(status_code=503, detail="缠论扩展上下文尚未初始化")
    return _CONTEXT.data_dir


def _plans_payload() -> dict:
    from dataclasses import asdict

    from app.custom.chan import schedule as sched_mod

    store = sched_mod.load_store(_data_dir())
    return {
        "schedule": store["schedule"],
        "next_run_at": sched_mod.scheduler.next_run_time(),
        "push_top_n": sched_mod.PUSH_TOP_N,
        "plans": [
            {**asdict(p), "summary": sched_mod.describe_conditions(p)}
            for p in sched_mod.list_plans(_data_dir())
        ],
    }


@router.get("/screen/plans")
def list_screen_plans() -> dict:
    """定时选股方案列表 + 统一运行时间 + 下次运行时间。"""
    return _plans_payload()


@router.post("/screen/plans")
def create_screen_plan(body: ScreenPlanIn) -> dict:
    from app.custom.chan import schedule as sched_mod

    try:
        sched_mod.upsert_plan(_data_dir(), body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _plans_payload()


@router.put("/screen/plans/{plan_id}")
def update_screen_plan(plan_id: str, body: ScreenPlanIn) -> dict:
    from app.custom.chan import schedule as sched_mod

    try:
        sched_mod.upsert_plan(_data_dir(), body.model_dump(), plan_id=plan_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="方案不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _plans_payload()


@router.delete("/screen/plans/{plan_id}")
def delete_screen_plan(plan_id: str) -> dict:
    from app.custom.chan import schedule as sched_mod

    try:
        sched_mod.delete_plan(_data_dir(), plan_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="方案不存在") from exc
    return _plans_payload()


@router.put("/screen/schedule")
def update_screen_schedule(body: ScheduleTimeIn) -> dict:
    """修改所有方案共用的每日运行时间 (立即生效, 不用重启)。"""
    from app.custom.chan import schedule as sched_mod

    sched_mod.set_schedule_time(_data_dir(), body.hour, body.minute)
    sched_mod.scheduler.reschedule()
    return _plans_payload()


@router.post("/screen/plans/{plan_id}/run")
def run_screen_plan(plan_id: str, push: bool = Query(False)) -> dict:
    """立即执行一套方案。``push=false`` 只扫描不推送 (试运行, 不写运行记录);
    ``push=true`` 与定时任务完全相同 (命中 > 0 时推送飞书, 并写运行记录)。"""
    from app.custom.chan import schedule as sched_mod

    plan = next((p for p in sched_mod.list_plans(_data_dir()) if p.id == plan_id), None)
    if plan is None:
        raise HTTPException(status_code=404, detail="方案不存在")
    result = sched_mod.run_plan(_repository(), _data_dir(), plan, push=push)
    return {**result, **_plans_payload()}


# ================================================================
# 选股器
# ================================================================


class ChanScreenRequest(BaseModel):
    """选股请求体 (条件之间是「与」关系, 留空 = 该维度不限)。"""

    days: int = Field(250, ge=30, le=_MAX_DAYS)
    symbols: list[str] | None = Field(None, description="股票池; 缺省 = 全市场")
    limit: int = Field(200, ge=1, le=1000)
    signal_kinds: list[str] = Field(default_factory=list)
    """命中的买卖点类型 (b1/b2/b3/s1/s2/s3)。"""
    trend: list[str] = Field(default_factory=list)
    """走势方向 (up/down/oscillation)。"""
    divergence_scope: list[str] = Field(default_factory=list)
    """笔背驰形态 (trend/consolidation)。"""
    require_divergence: bool = False
    require_segment_divergence: bool = False
    require_segment_pivot: bool = False
    max_signal_age: int = Field(0, ge=0, le=500)
    """买卖点距样本末日不超过 N 根 K 线; 0 = 不限。"""


@router.post("/screen")
def screen(request: ChanScreenRequest) -> dict:
    """缠论选股。

    结构口径与 ``/api/chan/structure`` 完全一致 (默认前复权, 锚点=样本末日)。
    全市场扫描耗时数秒 (内部按标的分块并行), 命中结果按「最近买卖点」排序。
    """
    repo = _repository()
    conditions = ChanScreenConditions(
        signal_kinds=tuple(request.signal_kinds),
        trend=tuple(request.trend),
        divergence_scope=tuple(request.divergence_scope),
        require_divergence=request.require_divergence,
        require_segment_divergence=request.require_segment_divergence,
        require_segment_pivot=request.require_segment_pivot,
        max_signal_age=request.max_signal_age,
    )
    query = ChanScreenQuery(
        days=ANALYSIS_DAYS,  # 与结构页同一计算样本; request.days 不再决定样本 (兼容旧请求)
        symbols=tuple(request.symbols) if request.symbols else None,
        conditions=conditions,
        limit=request.limit,
    )
    try:
        conditions.validate()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        result = scan_market(repo, query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    names = repo.get_name_map([m["symbol"] for m in result["matches"]])
    for m in result["matches"]:
        m["name"] = names.get(m["symbol"])
    return result
