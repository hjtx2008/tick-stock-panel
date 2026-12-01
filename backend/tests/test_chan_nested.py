"""区间套 (build_nested) 口径测试: 全部用构造数据, 不锁定真实股票。"""
from __future__ import annotations

from types import SimpleNamespace

from app.custom.chan.core import ChanLevel
from app.custom.chan.nested import build_nested


def _stroke(direction: str, start: str, end: str, p0: float, p1: float):
    return SimpleNamespace(
        direction=direction,
        start=SimpleNamespace(date=start, price=p0),
        end=SimpleNamespace(date=end, price=p1),
    )


def _structure(strokes, diverged: dict[int, str], first_date: str = "2000-01-01"):
    """``diverged``: {笔下标: scope}, 只有这些笔是已确认背驰。"""
    divs = [
        SimpleNamespace(stroke_index=i, diverged=True, scope=scope)
        for i, scope in diverged.items()
    ]
    # 一个未确认的候选: 不应进入链条
    divs.append(SimpleNamespace(stroke_index=0, diverged=False, scope="trend"))
    return SimpleNamespace(strokes=strokes, divergences=divs, dates=[first_date, "2026-12-01"])


def test_nested_chain_month_week_day_same_direction_end_inside_interval() -> None:
    month = _structure([_stroke("down", "2025-01-31", "2025-12-31", 20, 10)], {0: "trend"})
    week = _structure(
        [
            _stroke("down", "2025-09-05", "2025-12-26", 15, 10),   # 终点在月线区间内 → 套上
            _stroke("up", "2025-12-26", "2026-01-30", 10, 12),     # 方向不同 → 不套
            _stroke("down", "2026-02-06", "2026-03-27", 12, 11),   # 终点在区间外 → 不套
        ],
        {0: "consolidation", 1: "trend", 2: "trend"},
    )
    day = _structure(
        [_stroke("down", "2025-12-01", "2025-12-24", 11, 10)], {0: "trend"},
        first_date="2025-06-01",
    )
    roots = build_nested({ChanLevel.MONTH: month, ChanLevel.WEEK: week, ChanLevel.DAY: day})

    month_root = roots[0]
    assert (month_root.level, month_root.scope, month_root.depth()) == (ChanLevel.MONTH, "trend", 3)
    [w] = month_root.children
    assert (w.level, w.scope, w.end_date) == (ChanLevel.WEEK, "consolidation", "2025-12-26")
    [d] = w.children
    assert (d.level, d.end_date) == (ChanLevel.DAY, "2025-12-24")
    # 没被月线套住的周线背驰单独成链 (允许链条从周线起); 已套入的不重复成链
    week_roots = [r for r in roots if r.level == ChanLevel.WEEK]
    assert [r.end_date for r in week_roots] == ["2026-01-30", "2026-03-27"]
    assert len(roots) == 3


def test_nested_marks_next_level_not_covered_when_sample_starts_later() -> None:
    week = _structure([_stroke("up", "2019-01-04", "2019-03-08", 37, 48)], {0: "trend"})
    day = _structure([], {}, first_date="2025-11-19")
    [root] = build_nested({ChanLevel.WEEK: week, ChanLevel.DAY: day})
    assert root.children == [] and root.next_level_covered is False


def test_nested_lowest_level_divergence_alone_is_not_a_chain() -> None:
    day = _structure([_stroke("down", "2026-11-01", "2026-11-20", 11, 10)], {0: "trend"})
    week = _structure([], {})
    assert build_nested({ChanLevel.WEEK: week, ChanLevel.DAY: day}) == []
