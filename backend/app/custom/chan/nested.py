"""区间套: 月线 → 周线 → 日线 逐级套背驰 (2026-12-01, 区间套第 2 阶段)。

口径 (使用者确认):
- **区间** = 高级别一笔**已确认背驰**的笔, 从起点到终点的日期范围 (含两端);
- **套入** = 次级别里**同方向**、已确认背驰的笔, 终点日期落在该区间内;
- 链条从月线起, 也允许从周线起 (没有被任何月线区间套住的周线背驰);
- 每个节点注明趋势背驰 / 盘整背驰, 不因盘整背驰剔除。

周线 / 月线 K 线的日期是该周期**最后一个交易日**, 所以区间终点覆盖整个末周期,
起点那个周期里早于周期末日的次级别终点会落在区间外 (背驰笔的终点在区间末端附近,
不受影响)。

结果只用于页面展示, 不进选股与信号 (使用者选 A)。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from app.custom.chan.core import ChanLevel, ChanStructure, Divergence, Stroke

# 从高到低; 区间套只在相邻级别之间套
NESTED_LEVELS: tuple[ChanLevel, ...] = (ChanLevel.MONTH, ChanLevel.WEEK, ChanLevel.DAY)


@dataclass
class NestedNode:
    """链条上的一个节点: 某级别一笔已确认背驰的笔。"""

    level: ChanLevel
    direction: str          # 背驰笔方向: down = 下跌背驰 (底), up = 上涨背驰 (顶)
    scope: str              # trend / consolidation
    stroke_index: int
    start_date: str
    end_date: str
    start_price: float
    end_price: float
    children: list[NestedNode] = field(default_factory=list)
    # 次级别样本是否覆盖本节点区间 (日线只取最近 N 日, 早期区间可能套不到日线)
    next_level_covered: bool = True

    def depth(self) -> int:
        """链条深度: 1 = 只有本级别, 2 = 套到次级别, 3 = 套到第三级。"""
        return 1 + max((c.depth() for c in self.children), default=0)


def _confirmed(structure: ChanStructure) -> list[tuple[Divergence, Stroke]]:
    return [
        (d, structure.strokes[d.stroke_index])
        for d in structure.divergences
        if d.diverged and 0 <= d.stroke_index < len(structure.strokes)
    ]


def _node(level: ChanLevel, d: Divergence, s: Stroke) -> NestedNode:
    return NestedNode(
        level=level,
        direction=s.direction,
        scope=d.scope,
        stroke_index=d.stroke_index,
        start_date=s.start.date,
        end_date=s.end.date,
        start_price=s.start.price,
        end_price=s.end.price,
    )


def build_nested(structures: dict[ChanLevel, ChanStructure]) -> list[NestedNode]:
    """按月 → 周 → 日构造区间套链条 (树): 返回各条链的根节点, 按区间起点排序。

    ``structures`` 缺某级别时, 链条在该级别处中断。同一个次级别背驰可以同时
    套进多个高级别区间 (区间可能相邻共用端点), 各自作为子节点出现。
    """
    levels = [lv for lv in NESTED_LEVELS if lv in structures]
    pools: dict[ChanLevel, list[tuple[Divergence, Stroke]]] = {
        lv: _confirmed(structures[lv]) for lv in levels
    }

    def attach(node: NestedNode, child_levels: Sequence[ChanLevel]) -> None:
        if not child_levels:
            return
        child = child_levels[0]
        sample_dates = structures[child].dates
        node.next_level_covered = bool(sample_dates) and sample_dates[0] <= node.start_date
        for d, s in pools[child]:
            if s.direction == node.direction and node.start_date <= s.end.date <= node.end_date:
                sub = _node(child, d, s)
                attach(sub, child_levels[1:])
                node.children.append(sub)

    roots: list[NestedNode] = []
    claimed: set[tuple[ChanLevel, int]] = set()
    for i, lv in enumerate(levels[:-1]):  # 最低级别不单独作为链条起点
        for d, s in pools[lv]:
            if (lv, d.stroke_index) in claimed:
                continue
            root = _node(lv, d, s)
            attach(root, levels[i + 1:])
            roots.append(root)
            _claim(root, claimed)
    roots.sort(key=lambda n: (n.start_date, NESTED_LEVELS.index(n.level)))
    return roots


def _claim(node: NestedNode, claimed: set[tuple[ChanLevel, int]]) -> None:
    """已经作为子节点出现的背驰, 不再单独作为链条起点。"""
    for c in node.children:
        claimed.add((c.level, c.stroke_index))
        _claim(c, claimed)


__all__ = ["NESTED_LEVELS", "NestedNode", "build_nested"]
