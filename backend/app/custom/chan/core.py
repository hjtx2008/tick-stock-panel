"""缠论算法内核 — 包含处理 / 分型 / 成笔 / 线段 / 中枢 / 走势 / 背驰买卖点。

设计依据: docs/chan-theory-spec.md (M0 阶段)。

三条不可动摇的原则:
1. **口径参数化**: 成笔条件、中枢构造、背驰力度全部通过 ``ChanParams`` 暴露,
   不在代码里写死流派差异; 未实现的参数组合必须 fail-closed, 不静默降级。
2. **原始价 + 复权因子序列**: 存储层永远稳定, 复权口径 (``price_mode`` +
   ``adj_anchor_date``) 是计算层参数; qfq 锚点固定后历史价格不随新除权事件漂移。
3. **确认滞后显式化**: 每个结构都带 ``confirmed_date``, 前 N 根 K 线算出的结构
   必须与前 N+M 根算出的前 N 根完全一致 (截断测试 T7.1)。

本模块只依赖 polars 与标准库, 不依赖 FastAPI / 仓库其它子系统, 可单测。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date as _date
from enum import StrEnum
from itertools import pairwise
from typing import Literal

import polars as pl

# ================================================================
# 级别 / 参数
# ================================================================


class ChanLevel(StrEnum):
    """缠论级别。取值与前端 K 线周期标签保持一致。"""

    MONTH = "1M"
    WEEK = "1w"
    DAY = "1d"
    M30 = "30m"
    M5 = "5m"
    M1 = "1m"


def sub_level_of(level: ChanLevel) -> ChanLevel | None:
    """返回日线之下的次级别; 已是最低级别时返回 None。

    预留的递归接口 (§4.8): 日线内的次级别分析走同一个 ``analyze`` 入口,
    只是喂入的 K 线粒度不同。
    """
    mapping = {
        ChanLevel.MONTH: ChanLevel.WEEK,
        ChanLevel.WEEK: ChanLevel.DAY,
        ChanLevel.DAY: ChanLevel.M30,
        ChanLevel.M30: ChanLevel.M5,
        ChanLevel.M5: ChanLevel.M1,
        ChanLevel.M1: None,
    }
    return mapping.get(level)


@dataclass(frozen=True)
class ChanParams:
    """缠论计算参数 — 全部流派分歧点都在这里暴露。"""

    level: ChanLevel = ChanLevel.DAY

    # ── 复权口径 (§2.1) ──────────────────────────────────────────
    price_mode: Literal["raw", "qfq", "hfq"] = "qfq"
    adj_anchor_date: _date | None = None

    # ── 成笔条件 (§4.3) ───────────────────────────────────────────
    stroke_version: Literal["new", "old"] = "new"
    min_gap_bars: int = 1
    # 两极值之间的原始 K 跨度下限。4 = czsc 口径 (2026-11-26 由 2A 的 5 改为 4):
    # czsc 只要求两端分型不共用 K 线 (strict_no_shared_kline, 合并 K 差 >= 3),
    # 这本身就保证跨度 >= 4, 所以新笔下此项不再额外收紧。
    min_k_count: int = 4
    strict_no_shared_kline: bool = True

    # ── 中枢构造 (§4.5) ───────────────────────────────────────────
    min_strokes_per_pivot: int = 3
    min_segments_per_pivot: int = 3
    """段级中枢所需的连续段数 (缠论口径: 中枢由三个次级别走势类型重叠构成)。

    段级中枢 = 用**线段**而非笔构造的中枢 (``nested_level=1``);
    笔级中枢仍用 ``min_strokes_per_pivot``。
    """
    strict_overlap: bool = True
    overlap_mode: Literal["three_strokes"] = "three_strokes"
    pivot_level_mode: Literal["flat", "extended"] = "flat"

    # ── 背驰 (§4.7) ───────────────────────────────────────────────
    divergence_mode: Literal["czsc"] = "czsc"
    """背驰力度口径: czsc ``check_first_buy`` 公式 (5C, 2026-11-15 取代 D6 笔力度公式)。"""
    strength_scale: int = 100

    # ── 线段 (§4.4) ───────────────────────────────────────────────
    min_strokes_per_segment: int = 3
    # 特征序列分型的判定口径:
    #   "strict"  = 严格原文版: 中间元素的高点与低点**同时**最极端;
    #   "extreme" = 实务通行版: 只比较与线段同向的那个极值 (顶分型只比高点)。
    feature_fractal_mode: Literal["strict", "extreme"] = "extreme"
    # 非标准线段拆分 (参考 chanlun-pro「线段划分: 非标准」, 默认关闭):
    # 已确认线段的起点或终点不是段内最高/最低点时, 在段内极值处拆成三段;
    # 只处理笔数 >= segment_split_min_strokes 的线段, 拆出的每段至少 3 笔。
    segment_split_nonstandard: bool = False
    segment_split_min_strokes: int = 9

    # ── 分型细节 (§4.2) ───────────────────────────────────────────
    require_follow_through: bool = False

    def validate(self) -> None:
        """参数非法直接抛错, 不做静默兜底。"""
        if self.price_mode not in ("raw", "qfq", "hfq"):
            raise ValueError(f"未知 price_mode: {self.price_mode}")
        if self.stroke_version not in ("new", "old"):
            raise ValueError(f"未知 stroke_version: {self.stroke_version}")
        if self.overlap_mode != "three_strokes":
            raise ValueError(f"未实现的 overlap_mode: {self.overlap_mode}")
        if self.divergence_mode != "czsc":
            raise ValueError(f"未实现的 divergence_mode: {self.divergence_mode}")
        if self.pivot_level_mode not in ("flat", "extended"):
            raise ValueError(f"未知 pivot_level_mode: {self.pivot_level_mode}")
        if self.feature_fractal_mode not in ("strict", "extreme"):
            raise ValueError(f"未知 feature_fractal_mode: {self.feature_fractal_mode}")
        if self.min_gap_bars < 0:
            raise ValueError("min_gap_bars 不能为负")
        if self.min_k_count < 3:
            raise ValueError("min_k_count 至少为 3 (一个分型占 3 根 K)")
        if self.min_strokes_per_pivot < 3:
            raise ValueError("min_strokes_per_pivot 至少为 3 (中枢需三个次级别走势)")
        if self.min_segments_per_pivot < 3:
            raise ValueError("min_segments_per_pivot 至少为 3 (段中枢需三个次级别走势)")
        if self.min_strokes_per_segment < 3:
            raise ValueError("min_strokes_per_segment 至少为 3")
        if self.segment_split_min_strokes < 9:
            raise ValueError("segment_split_min_strokes 至少为 9 (拆成三段, 每段至少 3 笔)")
        if self.strength_scale <= 0:
            raise ValueError("strength_scale 必须为正")


# ================================================================
# 数据结构 (§5.1)
# ================================================================


@dataclass(frozen=True)
class MergedBar:
    """包含处理后的合并 K 线。"""

    high: float
    low: float
    start_index: int  # 参与合并的首根原始 K 线索引
    end_index: int    # 参与合并的末根原始 K 线索引
    high_index: int   # 最高点所在的原始 K 线索引
    low_index: int    # 最低点所在的原始 K 线索引
    high_date: str
    low_date: str
    end_date: str     # 合并区间末根原始 K 线的日期 (= 分型的确认日)


@dataclass(frozen=True)
class Fractal:
    """分型。"""

    kind: Literal["top", "bottom"]
    price: float          # 顶分型取 high, 底分型取 low
    date: str
    bar_index: int        # 极值所在的原始 K 线索引
    merged_index: int     # 极值所在的合并 K 线索引
    start_index: int      # 分型三 K 组合的首根原始 K 线索引
    end_index: int        # 分型三 K 组合的末根原始 K 线索引
    confirmed_date: str   # 分型被确认的日期 (三 K 组合走完的那根 K 线)
    # 分型中间合并 K 的高低点 —— 成笔时判断两分型区间是否互相包含 (czsc 口径)。
    # None = 调用方未提供 (如直接构造的测试分型), 此时跳过包含校验。
    high: float | None = None
    low: float | None = None

    @property
    def is_top(self) -> bool:
        return self.kind == "top"


@dataclass(frozen=True)
class Stroke:
    """笔。"""

    direction: Literal["up", "down"]
    start: Fractal
    end: Fractal
    k_count: int        # 笔跨越的 K 线根数 (交易日口径)
    confirmed_date: str
    level: ChanLevel = ChanLevel.DAY
    bar_count: int = 0
    """笔长度 (czsc ``BI.get_length``): 起点分型首根至终点分型末根的**合并 K** 根数。"""
    volume: float = 0.0
    """笔成交量 (czsc ``get_power_volume``): 两端分型中间合并 K 之间的原始成交量之和。
    0 = 无成交量数据, 背驰的成交量条件不成立。"""

    @property
    def amplitude(self) -> float:
        """笔幅度: 绝对价格差。"""
        return abs(self.end.price - self.start.price)

    @property
    def strength(self) -> float:
        """笔力度 := 笔幅度 / 笔天数 * 100。"""
        if self.k_count <= 0:
            return 0.0
        return self.amplitude / self.k_count * 100.0

    @property
    def start_date(self) -> str:
        return self.start.date

    @property
    def end_date(self) -> str:
        return self.end.date

    @property
    def start_price(self) -> float:
        return self.start.price

    @property
    def end_price(self) -> float:
        return self.end.price


@dataclass(frozen=True)
class Segment:
    """线段。"""

    direction: Literal["up", "down"]
    start_price: float
    end_price: float
    start_date: str
    end_date: str
    start_index: int   # 起始笔在 strokes 中的索引
    end_index: int     # 结束笔在 strokes 中的索引
    stroke_count: int
    confirmed_date: str
    level: ChanLevel = ChanLevel.DAY
    confirmed: bool = True
    """False = 末段尚未被破坏确认 (仍在延伸中)。

    spec §4.4 的边界是「末段未被破坏 → 不输出」; 但静默丢弃会让图上线段
    只画到全图中段, 看起来像「算法后半段失效」。这里改为**显式输出未确认末段**
    并置 ``confirmed=False``, 前端据此画虚线/淡色区分「已确认」与「延伸中」。
    未确认末段**不参与**任何买卖点判定 (build_signals 也不使用 segments)。
    """
    k_count: int = 0
    """线段跨越的 K 线根数 (交易日口径) —— 段级别背驰的长度口径用它。"""
    volume: float = 0.0
    """段成交量: 段起点至段终点原始 K 线的成交量之和 (0 = 无成交量数据)。"""

    @property
    def amplitude(self) -> float:
        """段幅度: 绝对价格差。"""
        return abs(self.end_price - self.start_price)

    @property
    def strength(self) -> float:
        """段力度 := 段幅度 / 段天数 * 100 (与笔力度同口径)。"""
        if self.k_count <= 0:
            return 0.0
        return self.amplitude / self.k_count * 100.0


@dataclass(frozen=True)
class Pivot:
    """中枢。"""

    direction: Literal["up", "down"]
    zg: float          # 中枢上沿
    zd: float          # 中枢下沿
    start_date: str
    end_date: str
    start_index: int   # 起始笔索引
    end_index: int     # 结束笔索引
    stroke_count: int
    level: ChanLevel = ChanLevel.DAY
    nested_level: int = 0


@dataclass(frozen=True)
class ChanSignal:
    """买卖点。"""

    kind: Literal["b1", "b2", "b3", "s1", "s2", "s3", "b1s", "s1s"]
    """b1s / s1s = 结构一买 / 结构一卖 (czsc 口径, 不要求趋势中枢), 与 b1 / s1 并列。"""
    label: str
    date: str
    price: float
    bar_index: int
    confirmed_date: str
    level: ChanLevel = ChanLevel.DAY
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ChanStructure:
    """缠论结构 — 对外的唯一产物。"""

    symbol: str
    price_mode: str
    adj_anchor_date: str | None
    level: ChanLevel
    dates: list[str]
    closes: list[float]           # 用于结构计算的价格序列 (复权口径后)
    raw_closes: list[float]       # 原始收盘价
    highs: list[float]
    lows: list[float]
    fractals: list[Fractal]
    strokes: list[Stroke]
    segments: list[Segment]
    pivots: list[Pivot]
    signals: list[ChanSignal]
    trend: str                    # "up" / "down" / "oscillation"
    status: str                   # "ok" / "insufficient_data"
    adj_factor_missing: bool = False
    warnings: list[str] = field(default_factory=list)
    divergences: list[Divergence] = field(default_factory=list)
    """笔背驰判定结果 (全部候选, 含未成立者)。

    单独一个字段而不是塞进 ``signals``: 背驰是**几何事实**, 买卖点是
    **趋势语境下的结论** —— 盘整背驰不产生买卖点, 但必须能被看到、画出、
    供选股器使用 (spec §4.7 盘整背驰处置口径)。
    """
    segment_pivots: list[Pivot] = field(default_factory=list)
    """段级别中枢 (``nested_level=1``)。

    与 ``pivots`` (笔级中枢) 分开存放: 段级中枢的 ``start_index/end_index``
    是**线段下标**, 与笔级中枢不同坐标系, 混在一起会算错。
    """
    segment_divergences: list[SegmentDivergence] = field(default_factory=list)
    """段级别背驰判定结果 (全部候选, 含未成立者)。"""

    def summary(self) -> dict:
        return {
            "status": self.status,
            "symbol": self.symbol,
            "price_mode": self.price_mode,
            "adj_anchor_date": self.adj_anchor_date,
            "level": self.level.value,
            "trend": self.trend,
            "bar_count": len(self.dates),
            "fractal_count": len(self.fractals),
            "stroke_count": len(self.strokes),
            "segment_count": len(self.segments),
            "pivot_count": len(self.pivots),
            "segment_pivot_count": len(self.segment_pivots),
            "signal_count": len(self.signals),
            "divergence_count": len(self.divergences),
            "confirmed_divergence_count": sum(1 for d in self.divergences if d.diverged),
            "segment_divergence_count": len(self.segment_divergences),
            "confirmed_segment_divergence_count": sum(
                1 for d in self.segment_divergences if d.diverged
            ),
            "adj_factor_missing": self.adj_factor_missing,
            "warnings": list(self.warnings),
        }


# ================================================================
# 复权口径 (§2.1)
# ================================================================


@dataclass(frozen=True)
class AdjustedSeries:
    """复权后的价格序列 + 口径回显。"""

    dates: list[str]
    high: list[float]
    low: list[float]
    close: list[float]
    raw_close: list[float]
    adj_anchor_date: str | None
    adj_factor_missing: bool
    ex_rights: list[bool]


def _as_date_str(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, _date):
        return value.isoformat()
    return str(value)


def _to_date_series(series: pl.Series) -> pl.Series:
    """把日期列统一转成 Date (兼容 str / Date 两种输入, 不触发 polars 弃用告警)。"""
    if series.dtype == pl.Date:
        return series
    if series.dtype == pl.Datetime:
        return series.cast(pl.Date)
    return series.cast(pl.String, strict=False).str.to_date("%Y-%m-%d", strict=False)


def _factor_cum_series(factors: pl.DataFrame, dates: list[_date]) -> list[float]:
    """按日线日期取每根 K 线对应的累积复权因子 cum(D) = Π ex_factor(事件日 <= D)。

    ``factors`` 需含 ``trade_date`` / ``ex_factor`` 两列 (可含多只标的, 调用方负责
    先按 symbol 过滤)。累积在**全量因子表**上计算, 与样本区间无关 ——
    这是"库里数据永远稳定"的技术前提。
    """
    n = len(dates)
    if factors is None or factors.is_empty() or n == 0:
        return [1.0] * n
    if any(d is None for d in dates):
        return [1.0] * n
    f = pl.DataFrame(
        {
            "trade_date": _to_date_series(factors["trade_date"]),
            "ex_factor": factors["ex_factor"].cast(pl.Float64, strict=False),
        }
    ).drop_nulls()
    if f.is_empty():
        return [1.0] * n
    f = f.sort("trade_date").unique(subset=["trade_date"], keep="last")
    f = f.with_columns(pl.col("ex_factor").cum_prod().alias("cum_factor"))
    left = pl.DataFrame({"date": dates}).sort("date")
    joined = left.join_asof(
        f.select("trade_date", "cum_factor"),
        left_on="date",
        right_on="trade_date",
        strategy="backward",
    )
    return [float(v) for v in joined["cum_factor"].fill_null(1.0).to_list()]


def apply_price_mode(
    bars: pl.DataFrame,
    factors: pl.DataFrame | None,
    params: ChanParams,
) -> AdjustedSeries:
    """按 ``params.price_mode`` 把原始价换算成结构计算用的价格序列。

    - ``raw``: 直接用原始价;
    - ``qfq``: ``price * cum(D) / F``, F = cum(锚点日), 锚点默认样本末日;
    - ``hfq``: ``price * cum(D)``。

    锚点固定后, 追加新的除权事件**不会**改变锚点及之前的价格 (§2.1 / T8.4)。
    """
    params.validate()
    if bars is None or bars.is_empty():
        raise ValueError("bars 为空")

    cols = set(bars.columns)
    if "date" not in cols:
        raise ValueError("bars 缺少 date 列")

    # 原始价优先取 raw_* 列, 否则用 high/low/close 视作原始价
    def _pick(raw_name: str, fallback: str) -> str:
        return raw_name if raw_name in cols else fallback

    for base in ("high", "low", "close"):
        if base not in cols and f"raw_{base}" not in cols:
            raise ValueError(f"bars 缺少 {base} / raw_{base} 列")

    raw_high = bars[_pick("raw_high", "high")]
    raw_low = bars[_pick("raw_low", "low")]
    raw_close = bars[_pick("raw_close", "close")]

    dates_raw = [_as_date_str(v) for v in bars["date"].to_list()]
    dates = [_as_date_str(v) for v in bars["date"].to_list()]
    high_raw = [float(v) for v in raw_high.to_list()]
    low_raw = [float(v) for v in raw_low.to_list()]
    close_raw = [float(v) for v in raw_close.to_list()]

    n = len(dates_raw)
    warnings: list[str] = []
    adj_factor_missing = False

    if params.price_mode == "raw":
        return AdjustedSeries(
            dates=dates,
            high=high_raw,
            low=low_raw,
            close=close_raw,
            raw_close=close_raw,
            adj_anchor_date=None,
            adj_factor_missing=False,
            ex_rights=[False] * n,
        )

    if factors is None or factors.is_empty():
        # 无因子数据 → 退化为 raw, 但显式标记, 不静默
        warnings.append("adj_factor_missing: 无复权因子数据, 已退化为原始价")
        return AdjustedSeries(
            dates=dates,
            high=high_raw,
            low=low_raw,
            close=close_raw,
            raw_close=close_raw,
            adj_anchor_date=dates[-1],
            adj_factor_missing=True,
            ex_rights=[False] * n,
        )

    date_objs = _to_date_series(bars["date"]).to_list()
    cum = _factor_cum_series(factors, date_objs)

    # 锚点: 指定优先, 否则样本末日; 锚点不在样本内 → 回退样本末日并回显
    anchor_date = params.adj_anchor_date
    if anchor_date is None:
        anchor_idx = n - 1
    else:
        if isinstance(anchor_date, str):
            anchor_date = _date.fromisoformat(anchor_date)
        else:
            anchor_date = _date.fromisoformat(anchor_date.isoformat())
        matches = [i for i, d in enumerate(date_objs) if d == anchor_date]
        if matches:
            anchor_idx = matches[0]
        else:
            anchor_idx = n - 1
            warnings.append(
                f"adj_anchor_date 不在样本区间内, 已回退到样本末日 {dates[-1]}"
            )
    anchor_str = dates[anchor_idx]
    f_anchor = cum[anchor_idx]
    if f_anchor <= 0:
        warnings.append("锚点累积因子非正, 已退化为原始价")
        return AdjustedSeries(
            dates=dates,
            high=high_raw,
            low=low_raw,
            close=close_raw,
            raw_close=close_raw,
            adj_anchor_date=anchor_str,
            adj_factor_missing=True,
            ex_rights=[False] * n,
        )

    ratio = [c / f_anchor for c in cum] if params.price_mode == "qfq" else list(cum)

    high = [h * r for h, r in zip(high_raw, ratio, strict=True)]
    low = [low_v * r for low_v, r in zip(low_raw, ratio, strict=True)]
    close = [c * r for c, r in zip(close_raw, ratio, strict=True)]

    # 除权日标记: 因子表里的事件日
    ex_days = set(
        _as_date_str(v)
        for v in factors.select("trade_date").to_series().to_list()
        if v is not None
    )
    ex_rights = [d in ex_days for d in dates]

    return AdjustedSeries(
        dates=dates,
        high=high,
        low=low,
        close=close,
        raw_close=close_raw,
        adj_anchor_date=anchor_str,
        adj_factor_missing=adj_factor_missing,
        ex_rights=ex_rights,
    )


# ================================================================
# 包含处理 (§4.1)
# ================================================================


def merge_klines(highs: Sequence[float], lows: Sequence[float], dates: Sequence[str]) -> list[MergedBar]:
    """包含处理: 把相互包含的 K 线合并成一根。

    合并方向按缠论惯例: 上升方向取"高高", 下降方向取"低低"。

    方向口径对齐 czsc ``remove_include``: 每次都由**前两根合并 K** 的高点比较决定
    (后者高 → 向上, 后者低 → 向下); 两者高点相等时方向不明, 不做合并。
    因此前两根 K 线永不合并 (没有可供定向的前一根)。
    """
    if not (len(highs) == len(lows) == len(dates)):
        raise ValueError("highs/lows/dates 长度不一致")

    merged: list[MergedBar] = []

    for i in range(len(highs)):
        h = float(highs[i])
        low_v = float(lows[i])
        direction: str | None = None
        if len(merged) >= 2:
            k1, k2 = merged[-2], merged[-1]
            if k1.high < k2.high:
                direction = "up"
            elif k1.high > k2.high:
                direction = "down"
        if direction is None:
            merged.append(
                MergedBar(
                    high=h,
                    low=low_v,
                    start_index=i,
                    end_index=i,
                    high_index=i,
                    low_index=i,
                    high_date=dates[i],
                    low_date=dates[i],
                    end_date=dates[i],
                )
            )
            continue

        prev = merged[-1]
        contains = (h <= prev.high and low_v >= prev.low) or (
            h >= prev.high and low_v <= prev.low
        )
        if contains:
            if direction == "up":
                if h > prev.high:
                    new_high, new_high_index, new_high_date = h, i, dates[i]
                else:
                    new_high, new_high_index, new_high_date = (
                        prev.high,
                        prev.high_index,
                        prev.high_date,
                    )
                if low_v > prev.low:
                    new_low, new_low_index, new_low_date = low_v, i, dates[i]
                else:
                    new_low, new_low_index, new_low_date = (
                        prev.low,
                        prev.low_index,
                        prev.low_date,
                    )
            else:
                if h < prev.high:
                    new_high, new_high_index, new_high_date = h, i, dates[i]
                else:
                    new_high, new_high_index, new_high_date = (
                        prev.high,
                        prev.high_index,
                        prev.high_date,
                    )
                if low_v < prev.low:
                    new_low, new_low_index, new_low_date = low_v, i, dates[i]
                else:
                    new_low, new_low_index, new_low_date = (
                        prev.low,
                        prev.low_index,
                        prev.low_date,
                    )
            merged[-1] = MergedBar(
                high=new_high,
                low=new_low,
                start_index=prev.start_index,
                end_index=i,
                high_index=new_high_index,
                low_index=new_low_index,
                high_date=new_high_date,
                low_date=new_low_date,
                end_date=dates[i],
            )
        else:
            merged.append(
                MergedBar(
                    high=h,
                    low=low_v,
                    start_index=i,
                    end_index=i,
                    high_index=i,
                    low_index=i,
                    high_date=dates[i],
                    low_date=dates[i],
                    end_date=dates[i],
                )
            )

    return merged


# ================================================================
# 分型 (§4.2)
# ================================================================


def find_fractals(merged: Sequence[MergedBar], params: ChanParams) -> list[Fractal]:
    """在合并 K 线上找顶分型 / 底分型。

    严格定义: 中间 K 线的高点最高**且**低点也最高 → 顶分型 (底分型反之)。
    """
    fractals: list[Fractal] = []
    n = len(merged)
    for i in range(1, n - 1):
        a, b, c = merged[i - 1], merged[i], merged[i + 1]
        is_top = b.high > a.high and b.high > c.high and b.low > a.low and b.low > c.low
        is_bottom = b.low < a.low and b.low < c.low and b.high < a.high and b.high < c.high
        if is_top:
            fractals.append(
                Fractal(
                    kind="top",
                    price=b.high,
                    date=b.high_date,
                    bar_index=b.high_index,
                    merged_index=i,
                    start_index=a.start_index,
                    end_index=c.end_index,
                    confirmed_date=c.end_date,
                    high=b.high,
                    low=b.low,
                )
            )
        elif is_bottom:
            fractals.append(
                Fractal(
                    kind="bottom",
                    price=b.low,
                    date=b.low_date,
                    bar_index=b.low_index,
                    merged_index=i,
                    start_index=a.start_index,
                    end_index=c.end_index,
                    confirmed_date=c.end_date,
                    high=b.high,
                    low=b.low,
                )
            )
    if params.require_follow_through:
        fractals = _apply_follow_through(fractals, merged)
    return fractals


def _apply_follow_through(fractals: list[Fractal], merged: Sequence[MergedBar]) -> list[Fractal]:
    """顶分型需其后有下跌才成立 —— 可选过滤 (默认关闭)。"""
    kept: list[Fractal] = []
    for f in fractals:
        if f.kind == "top":
            idx = next(
                (i for i, m in enumerate(merged) if m.high_index == f.bar_index),
                None,
            )
            if idx is None or idx + 1 >= len(merged):
                continue
            if merged[idx + 1].low >= merged[idx].low:
                continue
        else:
            idx = next(
                (i for i, m in enumerate(merged) if m.low_index == f.bar_index),
                None,
            )
            if idx is None or idx + 1 >= len(merged):
                continue
            if merged[idx + 1].high <= merged[idx].high:
                continue
        kept.append(f)
    return kept


# ================================================================
# 成笔 (§4.3)
# ================================================================


def _stroke_gap_ok(
    a: Fractal,
    b: Fractal,
    params: ChanParams,
) -> bool:
    """判断两个异型分型能否成笔。"""
    delta = b.merged_index - a.merged_index
    if delta <= 0:
        return False

    # 价格方向 (czsc check_bi): 向上笔终点顶必须高于起点底, 向下笔反之。
    # 缺这一条时, 跳空下行中的反弹顶 (低于前底) 会被连成一笔"向下走的向上笔"。
    if a.kind == "bottom" and not b.price > a.price:
        return False
    if a.kind == "top" and not b.price < a.price:
        return False
    # 两分型区间互相包含 → 不成笔 (czsc check_bi 的 ab_include)
    if None not in (a.high, a.low, b.high, b.low):
        if (a.high > b.high and a.low < b.low) or (a.high < b.high and a.low > b.low):
            return False

    if params.stroke_version == "old":
        # 老笔: 两分型可共用一根 K 线 (距离 >= 2), 且原始 K 线跨度 >= 5
        if delta < 2:
            return False
    else:
        # 新笔: 至少 min_gap_bars 根独立 K 线夹在两极值之间
        if delta < params.min_gap_bars + 1:
            return False
        # 分型三 K 组合不得重叠 → 距离至少 3
        if params.strict_no_shared_kline and delta < 3:
            return False

    # 原始 K 线跨度下限 (一个分型占 3 根)
    span = b.bar_index - a.bar_index + 1
    return span >= params.min_k_count


def build_strokes(fractals: Sequence[Fractal], params: ChanParams) -> list[Stroke]:
    """由分型序列构成笔。

    规则:
    - 相邻笔必须异型 (顶→底 / 底→顶), 同型取更极端者;
    - 笔终点取起点之后**最极端**的反向分型 (czsc ``check_bi``: 向上笔取最高顶,
      向下笔取最低底), 再用 ``_stroke_gap_ok`` 校验成笔条件; 最极端者不满足时
      不退而求其次, 等待更极端的反向分型或起点被同型更极端者取代;
    - 笔的 ``k_count`` = 首尾极值之间跨越的原始 K 线根数 (交易日口径)。
    """

    def more_extreme(a: Fractal, b: Fractal) -> bool:
        return a.price > b.price if a.kind == "top" else a.price < b.price

    selected: list[Fractal] = []
    # 起点之后迄今最极端的反向分型 (成笔候选)
    pending: Fractal | None = None
    for f in fractals:
        if not selected:
            selected.append(f)
            continue
        last = selected[-1]
        if f.kind == last.kind:
            # 同型分型: 取更极端的; 起点后移, 之前的候选作废
            if more_extreme(f, last):
                selected[-1] = f
                pending = None
            continue
        # 反向分型: 必须越过起点 (向上笔顶高于起点底), 且比已有候选更极端才替换候选。
        # 旧实现取「第一个满足间隔的反向分型」, 会跳过离起点太近的更高顶,
        # 导致笔终点不是笔内极值 (如 000001.SZ 2025-12-31~2026-01-13)。
        if not more_extreme(f, last):
            continue
        if pending is None or more_extreme(f, pending):
            pending = f
        if _stroke_gap_ok(last, pending, params):
            selected.append(pending)
            pending = None
        elif len(selected) >= 2 and more_extreme(pending, selected[-2]):
            # 候选越过了上一笔的起点 (如向上候选顶高于前一向下笔的起点顶) 却因
            # 长度不足成不了笔: 上一笔被破坏, 删掉它, 让再前一笔延伸到候选。
            # 否则后续行情会把这根更极端的 K 线包进反向笔内, 端点仍非极值。
            # (czsc 用更短的 min_bi_len, 少见此情形; 这里配合 2A 的 5 根下限补上。)
            selected.pop()
            selected[-1] = pending
            pending = None

    strokes: list[Stroke] = []
    for a, b in pairwise(selected):
        direction = "down" if a.kind == "top" else "up"
        strokes.append(
            Stroke(
                direction=direction,
                start=a,
                end=b,
                k_count=b.bar_index - a.bar_index + 1,
                confirmed_date=b.confirmed_date,
                level=params.level,
                # 起点分型首根 ~ 终点分型末根的合并 K 根数 (czsc BI.get_length)
                bar_count=b.merged_index - a.merged_index + 3,
            )
        )
    return strokes


# ================================================================
# 线段 (§4.4) — 特征序列法
# ================================================================


def _trailing_segment(
    strokes: Sequence[Stroke],
    start: int,
    seg_dir: Literal["up", "down"],
    params: ChanParams,
) -> Segment | None:
    """构造「延伸中」的未确认末段。

    起点取 ``strokes[start]`` 的起点, 终点取该段方向上的**极值点**(与已确认
    线段「终点 = 特征序列分型元素的极值」口径一致), 覆盖到最后一笔。

    返回 None 表示剩余笔数不足以成段 (少于 ``min_strokes_per_segment``)。
    """
    n = len(strokes)
    if start >= n:
        return None
    end_index = n - 1
    if end_index - start + 1 < params.min_strokes_per_segment:
        return None

    # 终点 = 段内该方向上的极值点
    if seg_dir == "up":
        best = max(range(start, n), key=lambda j: strokes[j].end.price)
        end_price = strokes[best].end.price
    else:
        best = min(range(start, n), key=lambda j: strokes[j].end.price)
        end_price = strokes[best].end.price

    return Segment(
        direction=seg_dir,
        start_price=strokes[start].start.price,
        end_price=end_price,
        start_date=strokes[start].start.date,
        end_date=strokes[best].end.date,
        start_index=start,
        end_index=end_index,
        stroke_count=end_index - start + 1,
        confirmed_date=strokes[end_index].confirmed_date,
        level=params.level,
        confirmed=False,
        k_count=strokes[best].end.bar_index - strokes[start].start.bar_index + 1,
    )


def build_segments(strokes: Sequence[Stroke], params: ChanParams) -> list[Segment]:
    """由笔构成线段 (缠论原文标准做法, 2026-11-30 取代「第一元素破坏确认」)。

    0. 起始检查: 前三笔须有正宽度共同区间 (见 ``_first_three_overlap``);
    1. 特征序列: 上行线段取向下笔, 下行线段取向上笔, 元素区间 = 笔的高低点;
    2. 包含处理: 按时间从左到右, 按局部方向合并 (见 ``_push_feature``), 合并后继续与下一元素比较;
    3. 找分型: 上行线段找顶分型, 下行线段找底分型 (第三元素出现即判定, 不回溯);
    4. 第一种情况 (第一、二元素间无缺口): 分型成立, 线段即在分型极值处结束;
       第二种情况 (有缺口, 上行线段 = 第一元素高点 < 第二元素低点): 还需从极值点
       开始的第二特征序列 (反向段的特征序列) 出现反向分型才确认; 在此之前价格越过
       极值点则该分型作废, 线段延续。
    """
    segments: list[Segment] = []
    n = len(strokes)
    if n < params.min_strokes_per_segment:
        return segments

    i = 0
    # 第一段: 从第 1 笔起往后找, 第一个满足「前三笔有正宽度共同区间」的位置才作为起点
    while i + 3 <= n and not _first_three_overlap(strokes, i):
        i += 1
    while i < n - 1:
        seg_dir = strokes[i].direction
        # 已有线段后, 下一段必须从共同端点接上, 不跳笔另起。前三笔不重叠时该起点
        # 的任何结束候选都过不了整体校验, 只能按未确认末段输出 (抽样 1324 段中 0 例)。
        found = (
            _find_segment_end(strokes, i, seg_dir, params)
            if _first_three_overlap(strokes, i)
            else None
        )
        if found is None:
            # 末段尚未确认 → 显式输出「延伸中」的未确认线段 (confirmed=False),
            # 而不是静默丢弃 (静默丢弃会让图上线段只画到全图中段, 看着像算法后半段失效)。
            trailing = _trailing_segment(strokes, i, seg_dir, params)
            if trailing is not None:
                segments.append(trailing)
            break
        end_stroke, confirm_date = found
        stroke_count = end_stroke - i + 1
        # 线段终点 = 特征序列分型的极值点:
        #   上行线段 → 向下笔的起点(顶); 下行线段 → 向上笔的起点(底)
        end_price = strokes[end_stroke].start.price
        end_date = strokes[end_stroke].start.date

        segments.append(
            Segment(
                direction=seg_dir,
                start_price=strokes[i].start.price,
                end_price=end_price,
                start_date=strokes[i].start.date,
                end_date=end_date,
                start_index=i,
                end_index=end_stroke,
                stroke_count=stroke_count,
                confirmed_date=confirm_date,
                level=params.level,
                k_count=strokes[end_stroke].start.bar_index - strokes[i].start.bar_index + 1,
            )
        )
        i = end_stroke

    if params.segment_split_nonstandard:
        segments = [
            piece
            for seg in segments
            for piece in (_split_nonstandard(strokes, seg, params) if seg.confirmed else [seg])
        ]
    return segments


def _split_nonstandard(
    strokes: Sequence[Stroke], seg: Segment, params: ChanParams
) -> list[Segment]:
    """非标准线段拆分 (参考 chanlun-pro「线段划分: 非标准」)。

    已确认线段的笔为 ``strokes[start_index:end_index]``, 端点价依次为
    各笔起点价 + 末笔终点价。以上行线段为例:

    - 终点不是段内最高点: 在最高点 H、H 之后的最低点 L 处拆成 起点→H↑、H→L↓、L→终点↑;
    - 起点不是段内最低点: 在最低点 L、L 之前的最高点 H 处拆成 起点→H↑、H→L↓、L→终点↑。

    拆出的任一段不足 3 笔就不拆; 拆出的段若仍有 ``segment_split_min_strokes``
    笔以上则递归检查。拆出的段沿用原线段的确认日 (原线段确认时才能知道要拆),
    不重新做特征序列确认。下行线段镜像。
    """
    i, j = seg.start_index, seg.end_index
    m = j - i  # 段内笔数
    if m < params.segment_split_min_strokes:
        return [seg]
    pts = [strokes[i + k].start.price for k in range(m)] + [strokes[j - 1].end.price]
    up = seg.direction == "up"

    def best(lo: int, hi: int, want_max: bool) -> int:
        """pts[lo:hi] 中最高 (或最低) 点的位置, 并列取最早。"""
        rng = range(lo, hi)
        return max(rng, key=lambda k: (pts[k], -k)) if want_max else min(rng, key=lambda k: (pts[k], k))

    top = best(0, m + 1, want_max=up)      # 同向极值 (上行线段 = 最高点)
    bottom = best(0, m + 1, want_max=not up)  # 反向极值 (上行线段 = 最低点)
    if top != m:
        a = top
        b = best(top + 1, m + 1, want_max=not up)
    elif bottom != 0:
        b = bottom
        a = best(0, bottom, want_max=up)
    else:
        return [seg]
    if min(a, b - a, m - b) < 3:
        return [seg]

    def piece(lo: int, hi: int, direction: Literal["up", "down"]) -> Segment:
        s0, s1 = strokes[i + lo], strokes[i + hi - 1]
        return Segment(
            direction=direction,
            start_price=s0.start.price,
            end_price=s1.end.price,
            start_date=s0.start.date,
            end_date=s1.end.date,
            start_index=i + lo,
            end_index=i + hi,
            stroke_count=hi - lo + 1,
            confirmed_date=seg.confirmed_date,
            level=seg.level,
            k_count=s1.end.bar_index - s0.start.bar_index + 1,
        )

    rev: Literal["up", "down"] = "down" if up else "up"
    out: list[Segment] = []
    for lo, hi, d in ((0, a, seg.direction), (a, b, rev), (b, m, seg.direction)):
        out.extend(_split_nonstandard(strokes, piece(lo, hi, d), params))
    return out


def _first_three_overlap(strokes: Sequence[Stroke], start: int) -> bool:
    """从第 ``start`` 笔起的三笔是否有**正宽度**共同区间 (只在一个价位相触不算)。"""
    if start + 3 > len(strokes):
        return False
    trio = strokes[start : start + 3]
    lo = max(min(s.start.price, s.end.price) for s in trio)
    hi = min(max(s.start.price, s.end.price) for s in trio)
    return hi > lo


@dataclass
class _FeatureElement:
    """特征序列元素 (可能由多笔包含合并而成)。

    ``high_stroke`` / ``low_stroke``: 合并后的高点、低点各自来自哪一笔
    (相等时保留较早的笔)。分型极值点 = 对应来源笔的端点。
    """

    high: float
    low: float
    high_stroke: int
    low_stroke: int


def _feature_fractal_at(
    seq: Sequence[_FeatureElement], up: bool, params: ChanParams
) -> bool:
    """``seq`` 末三个元素是否构成分型 (``up``: 找顶分型; 否则找底分型)。"""
    a, b, c = seq[-3], seq[-2], seq[-1]
    if up:
        formed = b.high > a.high and b.high > c.high
        if params.feature_fractal_mode == "strict":
            formed = formed and b.low > a.low and b.low > c.low
    else:
        formed = b.low < a.low and b.low < c.low
        if params.feature_fractal_mode == "strict":
            formed = formed and b.high < a.high and b.high < c.high
    return formed


def _push_feature(
    seq: list[_FeatureElement],
    stroke: Stroke,
    j: int,
    initial_up: bool,
    keep_boundary: bool,
) -> bool:
    """把第 ``j`` 笔作为特征序列元素加入 ``seq``, 与末元素有包含关系时合并。

    合并方向按**局部方向** (对齐 Struct Guide): 看被合并元素 A (= 末元素) 之前的
    非包含元素 P, P→A 高低点都抬高 → 取高高, 都降低 → 取低低; 序列开头没有 P
    时沿用 ``initial_up`` (True = 高高)。相等算包含, 极值来源相等时保留较早的笔。

    ``keep_boundary`` (只用于第一特征序列, 分型第一、二元素之间不跨界合并):
    新元素包含末元素且在分型方向上创出新极值 (``initial_up``: 高点更高) 时, 它从
    新的假设转折点出发, 单独成为新元素, 不向前合并。否则第一元素会被吞掉, 分型
    永远凑不齐三个元素 (如 601318.SH 2024-05-20 起的下行段, 40.31 处的底分型)。

    返回 True 表示新增了一个元素 (只有新增元素时才可能出现新的分型)。
    """
    hi = max(stroke.start.price, stroke.end.price)
    lo = min(stroke.start.price, stroke.end.price)
    if seq:
        last = seq[-1]
        contains = (hi <= last.high and lo >= last.low) or (hi >= last.high and lo <= last.low)
        new_extreme = hi > last.high if initial_up else lo < last.low
        if contains and not (keep_boundary and new_extreme):
            up = initial_up
            if len(seq) >= 2:
                prev = seq[-2]
                if last.high > prev.high and last.low > prev.low:
                    up = True
                elif last.high < prev.high and last.low < prev.low:
                    up = False
            if up:
                h, hs = (hi, j) if hi > last.high else (last.high, last.high_stroke)
                low_v, ls = (lo, j) if lo > last.low else (last.low, last.low_stroke)
            else:
                h, hs = (hi, j) if hi < last.high else (last.high, last.high_stroke)
                low_v, ls = (lo, j) if lo < last.low else (last.low, last.low_stroke)
            seq[-1] = _FeatureElement(h, low_v, hs, ls)
            return False
    seq.append(_FeatureElement(hi, lo, j, j))
    return True


def _second_sequence_status(
    strokes: Sequence[Stroke],
    peak: int,
    seg_dir: Literal["up", "down"],
    params: ChanParams,
) -> tuple[Literal["confirmed", "void", "pending"], str | None]:
    """第二种情况: 检查从极值点开始的第二特征序列。

    第二特征序列 = 反向线段的特征序列, 即极值点之后与原线段**同向**的笔;
    上行线段的极值是顶, 第二序列找底分型 (不再区分有无缺口)。包含处理按局部
    方向, 起始方向取低低; 不做第一序列的分界限制。

    - ``confirmed``: 第二序列出现反向分型 → 原线段在极值点结束, 附确认日;
      **同一笔既完成分型又越过极值点, 仍算确认** (分型先于越过判定);
    - ``void``: 分型出现前价格**严格**越过极值点 → 原特征序列分型作废, 原线段延续;
    - ``pending``: 数据走完两者都没发生 → 原线段尚未确认。
    """
    up = seg_dir == "up"
    peak_price = strokes[peak].start.price
    seq: list[_FeatureElement] = []
    for j in range(peak + 1, len(strokes)):
        s = strokes[j]
        if s.direction != seg_dir:
            continue
        appended = _push_feature(seq, s, j, initial_up=not up, keep_boundary=False)
        if appended and len(seq) >= 3 and _feature_fractal_at(seq, up=not up, params=params):
            return "confirmed", s.confirmed_date
        if (up and s.end.price > peak_price) or (not up and s.end.price < peak_price):
            return "void", None
    return "pending", None


def _find_segment_end(
    strokes: Sequence[Stroke],
    start: int,
    seg_dir: Literal["up", "down"],
    params: ChanParams,
) -> tuple[int, str] | None:
    """从第 ``start`` 笔开始的线段, 找它被确认的结束点。

    返回 ``(end_stroke, confirmed_date)``: ``end_stroke`` 是从线段终点 (极值点)
    出发的那一笔, 即下一段的首笔; 未确认时返回 None。

    候选结束点还须通过整体校验: 段内至少 ``min_strokes_per_segment`` 笔, 且结束价
    越过起点价 (上行段终点高于起点, 下行段低于起点); 不通过就放弃该候选继续往后找。
    有缺口的候选在等待第二序列期间, 不采用更晚的候选 (更晚候选的极值不如它,
    采用会让终点不是段内极值; 「改用更早结束点」属于会改写历史的规则, 未实现)。
    """
    up = seg_dir == "up"
    start_price = strokes[start].start.price
    seq: list[_FeatureElement] = []
    for j in range(start + 1, len(strokes)):
        s = strokes[j]
        if s.direction == seg_dir:
            continue
        if not _push_feature(seq, s, j, initial_up=up, keep_boundary=True) or len(seq) < 3:
            continue
        if not _feature_fractal_at(seq, up=up, params=params):
            continue
        first, second = seq[-3], seq[-2]
        # 极值点 = F2 极值的真实来源笔的起点 (上行段: 高点来源向下笔的起点顶)
        peak = second.high_stroke if up else second.low_stroke
        if peak - start < params.min_strokes_per_segment:
            continue
        peak_price = strokes[peak].start.price
        if (up and not peak_price > start_price) or (not up and not peak_price < start_price):
            continue
        # 缺口: 上行线段 = 第一元素高点 < 第二元素低点; 下行线段 = 第一元素低点 > 第二元素高点
        has_gap = first.high < second.low if up else first.low > second.high
        if not has_gap:
            # 第一种情况: 分型成立即确认, 确认日 = 第三元素出现 (该笔走完) 的日期
            return peak, s.confirmed_date
        status, second_date = _second_sequence_status(strokes, peak, seg_dir, params)
        if status == "confirmed" and second_date is not None:
            return peak, max(s.confirmed_date, second_date)
        if status == "pending":
            return None
        # void: 价格越过极值点, 该分型作废, 继续处理后续特征序列元素
    return None


# ================================================================
# 中枢 (§4.5)
# ================================================================


def _stroke_range(stroke: Stroke) -> tuple[float, float]:
    lo = min(stroke.start.price, stroke.end.price)
    hi = max(stroke.start.price, stroke.end.price)
    return lo, hi


def _segment_range(segment: Segment) -> tuple[float, float]:
    lo = min(segment.start_price, segment.end_price)
    hi = max(segment.start_price, segment.end_price)
    return lo, hi


@dataclass(frozen=True)
class _Range:
    """中枢构造的通用输入单元 —— 笔或线段都可以喂进来。

    中枢构造只关心「方向 + 价格区间 + 起止日期」, 与单元是笔还是段无关;
    笔级中枢 (``nested_level=0``) 与段级中枢 (``nested_level=1``) 共用同一套逻辑。
    """

    direction: Literal["up", "down"]
    lo: float
    hi: float
    start_date: str
    end_date: str


def _build_pivots_from_ranges(
    ranges: Sequence[_Range],
    params: ChanParams,
    min_units: int,
    nested_level: int,
) -> list[Pivot]:
    """由价格区间单元序列构造中枢 (笔级 / 段级共用)。

    划分口径对齐 czsc ``get_zs_seq``: 按顺序把每个单元归入当前中枢, 直到某个单元
    **完全离开**当前中枢区间 (向上单元的高点 < ZD, 或向下单元的低点 > ZG),
    就以该单元开始一个新中枢。突破中枢的那一笔 (起点仍在区间内) 归入原中枢,
    其后完全不回区间的那一笔才开启新中枢。

    - ZG / ZD = 中枢**前 ``min_units`` 个单元**的最低高点 / 最高低点
      (czsc ``ZS``: 前 3 笔); ``pivot_level_mode='extended'`` 时取全体单元的
      最高点 / 最低点 (区间随延伸扩张)。
    - 只输出单元数 >= ``min_units`` 且有效的中枢 (czsc ``ZS.is_valid``: ZG >= ZD,
      每个单元都触及区间); ``strict_overlap`` 要求 ZD < ZG 严格成立。
    - 方向 = 进入中枢的那一段 (中枢首单元之前的单元) 的方向, 首个中枢取首单元方向。
      趋势判定 (两个同向中枢不重叠) 依赖这一口径。
    """
    def _zone(group: list[int]) -> tuple[float, float]:
        head = [ranges[k] for k in group[:min_units]]
        return min(r.hi for r in head), max(r.lo for r in head)

    groups: list[list[int]] = []
    for idx, r in enumerate(ranges):
        if not groups:
            groups.append([idx])
            continue
        zg, zd = _zone(groups[-1])
        if (r.direction == "up" and r.hi < zd) or (r.direction == "down" and r.lo > zg):
            groups.append([idx])
        else:
            groups[-1].append(idx)

    pivots: list[Pivot] = []
    for group in groups:
        if len(group) < min_units:
            continue
        zg, zd = _zone(group)
        if zg < zd or (params.strict_overlap and not zd < zg):
            continue
        units = [ranges[k] for k in group]
        if not all(
            (zd <= u.hi <= zg) or (zd <= u.lo <= zg) or (u.hi >= zg and u.lo <= zd)
            for u in units
        ):
            continue
        if params.pivot_level_mode == "extended":
            zg = max(u.hi for u in units)
            zd = min(u.lo for u in units)
        start, end = group[0], group[-1]
        direction = ranges[start - 1].direction if start > 0 else ranges[start].direction
        pivots.append(
            Pivot(
                direction=direction,
                zg=zg,
                zd=zd,
                start_date=ranges[start].start_date,
                end_date=ranges[end].end_date,
                start_index=start,
                end_index=end,
                stroke_count=end - start + 1,
                level=params.level,
                nested_level=nested_level,
            )
        )
    return pivots


def build_pivots(strokes: Sequence[Stroke], params: ChanParams) -> list[Pivot]:
    """由笔构造中枢 (笔级别中枢, ``nested_level=0``)。

    中枢 = 连续 ``min_strokes_per_pivot`` 笔价格区间的重叠部分;
    ZG = 区间上沿, ZD = 区间下沿。重叠区间为空则不成中枢 (``strict_overlap``)。
    ``pivot_level_mode='flat'`` 时中枢区间在延伸过程中不扩张。
    """
    ranges = [
        _Range(
            direction=s.direction,
            lo=min(s.start.price, s.end.price),
            hi=max(s.start.price, s.end.price),
            start_date=s.start.date,
            end_date=s.end.date,
        )
        for s in strokes
    ]
    return _build_pivots_from_ranges(ranges, params, params.min_strokes_per_pivot, 0)


def build_segment_pivots(segments: Sequence[Segment], params: ChanParams) -> list[Pivot]:
    """由线段构造中枢 (段级别中枢, ``nested_level=1``)。

    与笔级中枢同一套构造逻辑, 只是输入单元换成线段:
    段中枢 = 连续 ``min_segments_per_pivot`` 段价格区间的重叠部分。

    ⚠️ **start_index / end_index 的含义随之改变** —— 在段级中枢里它们是
    **线段下标** (不是笔下标)。段级中枢只用于段级别背驰与段级别结构展示,
    不参与笔级买卖点判定。
    """
    ranges = [
        _Range(
            direction=s.direction,
            lo=min(s.start_price, s.end_price),
            hi=max(s.start_price, s.end_price),
            start_date=s.start_date,
            end_date=s.end_date,
        )
        for s in segments
    ]
    return _build_pivots_from_ranges(ranges, params, params.min_segments_per_pivot, 1)


# ================================================================
# 走势类型 (§4.6)
# ================================================================


def same_direction_trend(pivots: Sequence[Pivot], direction: str) -> bool:
    """同向中枢是否构成趋势 (取**最后两个**同向中枢)。

    下跌趋势: 后一个下跌中枢的上沿低于前一个的下沿 (ZG2 < ZD1);
    上涨趋势: 后一个上涨中枢的下沿高于前一个的上沿 (ZD2 > ZG1)。

    ⚠️ 必须取「最后两个」而不是「最前两个」: 判据要描述**当前**结构,
    若用最前两个, 一只先涨后跌的票会永远保留开头的上涨结构,
    导致买点被误杀、卖点被放宽 (实测 400 只样本: 一买 37→46, 一卖 28→18)。
    """
    ps = [p for p in pivots if p.direction == direction]
    if len(ps) < 2:
        return False
    prev, last = ps[-2], ps[-1]
    if direction == "down":
        return last.zg < prev.zd
    return last.zd > prev.zg


def classify_trend(pivots: Sequence[Pivot], strokes: Sequence[Stroke]) -> str:
    """趋势 / 盘整判定。

    趋势: **最后两个**同向中枢不重叠 (向上 ZD2 > ZG1, 向下 ZG2 < ZD1)。
    取「最后两个」而非「最前两个」: 判据要描述**当前**结构;
    若用最前两个, 先涨后跌的票会永远保留开头的上涨结构,
    导致买点被误杀、卖点被放宽 (实测 400 只样本: 一买 37→46, 一卖 28→18)。

    方向优先级: 先看最近一个中枢的方向, 不成立再看另一方向。
    """
    if len(pivots) < 2:
        return "oscillation"
    last_dir = pivots[-1].direction
    if same_direction_trend(pivots, last_dir):
        return last_dir
    other = "up" if last_dir == "down" else "down"
    if same_direction_trend(pivots, other):
        return other
    return "oscillation"


# ================================================================
# 背驰与买卖点 (§4.7)
# ================================================================


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _beyond(cur_end: float, prev_end: float, direction: str) -> bool:
    """cur 是否比 prev 创出新极值 (向下笔创新低 / 向上笔创新高)。"""
    return cur_end < prev_end if direction == "down" else cur_end > prev_end


def _key_chain(units: Sequence, i: int, end_price) -> list:
    """第 i 个单元之前、同向且连续创新极值的单元链 (含前一同向单元), czsc 的「关键笔」。

    czsc ``check_first_buy`` 在固定窗口里取「首笔 + 之后每个创新低的同向笔」;
    逐笔检测没有窗口, 这里取 i-2 往前连续创新极值的那一串作为等价的关键笔集合。
    """
    direction = units[i].direction
    chain = [units[i - 2]]
    k = i - 2
    while (
        k - 2 >= 0
        and units[k - 2].direction == direction
        and _beyond(end_price(units[k]), end_price(units[k - 2]), direction)
    ):
        chain.append(units[k - 2])
        k -= 2
    return chain


def _czsc_weaker(cur: float, prev: float, keys: Sequence[float]) -> bool:
    """czsc 力度衰减判据: 当前值 < max(前一同向单元, 关键单元均值)。"""
    return cur < max(prev, _mean(keys))


@dataclass(frozen=True)
class Divergence:
    """笔背驰判定结果 (czsc ``check_first_buy`` 力度口径)。"""

    stroke_index: int
    prev_index: int
    bi_ok: bool
    """该笔成立且相对前一同向笔创出新极值 (向下创新低 / 向上创新高); 不创新极值无背驰可言。"""
    price_ok: bool
    """价差力度衰减: 笔幅度 < max(前一同向笔幅度, 关键笔幅度均值)。"""
    volume_ok: bool
    """成交量衰减: 笔成交量 < max(前一同向笔, 关键笔均值); 无成交量数据时恒为 False。"""
    length_ok: bool
    """长度缩短: 笔长度 (合并 K 根数) < max(前一同向笔, 关键笔均值)。"""
    scope: Literal["trend", "consolidation"] = "trend"
    """背驰所处形态: ``trend`` = 趋势背驰, ``consolidation`` = 盘整背驰。

    盘整背驰 (TDX 标记 17) 的处置口径 (spec §4.7): **不产生买卖点**,
    只作为结构标记展示 —— 中枢震荡里的一笔背驰没有趋势方向可言,
    拿它当买点会凭空造出「下跌趋势中的底背驰」。
    """

    @property
    def diverged(self) -> bool:
        return self.bi_ok and self.price_ok and (self.volume_ok or self.length_ok)

    def detail(self, strokes: Sequence[Stroke]) -> dict:
        cur = strokes[self.stroke_index]
        prev = strokes[self.prev_index]
        return {
            "cur_stroke_index": self.stroke_index,
            "prev_stroke_index": self.prev_index,
            "cur_amplitude": round(cur.amplitude, 6),
            "prev_amplitude": round(prev.amplitude, 6),
            "cur_volume": round(cur.volume, 2),
            "prev_volume": round(prev.volume, 2),
            "cur_length": cur.bar_count,
            "prev_length": prev.bar_count,
            "cur_days": cur.k_count,
            "prev_days": prev.k_count,
            "bi_ok": self.bi_ok,
            "price_ok": self.price_ok,
            "volume_ok": self.volume_ok,
            "length_ok": self.length_ok,
            "scope": self.scope,
        }


def detect_bi_divergence(
    strokes: Sequence[Stroke],
    params: ChanParams,
) -> list[Divergence]:
    """逐笔检测背驰 (5C: 采用 czsc ``check_first_buy`` 力度公式, 取代 D6)::

        背驰 := 创新极值
                AND 价差 < max(前笔价差, 关键笔价差均值)
                AND ( 成交量 < max(前笔, 关键笔均值)  OR  长度 < max(前笔, 关键笔均值) )

    ``前笔`` = 上一笔**同方向**的笔; ``关键笔`` 见 ``_key_chain``。
    价差 = 笔幅度 (绝对价格差); 长度 = 合并 K 根数; 成交量 = 笔内原始成交量之和。
    """
    out: list[Divergence] = []
    for i in range(2, len(strokes)):
        cur, prev = strokes[i], strokes[i - 2]
        if prev.direction != cur.direction:
            continue
        keys = _key_chain(strokes, i, lambda u: u.end.price)
        out.append(
            Divergence(
                stroke_index=i,
                prev_index=i - 2,
                bi_ok=_beyond(cur.end.price, prev.end.price, cur.direction),
                price_ok=_czsc_weaker(cur.amplitude, prev.amplitude, [k.amplitude for k in keys]),
                volume_ok=_czsc_weaker(cur.volume, prev.volume, [k.volume for k in keys]),
                length_ok=_czsc_weaker(cur.bar_count, prev.bar_count, [k.bar_count for k in keys]),
            )
        )
    return out


def classify_divergence_scope(
    strokes: Sequence[Stroke],
    pivots: Sequence[Pivot],
    divergences: Sequence[Divergence],
) -> list[Divergence]:
    """给每个背驰标注形态归属: ``trend`` (趋势背驰) / ``consolidation`` (盘整背驰)。

    判据 (spec §4.7 盘整背驰处置口径):

    - 取**在该笔之前已经完成**的同向中枢;
    - 若最后两个同向中枢构成该方向的趋势 (向下: 后者 ZG < 前者 ZD;
      向上: 后者 ZD > 前者 ZG) → 该笔背驰是**趋势背驰**;
    - 否则 (中枢不足两个, 或同向中枢彼此重叠 → 盘整) → **盘整背驰**。

    盘整背驰**不产生买卖点** —— 盘整里的一笔力度衰减没有方向含义,
    把它当一买会凭空造出并不存在的"下跌趋势中的底背驰"。
    """
    out: list[Divergence] = []
    for d in divergences:
        cur = strokes[d.stroke_index]
        direction = cur.direction
        same_dir = [p for p in pivots if p.direction == direction and p.end_index < d.stroke_index]
        scope = "consolidation"
        if len(same_dir) >= 2:
            prev_p, last_p = same_dir[-2], same_dir[-1]
            trending = last_p.zg < prev_p.zd if direction == "down" else last_p.zd > prev_p.zg
            if trending:
                scope = "trend"
        out.append(replace(d, scope=scope))
    return out


@dataclass(frozen=True)
class SegmentDivergence:
    """段背驰判定结果 (段级别)。

    与笔背驰 (``Divergence``) 判定式同构, 比较单元换成**线段**;
    段长度用原始 K 线根数 (``k_count``), 段成交量为段内原始成交量之和。
    """

    segment_index: int
    prev_index: int
    duan_ok: bool
    """该段成立且相对前一同向段创出新极值。"""
    price_ok: bool
    volume_ok: bool
    length_ok: bool
    scope: Literal["trend", "consolidation"] = "trend"
    """段背驰的形态归属, 判据同笔级 (见 ``classify_divergence_scope``)。"""

    @property
    def diverged(self) -> bool:
        return self.duan_ok and self.price_ok and (self.volume_ok or self.length_ok)

    def detail(self, segments: Sequence[Segment]) -> dict:
        cur = segments[self.segment_index]
        prev = segments[self.prev_index]
        return {
            "cur_segment_index": self.segment_index,
            "prev_segment_index": self.prev_index,
            "cur_amplitude": round(cur.amplitude, 6),
            "prev_amplitude": round(prev.amplitude, 6),
            "cur_volume": round(cur.volume, 2),
            "prev_volume": round(prev.volume, 2),
            "cur_days": cur.k_count,
            "prev_days": prev.k_count,
            "duan_ok": self.duan_ok,
            "price_ok": self.price_ok,
            "volume_ok": self.volume_ok,
            "length_ok": self.length_ok,
            "scope": self.scope,
        }


def detect_segment_divergence(
    segments: Sequence[Segment],
    params: ChanParams,
) -> list[SegmentDivergence]:
    """逐段检测背驰 (段级别), 判定式与笔级同构 (见 ``detect_bi_divergence``)。

    ``前段`` = 上一段**同方向**的线段。未确认的末段 (``confirmed=False``) 仍在延伸,
    幅度/长度都可能继续变化, 因此**不参与**段背驰判定 —— 否则每次刷新都会抖出新的段背驰。
    """
    out: list[SegmentDivergence] = []
    for i in range(2, len(segments)):
        cur, prev = segments[i], segments[i - 2]
        if not cur.confirmed or not prev.confirmed or prev.direction != cur.direction:
            continue
        keys = [k for k in _key_chain(segments, i, lambda u: u.end_price) if k.confirmed]
        out.append(
            SegmentDivergence(
                segment_index=i,
                prev_index=i - 2,
                duan_ok=_beyond(cur.end_price, prev.end_price, cur.direction),
                price_ok=_czsc_weaker(cur.amplitude, prev.amplitude, [k.amplitude for k in keys]),
                volume_ok=_czsc_weaker(cur.volume, prev.volume, [k.volume for k in keys]),
                length_ok=_czsc_weaker(cur.k_count, prev.k_count, [k.k_count for k in keys]),
            )
        )
    return out


def classify_segment_divergence_scope(
    segments: Sequence[Segment],
    segment_pivots: Sequence[Pivot],
    divergences: Sequence[SegmentDivergence],
) -> list[SegmentDivergence]:
    """给每个段背驰标注形态归属 (趋势 / 盘整), 判据同笔级。

    段级中枢 (``nested_level=1``) 的 ``start_index/end_index`` 是**线段下标**,
    与段背驰的 ``segment_index`` 同一坐标系, 可直接比较。
    """
    out: list[SegmentDivergence] = []
    for d in divergences:
        cur = segments[d.segment_index]
        direction = cur.direction
        same_dir = [
            p for p in segment_pivots if p.direction == direction and p.end_index < d.segment_index
        ]
        scope = "consolidation"
        if len(same_dir) >= 2:
            prev_p, last_p = same_dir[-2], same_dir[-1]
            trending = last_p.zg < prev_p.zd if direction == "down" else last_p.zd > prev_p.zg
            if trending:
                scope = "trend"
        out.append(replace(d, scope=scope))
    return out


def _pivot_direction_after(pivots: Sequence[Pivot], stroke_index: int) -> str | None:
    """返回包含该笔的最新中枢方向。"""
    for p in pivots:
        if p.start_index <= stroke_index <= p.end_index:
            return p.direction
    return None


_FIRST_POINT_WINDOWS = (21, 19, 17, 15, 13, 11, 9, 7, 5)
_THIRD_POINT_REACH = 1.618


def _stroke_high(s: Stroke) -> float:
    return max(s.start.price, s.end.price)


def _stroke_low(s: Stroke) -> float:
    return min(s.start.price, s.end.price)


def _check_first_point(bis: Sequence[Stroke], last_direction: str) -> bool:
    """czsc ``check_first_buy`` / ``check_first_sell`` 的结构判定 (一买以向下笔收尾)。

    - 奇数笔, 首末同向且与 ``last_direction`` 一致;
    - 一买: 首笔高点是窗口最高、末笔低点是窗口最低 (一卖镜像);
    - 关键笔 = 首笔 + 之后每个比前一同向笔创新低 (新高) 的同向笔;
    - 价差衰减 AND (成交量衰减 OR 长度缩短), 比较基准 = max(倒数第三笔, 关键笔均值)。
    """
    if len(bis) % 2 != 1 or bis[0].direction != last_direction or bis[-1].direction != last_direction:
        return False
    down = last_direction == "down"
    highs = [_stroke_high(b) for b in bis]
    lows = [_stroke_low(b) for b in bis]
    if down and (max(highs) != highs[0] or min(lows) != lows[-1]):
        return False
    if not down and (min(lows) != lows[0] or max(highs) != highs[-1]):
        return False
    keys = [bis[0]]
    for k in range(2, len(bis) - 2, 2):
        prev_extreme = _stroke_low(bis[k - 2]) if down else _stroke_high(bis[k - 2])
        extreme = _stroke_low(bis[k]) if down else _stroke_high(bis[k])
        if (extreme < prev_extreme) if down else (extreme > prev_extreme):
            keys.append(bis[k])
    last, prev = bis[-1], bis[-3]
    price_ok = _czsc_weaker(last.amplitude, prev.amplitude, [k.amplitude for k in keys])
    volume_ok = _czsc_weaker(last.volume, prev.volume, [k.volume for k in keys])
    length_ok = _czsc_weaker(last.bar_count, prev.bar_count, [k.bar_count for k in keys])
    return price_ok and (volume_ok or length_ok)


def _third_point_within_reach(
    strokes: Sequence[Stroke], start: int, pull: int, breakout: str
) -> bool:
    """7B: 三买回抽不能离中枢太远 (czsc ``cxt_third_buy_V230228`` 的 tb_price 条件)。

    三买: 回抽低点 < 区间最低点 + 1.618 × 关键向上笔幅度均值;
    关键向上笔 = 中枢起点以来首个向上笔 + 之后每个创新高的向上笔。三卖镜像。
    区间 = 中枢首笔至回抽笔。
    """
    window = strokes[start : pull + 1]
    keys: list[Stroke] = []
    for st in window[:-1]:
        if st.direction != breakout:
            continue
        if not keys or (
            _stroke_high(st) > _stroke_high(keys[-1])
            if breakout == "up"
            else _stroke_low(st) < _stroke_low(keys[-1])
        ):
            keys.append(st)
    if not keys:
        return False
    reach = _THIRD_POINT_REACH * _mean([k.amplitude for k in keys])
    if breakout == "up":
        return strokes[pull].end.price < min(_stroke_low(st) for st in window) + reach
    return strokes[pull].end.price > max(_stroke_high(st) for st in window) - reach


def build_signals(
    strokes: Sequence[Stroke],
    pivots: Sequence[Pivot],
    segments: Sequence[Segment],
    divergences: Sequence[Divergence],
    params: ChanParams,
) -> list[ChanSignal]:
    """构造一/二/三类买卖点。

    规则 (与 §4.7 一致, 全部基于笔级几何, 不依赖 MACD 等指标列):

    - **一类买点**: 下跌趋势 (最后两个下跌中枢依次降低) 中, 最后一笔
      出现底背驰 (笔背离成立) → 该笔终点为一买;
    - **二类买点**: 一买之后的回抽笔不跌破一买低点 → 二买
      (回抽笔自身背驰只作「加强」标注, 不是必要条件);
    - **三类买点**: 向上离开中枢 (笔终点突破中枢上沿 ZG) 后, 回抽笔的低点
      不回中枢 (低点 > ZG) → 三买;
    - 卖点取镜像规则。
    """
    signals: list[ChanSignal] = []
    n = len(strokes)
    if n == 0:
        return signals

    # 背驰形态归属在此统一判定, 调用方不必预先分类
    divergences = classify_divergence_scope(strokes, pivots, divergences)
    div_by_index = {d.stroke_index: d for d in divergences}

    # ── 一买 / 一卖 ────────────────────────────────────────────
    for d in divergences:
        if not d.diverged:
            continue
        # 盘整背驰只作结构标记, 不产生买卖点 (spec §4.7 盘整背驰处置口径)。
        # scope == "trend" 已按「该笔之前完成的最后两个同向中枢」判定趋势;
        # 这里不能再用全体中枢 (含背驰笔之后才形成的中枢), 否则后续行情会改写历史一买/一卖。
        if d.scope != "trend":
            continue
        cur = strokes[d.stroke_index]
        prior_same_dir = [
            p for p in pivots if p.direction == cur.direction and p.end_index < d.stroke_index
        ]
        if not prior_same_dir:
            continue
        if cur.direction == "down":
            # 一买: 下跌趋势中的底背驰 (取趋势内最后一笔的背驰)
            last_down_pivot = prior_same_dir[-1]
            if cur.start.date < last_down_pivot.end_date:
                continue
            signals.append(
                ChanSignal(
                    kind="b1",
                    label="一买",
                    date=cur.end.date,
                    price=cur.end.price,
                    bar_index=cur.end.bar_index,
                    confirmed_date=cur.confirmed_date,
                    level=params.level,
                    detail={**d.detail(strokes), "rule": "下跌趋势底背驰"},
                )
            )
        else:
            last_up_pivot = prior_same_dir[-1]
            if cur.start.date < last_up_pivot.end_date:
                continue
            signals.append(
                ChanSignal(
                    kind="s1",
                    label="一卖",
                    date=cur.end.date,
                    price=cur.end.price,
                    bar_index=cur.end.bar_index,
                    confirmed_date=cur.confirmed_date,
                    level=params.level,
                    detail={**d.detail(strokes), "rule": "上涨趋势顶背驰"},
                )
            )

    # ── 二买 / 二卖 ────────────────────────────────────────────
    b1s = [s for s in signals if s.kind == "b1"]
    for b1 in b1s:
        b1_stroke = next(
            (i for i, s in enumerate(strokes) if s.end.date == b1.date and s.direction == "down"),
            None,
        )
        if b1_stroke is None:
            continue
        pullback = b1_stroke + 2  # 一买后的回抽笔
        if pullback >= n or strokes[pullback].direction != "down":
            continue
        if strokes[pullback].end.price <= strokes[b1_stroke].end.price:
            continue  # 跌破一买低点 → 不是二买
        div = div_by_index.get(pullback)
        # 缠论原文的「二买」= 一买之后的第一次回调**不破一买低点**;
        # 回抽笔自身是否背驰只是「加强」, 不是必要条件
        # (旧实现把背驰当必要条件 → 实测 400 只样本二买恒为 0, 买点几乎绝迹)。
        signals.append(
            ChanSignal(
                kind="b2",
                label="二买",
                date=strokes[pullback].end.date,
                price=strokes[pullback].end.price,
                bar_index=strokes[pullback].end.bar_index,
                confirmed_date=strokes[pullback].confirmed_date,
                level=params.level,
                detail={
                    **({"cur_stroke_index": pullback} if div else {}),
                    "rule": "一买后回抽不破前低",
                    "pullback_diverged": bool(div and div.diverged),
                    "b1_date": b1.date,
                    "b1_price": b1.price,
                },
            )
        )

    s1s = [s for s in signals if s.kind == "s1"]
    for s1 in s1s:
        s1_stroke = next(
            (i for i, s in enumerate(strokes) if s.end.date == s1.date and s.direction == "up"),
            None,
        )
        if s1_stroke is None:
            continue
        pullback = s1_stroke + 2
        if pullback >= n or strokes[pullback].direction != "up":
            continue
        if strokes[pullback].end.price >= strokes[s1_stroke].end.price:
            continue
        div = div_by_index.get(pullback)
        # 与二买镜像: 反抽不破一卖高点即为二卖, 顶背驰只是「加强」
        signals.append(
            ChanSignal(
                kind="s2",
                label="二卖",
                date=strokes[pullback].end.date,
                price=strokes[pullback].end.price,
                bar_index=strokes[pullback].end.bar_index,
                confirmed_date=strokes[pullback].confirmed_date,
                level=params.level,
                detail={
                    **({"cur_stroke_index": pullback} if div else {}),
                    "rule": "一卖后反抽不破前高",
                    "pullback_diverged": bool(div and div.diverged),
                    "s1_date": s1.date,
                    "s1_price": s1.price,
                },
            )
        )

    # ── 三买 / 三卖 ────────────────────────────────────────────
    # 向上突破中枢 ZG 之后的第一次回抽不回到中枢 → 三买 (向下镜像 → 三卖)。
    # 从中枢最后一笔起扫: 突破笔若与中枢区间有重叠会被延伸并入中枢 (end_index 即突破笔),
    # 紧随其后的离开笔才是第一次回抽; 从 end_index+1 起扫会跳过它, 错拿下一组笔。
    for p in pivots:
        for i in range(p.end_index, n):
            if strokes[i].direction == "up" and strokes[i].end.price > p.zg:
                pull = next(
                    (
                        j
                        for j in range(i + 1, n)
                        if strokes[j].direction == "down"
                    ),
                    None,
                )
                if (
                    pull is not None
                    and strokes[pull].end.price > p.zg
                    and _third_point_within_reach(strokes, p.start_index, pull, "up")
                ):
                    signals.append(
                        ChanSignal(
                            kind="b3",
                            label="三买",
                            date=strokes[pull].end.date,
                            price=strokes[pull].end.price,
                            bar_index=strokes[pull].end.bar_index,
                            confirmed_date=strokes[pull].confirmed_date,
                            level=params.level,
                            detail={
                                "rule": "上破中枢 ZG 后回抽不回中枢",
                                "pivot_zg": round(p.zg, 6),
                                "pivot_zd": round(p.zd, 6),
                                "break_stroke_index": i,
                            },
                        )
                    )
                break
            if strokes[i].direction == "down" and strokes[i].end.price < p.zd:
                pull = next(
                    (
                        j
                        for j in range(i + 1, n)
                        if strokes[j].direction == "up"
                    ),
                    None,
                )
                if (
                    pull is not None
                    and strokes[pull].end.price < p.zd
                    and _third_point_within_reach(strokes, p.start_index, pull, "down")
                ):
                    signals.append(
                        ChanSignal(
                            kind="s3",
                            label="三卖",
                            date=strokes[pull].end.date,
                            price=strokes[pull].end.price,
                            bar_index=strokes[pull].end.bar_index,
                            confirmed_date=strokes[pull].confirmed_date,
                            level=params.level,
                            detail={
                                "rule": "下破中枢 ZD 后反抽不回中枢",
                                "pivot_zg": round(p.zg, 6),
                                "pivot_zd": round(p.zd, 6),
                                "break_stroke_index": i,
                            },
                        )
                    )
                break

    # ── 结构一买 / 结构一卖 (4C: czsc cxt_first_buy_V221126) ───────────
    # 不看中枢: 最近 21/19/.../5 笔构成下行 (上行) 结构且末笔力度衰减。
    # 与上面的趋势一买并列输出, 两套口径互不替代。
    for i in range(n):
        cur = strokes[i]
        for size in _FIRST_POINT_WINDOWS:
            if i - size + 1 < 0:
                continue
            window = strokes[i - size + 1 : i + 1]
            if not _check_first_point(window, cur.direction):
                continue
            is_buy = cur.direction == "down"
            signals.append(
                ChanSignal(
                    kind="b1s" if is_buy else "s1s",
                    label="结构一买" if is_buy else "结构一卖",
                    date=cur.end.date,
                    price=cur.end.price,
                    bar_index=cur.end.bar_index,
                    confirmed_date=cur.confirmed_date,
                    level=params.level,
                    detail={
                        "rule": "czsc 结构一买: 下行结构末笔力度衰减"
                        if is_buy
                        else "czsc 结构一卖: 上行结构末笔力度衰减",
                        "window_strokes": size,
                    },
                )
            )
            break

    # 去重: 同一位置同一类型只保留一条 (不同中枢可能指向同一次突破/回抽)
    unique: dict[tuple[str, str], ChanSignal] = {}
    for sig in signals:
        unique.setdefault((sig.kind, sig.date), sig)
    signals = sorted(unique.values(), key=lambda s: (s.bar_index, s.kind))
    return signals


# ================================================================
# 主入口
# ================================================================


def _attach_volumes(
    strokes: list[Stroke],
    segments: list[Segment],
    merged: Sequence[MergedBar],
    dates: Sequence[str],
    volumes: Sequence[float],
) -> tuple[list[Stroke], list[Segment]]:
    """给笔 / 线段填成交量 (背驰的成交量力度口径)。

    笔: czsc ``get_power_volume`` = 笔合并 K 去掉首尾 (两端分型的外侧 K) 后的成交量,
    即起点分型中间合并 K 至终点分型中间合并 K 覆盖的原始 K 线成交量之和。
    段: 段起点至段终点 (极值点) 的原始 K 线成交量之和。
    """
    prefix = [0.0]
    for v in volumes:
        prefix.append(prefix[-1] + float(v or 0.0))

    def _sum(lo: int, hi: int) -> float:
        return prefix[hi + 1] - prefix[lo] if hi >= lo else 0.0

    strokes = [
        replace(
            st,
            volume=_sum(
                merged[st.start.merged_index].start_index,
                merged[st.end.merged_index].end_index,
            ),
        )
        for st in strokes
    ]
    date_index = {d: i for i, d in enumerate(dates)}
    segments = [
        replace(
            seg,
            volume=_sum(
                strokes[seg.start_index].start.bar_index,
                date_index.get(seg.end_date, strokes[seg.start_index].start.bar_index),
            ),
        )
        for seg in segments
    ]
    return strokes, segments


def analyze(
    bars: pl.DataFrame,
    params: ChanParams | None = None,
    factors: pl.DataFrame | None = None,
    symbol: str = "",
) -> ChanStructure:
    """对一组原始价 K 线做完整缠论结构分析。

    ``bars`` 必须含 ``date`` / ``high`` / ``low`` / ``close`` 四列, 其中价格
    视为**原始价**; 若同时含 ``raw_high`` / ``raw_low`` / ``raw_close``, 以其为准。
    ``factors`` 为复权因子表 (含 ``trade_date`` / ``ex_factor``, 单标的)。
    """
    params = params or ChanParams()
    params.validate()

    if bars is None or bars.is_empty():
        raise ValueError("bars 为空")
    if len(bars) < 3:
        raise ValueError("K 线不足 3 根, 无法构成一个分型")

    series = apply_price_mode(bars, factors, params)
    merged = merge_klines(series.high, series.low, series.dates)
    fractals = find_fractals(merged, params)
    strokes = build_strokes(fractals, params)
    segments = build_segments(strokes, params)
    has_volume = "volume" in bars.columns
    if has_volume:
        strokes, segments = _attach_volumes(
            strokes, segments, merged, series.dates, bars["volume"].fill_null(0).to_list()
        )
    pivots = build_pivots(strokes, params)
    trend = classify_trend(pivots, strokes)
    divergences = detect_bi_divergence(strokes, params)
    divergences = classify_divergence_scope(strokes, pivots, divergences)
    signals = build_signals(strokes, pivots, segments, divergences, params)

    # 段级别: 中枢 + 背驰 (与笔级并行, 不参与笔级买卖点判定)
    segment_pivots = build_segment_pivots(segments, params)
    segment_divergences = detect_segment_divergence(segments, params)
    segment_divergences = classify_segment_divergence_scope(
        segments, segment_pivots, segment_divergences
    )

    status = "ok"
    warnings: list[str] = []
    if len(strokes) == 0:
        status = "insufficient_data"
        warnings.append("未构成任何笔")
    if series.adj_factor_missing:
        warnings.append("adj_factor_missing: 无复权因子数据, 已退化为原始价")
    if not has_volume:
        warnings.append("volume_missing: 无成交量数据, 背驰只按价差与长度判定")

    return ChanStructure(
        symbol=symbol,
        price_mode=params.price_mode,
        adj_anchor_date=series.adj_anchor_date,
        level=params.level,
        dates=list(series.dates),
        closes=list(series.close),
        raw_closes=list(series.raw_close),
        highs=list(series.high),
        lows=list(series.low),
        fractals=list(fractals),
        strokes=list(strokes),
        segments=list(segments),
        pivots=list(pivots),
        signals=list(signals),
        trend=trend,
        status=status,
        adj_factor_missing=series.adj_factor_missing,
        warnings=warnings,
        divergences=list(divergences),
        segment_pivots=list(segment_pivots),
        segment_divergences=list(segment_divergences),
    )


# ================================================================
# 周线 / 月线 (由日线重采样, 2026-12-01)
# ================================================================

RESAMPLED_LEVELS = (ChanLevel.WEEK, ChanLevel.MONTH)


def resample_bars(
    bars: pl.DataFrame,
    factors: pl.DataFrame | None,
    params: ChanParams,
    level: ChanLevel,
) -> tuple[pl.DataFrame, AdjustedSeries]:
    """把日线**先按 price_mode 复权, 再**合成周线 / 月线。

    先复权再合成, 周期内跨除权日时高低点不会被除权缺口扭曲。
    周期按自然周 (ISO 周) / 自然月划分; K 线日期取该周期**最后一个交易日**,
    便于与日线对齐。高 = 周期最高, 低 = 周期最低, 收 = 最后一日收盘,
    成交量 = 求和; ``raw_close`` 另存原始收盘 (同样取最后一日)。

    返回 ``(重采样后的 K 线, 日线复权序列)``; K 线的价格列已是复权后价格,
    之后应以 ``price_mode="raw"`` 送入分析, 不能再复权一次。
    """
    if level not in RESAMPLED_LEVELS:
        raise ValueError(f"resample_bars 只支持 {[lv.value for lv in RESAMPLED_LEVELS]}, 收到 {level}")
    series = apply_price_mode(bars, factors, params)
    frame = pl.DataFrame(
        {
            "date": [_date.fromisoformat(d) for d in series.dates],
            "high": series.high,
            "low": series.low,
            "close": series.close,
            "raw_close_src": series.raw_close,
            "volume": (
                [float(v) for v in bars["volume"].fill_null(0).to_list()]
                if "volume" in bars.columns
                else [0.0] * len(series.dates)
            ),
        }
    )
    if level == ChanLevel.WEEK:
        key = pl.col("date").dt.iso_year() * 100 + pl.col("date").dt.week()
    else:
        key = pl.col("date").dt.year() * 100 + pl.col("date").dt.month()
    out = (
        frame.with_columns(key.alias("_period"))
        .group_by("_period", maintain_order=True)
        .agg(
            pl.col("date").last(),
            pl.col("high").max(),
            pl.col("low").min(),
            pl.col("close").last(),
            pl.col("raw_close_src").last().alias("raw_close"),
            pl.col("volume").sum(),
        )
        .sort("date")
        .select(
            pl.col("date").cast(pl.Utf8),
            pl.col("high").alias("raw_high"),
            pl.col("low").alias("raw_low"),
            pl.col("close").alias("raw_close_adj"),
            "raw_close",
            "volume",
        )
    )
    return out, series


def analyze_level(
    daily_bars: pl.DataFrame,
    params: ChanParams | None = None,
    factors: pl.DataFrame | None = None,
    symbol: str = "",
) -> ChanStructure:
    """按 ``params.level`` 分析: 日线直接分析, 周线 / 月线先由日线重采样。

    笔、线段、中枢、背驰算法与日线完全相同 (含 ``min_k_count``), 只是 K 线粒度不同。
    结果里的 ``price_mode`` / ``adj_anchor_date`` 回显日线复权口径, ``raw_closes``
    为每根周期 K 线最后一日的原始收盘。
    """
    params = params or ChanParams()
    if params.level not in RESAMPLED_LEVELS:
        return analyze(daily_bars, params, factors=factors, symbol=symbol)
    params.validate()
    if daily_bars is None or daily_bars.is_empty():
        raise ValueError("bars 为空")
    resampled, series = resample_bars(daily_bars, factors, params, params.level)
    if len(resampled) < 3:
        raise ValueError("K 线不足 3 根, 无法构成一个分型")
    feed = resampled.select(
        "date", "raw_high", "raw_low", pl.col("raw_close_adj").alias("raw_close"), "volume"
    )
    structure = analyze(feed, replace(params, price_mode="raw"), symbol=symbol)
    warnings = [w for w in structure.warnings if not w.startswith("volume_missing")]
    if "volume" not in daily_bars.columns:
        warnings.append("volume_missing: 无成交量数据, 背驰只按价差与长度判定")
    if series.adj_factor_missing:
        warnings.append("adj_factor_missing: 无复权因子数据, 已退化为原始价")
    return replace(
        structure,
        price_mode=params.price_mode,
        adj_anchor_date=series.adj_anchor_date,
        adj_factor_missing=series.adj_factor_missing,
        raw_closes=[float(v) for v in resampled["raw_close"].to_list()],
        warnings=warnings,
    )


def analyze_sublevel(
    daily_bars: pl.DataFrame,
    sub_bars: pl.DataFrame,
    params: ChanParams | None = None,
    factors: pl.DataFrame | None = None,
    symbol: str = "",
) -> ChanStructure:
    """日线内的次级别递归分析 (§4.8 预留)。

    M0/M1 **不实现**, 按 fail-closed 原则直接报错, 不返回空结构冒充成功。
    """
    raise NotImplementedError(
        "次级别递归分析尚未实现 (M2 之后); 目标级别: "
        f"{getattr(sub_level_of((params or ChanParams()).level), 'value', None)}"
    )


__all__ = [
    "AdjustedSeries",
    "ChanLevel",
    "ChanParams",
    "ChanSignal",
    "ChanStructure",
    "Divergence",
    "Fractal",
    "MergedBar",
    "Pivot",
    "Segment",
    "SegmentDivergence",
    "Stroke",
    "analyze",
    "analyze_level",
    "analyze_sublevel",
    "resample_bars",
    "apply_price_mode",
    "build_pivots",
    "build_segment_pivots",
    "build_segments",
    "build_signals",
    "build_strokes",
    "classify_divergence_scope",
    "classify_segment_divergence_scope",
    "classify_trend",
    "detect_bi_divergence",
    "detect_segment_divergence",
    "find_fractals",
    "merge_klines",
    "sub_level_of",
]
