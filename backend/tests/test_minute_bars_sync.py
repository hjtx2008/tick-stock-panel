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
