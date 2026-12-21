"""多周期分钟 K 同步: 分段、小批量、重试、去重、增量起点 (假客户端, 不访问网络)。"""
from __future__ import annotations

import calendar
from datetime import date, datetime

import polars as pl

from app.services import minute_bars_sync as mbs


class _FakeKlines:
    def __init__(self, fail_times: int = 0, fail_symbol: str | None = None) -> None:
        self.calls: list[tuple[int, str, int, int]] = []
        self.fail_times = fail_times
        self.fail_symbol = fail_symbol

    def batch(self, symbols, *, period, adjust, start_time, end_time, count, as_dataframe, show_progress):
        assert adjust == "none" and not as_dataframe
        self.calls.append((len(symbols), period, start_time, end_time))
        if self.fail_symbol and self.fail_symbol in symbols:
            raise TimeoutError("boom")
        if self.fail_times > 0:
            self.fail_times -= 1
            raise TimeoutError("transient")
        # 每只每个交易日给 2 根 (周末不给), 时间戳 = UTC 毫秒 (北京 10:00 / 15:00)
        out = {}
        d = datetime.fromtimestamp(start_time / 1000).date()
        end = datetime.fromtimestamp(end_time / 1000).date()
        ts = []
        while d <= end:
            if d.weekday() < 5:
                for hh in (2, 7):  # UTC 02:00 / 07:00 = 北京 10:00 / 15:00
                    ts.append(calendar.timegm((d.year, d.month, d.day, hh, 0, 0)) * 1000)
            d = date.fromordinal(d.toordinal() + 1)
        for s in symbols:
            out[s] = {"timestamp": ts, "open": [1.0] * len(ts), "high": [2.0] * len(ts), "low": [0.5] * len(ts),
                      "close": [1.5] * len(ts), "volume": [10] * len(ts), "amount": [100.0] * len(ts)}
        return out


class _FakeClient:
    def __init__(self, **kw) -> None:
        self.klines = _FakeKlines(**kw)


def _syms(n: int) -> list[str]:
    return [f"{600000 + i}.SH" for i in range(n)]


def test_segments_and_batches(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mbs.time, "sleep", lambda s: None)
    client = _FakeClient()
    res = mbs.sync_period(tmp_path, _syms(250), "5m", date(2026, 11, 2), date(2026, 11, 30), client=client, rpm=600)
    # 29 天 → 15 天一段共 2 段; 250 只 → 每次 100 只共 3 批; 合计 6 次请求
    assert res.requests == 6 and not res.failed_symbols
    assert max(c[0] for c in client.klines.calls) == mbs.SYMBOLS_PER_REQUEST
    parts = sorted(p.name for p in mbs.minute_dir(tmp_path, "5m").iterdir())
    assert parts[0] == "date=2026-11-02" and len(parts) == 21  # 11 月 21 个工作日
    df = pl.read_parquet(mbs.minute_dir(tmp_path, "5m") / "date=2026-11-02" / "part.parquet")
    assert df.height == 250 * 2 and df["datetime"].dt.hour().unique().sort().to_list() == [10, 15]


def test_rerun_is_idempotent(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mbs.time, "sleep", lambda s: None)
    for _ in range(2):
        mbs.sync_period(tmp_path, _syms(3), "30m", date(2026, 11, 2), date(2026, 11, 6), client=_FakeClient(), rpm=600)
    df = pl.read_parquet(mbs.minute_dir(tmp_path, "30m") / "date=2026-11-03" / "part.parquet")
    assert df.height == 3 * 2


def test_transient_failure_retried(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mbs.time, "sleep", lambda s: None)
    res = mbs.sync_period(tmp_path, _syms(3), "5m", date(2026, 11, 2), date(2026, 11, 3),
                          client=_FakeClient(fail_times=2), rpm=600)
    assert not res.failed_symbols and res.rows_written == 3 * 2 * 2


def test_persistent_failure_recorded_others_written(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mbs.time, "sleep", lambda s: None)
    syms = _syms(150)  # 第 2 批 (后 50 只) 含 600120.SH
    res = mbs.sync_period(tmp_path, syms, "5m", date(2026, 11, 2), date(2026, 11, 2),
                          client=_FakeClient(fail_symbol="600120.SH"), rpm=600)
    assert sorted(res.failed_symbols) == sorted(syms[100:])
    df = pl.read_parquet(mbs.minute_dir(tmp_path, "5m") / "date=2026-11-02" / "part.parquet")
    assert df["symbol"].n_unique() == 100


