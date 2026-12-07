"""复权因子写入前的涨跌停自检。"""
from __future__ import annotations

from datetime import date

import polars as pl

from app.services.adj_factor_guard import validate_new_factors


def _closes(rows: list[tuple[str, str, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {"symbol": [r[0] for r in rows], "date": [date.fromisoformat(r[1]) for r in rows],
         "close": [r[2] for r in rows]}
    )


def _factors(rows: list[tuple[str, str, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {"symbol": [r[0] for r in rows], "trade_date": [date.fromisoformat(r[1]) for r in rows],
         "ex_factor": [r[2] for r in rows]}
    )


def test_rejects_cumulative_ratio_written_as_event_factor() -> None:
    """2026-09-11 600410 的真实错误: 当天无除权, 却写入了 9.097 (后复权/原始价的累积比值)。"""
    closes = _closes([("600410.SH", "2026-09-10", 14.02), ("600410.SH", "2026-09-11", 15.42)])
    out = validate_new_factors(_factors([("600410.SH", "2026-09-11", 9.097276)]), None, closes=closes)  # type: ignore[arg-type]
    assert out.is_empty()


def test_keeps_genuine_dividend_and_bonus_factors() -> None:
    closes = _closes([
        # 每股分红 0.5 元: 前收 10 → 参考价 9.5, 当天收 9.6
        ("000001.SZ", "2026-07-01", 10.0), ("000001.SZ", "2026-07-02", 9.6),
        # 10 送 10 (因子 2.0): 前收 20 → 参考价 10, 当天涨停 11
        ("600000.SH", "2026-07-01", 20.0), ("600000.SH", "2026-07-02", 11.0),
        # 创业板 10 转 10 后 +18% (20% 涨跌停内)
        ("300750.SZ", "2026-07-01", 40.0), ("300750.SZ", "2026-07-02", 23.6),
    ])
    new = _factors([
        ("000001.SZ", "2026-07-02", 10.0 / 9.5),
        ("600000.SH", "2026-07-02", 2.0),
        ("300750.SZ", "2026-07-02", 2.0),
    ])
    out = validate_new_factors(new, None, closes=closes)  # type: ignore[arg-type]
    assert out.height == 3


def test_board_specific_limits() -> None:
    """同样 +18%: 主板超出 10%+2% 被拒, 创业板在 20% 内保留。"""
    closes = _closes([
        ("600001.SH", "2026-07-01", 10.0), ("600001.SH", "2026-07-02", 11.8),
        ("300001.SZ", "2026-07-01", 10.0), ("300001.SZ", "2026-07-02", 11.8),
    ])
    new = _factors([("600001.SH", "2026-07-02", 1.0), ("300001.SZ", "2026-07-02", 1.0)])
    out = validate_new_factors(new, None, closes=closes)  # type: ignore[arg-type]
    assert out["symbol"].to_list() == ["300001.SZ"]


def test_untestable_rows_pass_through() -> None:
    """本地没有除权日或前一日的日 K (未来已公告事件 / 新股) → 放行。"""
    closes = _closes([("600002.SH", "2026-07-02", 10.0)])  # 只有当天, 没有前一日
    new = _factors([("600002.SH", "2026-07-02", 5.0), ("600003.SH", "2026-12-31", 1.01)])
    out = validate_new_factors(new, None, closes=closes)  # type: ignore[arg-type]
    assert out.height == 2


def test_only_bad_rows_dropped_and_schema_kept() -> None:
    closes = _closes([
        ("600410.SH", "2026-09-10", 14.02), ("600410.SH", "2026-09-11", 15.42),
        ("000001.SZ", "2026-07-01", 10.0), ("000001.SZ", "2026-07-02", 9.6),
    ])
    new = _factors([("600410.SH", "2026-09-11", 9.097276), ("000001.SZ", "2026-07-02", 10.0 / 9.5)])
    out = validate_new_factors(new, None, closes=closes)  # type: ignore[arg-type]
    assert out.columns == new.columns and out.schema == new.schema
    assert out["symbol"].to_list() == ["000001.SZ"]


def test_reads_local_daily_when_closes_not_given(tmp_path) -> None:
    daily = tmp_path / "kline_daily" / "date=2026-09-11"
    daily.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600410.SH", "600410.SH"],
        "date": [date(2026, 9, 10), date(2026, 9, 11)],
        "open": [14.0, 14.2], "high": [14.5, 15.4], "low": [13.9, 14.2], "close": [14.02, 15.42],
        "volume": [1.0, 1.0], "amount": [1.0, 1.0],
    }).write_parquet(daily / "part.parquet")
    out = validate_new_factors(_factors([("600410.SH", "2026-09-11", 9.097276)]), tmp_path)
    assert out.is_empty()