def test_start_clamped_to_earliest_and_incremental_start(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mbs.time, "sleep", lambda s: None)
    res = mbs.sync_period(tmp_path, _syms(1), "30m", date(2020, 1, 1), date(2025, 10, 14), client=_FakeClient(), rpm=600)
    assert res.start == mbs.EARLIEST
    assert mbs.incremental_start(tmp_path, "30m", date(2026, 12, 21)) == date(2025, 10, 14)
    assert mbs.incremental_start(tmp_path, "5m", date(2026, 12, 21)) == mbs.EARLIEST  # 没有数据


def test_unsupported_period_rejected(tmp_path) -> None:
    import pytest

    with pytest.raises(ValueError):
        mbs.sync_period(tmp_path, _syms(1), "1m", date(2026, 11, 2), date(2026, 11, 2), client=_FakeClient())


def _m1(rows: list[tuple[str, str, float, float, float, float, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {"symbol": [r[0] for r in rows], "datetime": [datetime(2026, 12, 18, *map(int, r[1].split(":"))) for r in rows],
         "open": [r[2] for r in rows], "high": [r[3] for r in rows], "low": [r[4] for r in rows],
         "close": [r[5] for r in rows], "volume": [r[6] for r in rows]}
    )


def test_rebuild_first_bars_drops_zero_volume_placeholder() -> None:
    """真实样例 300076.SZ 2026-12-18: 09:30 为占位 (量 0, 价 = 昨收 3.63), 日K 开 3.68。"""
    m1 = _m1([
        ("300076.SZ", "09:30", 3.63, 3.63, 3.63, 3.63, 0),
        ("300076.SZ", "09:31", 3.68, 3.70, 3.66, 3.70, 257),
        ("300076.SZ", "09:35", 3.67, 3.68, 3.67, 3.68, 684),
        ("300076.SZ", "09:50", 3.70, 3.75, 3.69, 3.74, 300),
        ("300076.SZ", "10:05", 3.74, 3.80, 3.74, 3.79, 100),   # 不属于第一根 30m
    ])
    out = mbs.rebuild_first_bars(m1, {"300076.SZ": 3.68}, date(2026, 12, 18))
    r5 = out["5m"].row(0, named=True)
    assert (r5["open"], r5["high"], r5["low"]) == (3.68, 3.70, 3.66)       # 假低点 3.63 去掉
    assert r5["datetime"] == datetime(2026, 12, 18, 9, 35)
    r30 = out["30m"].row(0, named=True)
    assert (r30["open"], r30["high"], r30["low"]) == (3.68, 3.75, 3.66)
    assert r30["datetime"] == datetime(2026, 12, 18, 10, 0)


def test_rebuild_first_bars_keeps_real_auction_bar_and_includes_open() -> None:
    """09:30 有成交 (正常集合竞价) 时保留; 开盘价总在高低范围内。"""
    m1 = _m1([("600000.SH", "09:30", 10.0, 10.0, 10.0, 10.0, 500), ("600000.SH", "09:31", 10.1, 10.2, 10.05, 10.2, 300)])
    r = mbs.rebuild_first_bars(m1, {"600000.SH": 10.0}, date(2026, 12, 18))["5m"].row(0, named=True)
    assert (r["open"], r["high"], r["low"]) == (10.0, 10.2, 10.0)


def test_drop_halt_days() -> None:
    df = pl.DataFrame({"symbol": ["A", "A", "B", "B"],
                       "datetime": [datetime(2026, 12, 18, 10), datetime(2026, 12, 18, 15)] * 2,
                       "volume": [0.0, 0.0, 5.0, 0.0]})
    assert mbs.drop_halt_days(df)["symbol"].unique().to_list() == ["B"]


def test_patch_first_bars_only_touches_first_bar(tmp_path) -> None:
    day = date(2026, 12, 18)
    part = mbs.minute_dir(tmp_path, "5m") / f"date={day}" / "part.parquet"
    part.parent.mkdir(parents=True)
    pl.DataFrame({"symbol": ["X", "X"], "datetime": [datetime(2026, 12, 18, 9, 35), datetime(2026, 12, 18, 9, 40)],
                  "open": [1.0, 2.0], "high": [1.5, 2.5], "low": [0.5, 1.5], "close": [1.2, 2.2],
                  "volume": [10.0, 20.0], "amount": [1.0, 2.0]}).write_parquet(part)
    fix = {"5m": pl.DataFrame({"symbol": ["X"], "datetime": [datetime(2026, 12, 18, 9, 35)],
                               "open": [1.1], "high": [1.6], "low": [0.9]}), "30m": pl.DataFrame()}
    assert mbs._patch_first_bars(tmp_path, day, fix) == 1
    got = pl.read_parquet(part).sort("datetime")
    assert got.row(0, named=True)["open"] == 1.1 and got.row(0, named=True)["close"] == 1.2
    assert got.row(1, named=True)["open"] == 2.0
