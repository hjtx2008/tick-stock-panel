"""多周期分钟 K 线同步 (5 分钟 / 30 分钟), 供缠论次级别分析使用 (2026-12-20)。

数据源: TickFlow ``kline.minute.batch`` (Pro 档), 不复权 (adjust="none"), 与日 K 同口径;
复权由使用方用 adj_factor 表处理, 存下来的历史不会因新的除权事件而过期。

存储: ``data/kline_minute_{period}/date=YYYY-MM-DD/part.parquet``,
列 = symbol, datetime(北京墙钟), open, high, low, close, volume(手), amount。
与现有 1 分钟表 ``kline_minute`` (前复权, 供分时 / 分钟回测) 分开存放, 互不影响。

拉取策略 (分时间段、小批量):
- 时间段: 5 分钟半个月一段、30 分钟三个月一段 → 每只每次约 500 根, 远低于单次 5000 根上限;
- 每次请求 100 只 (接口单批上限);
- 3 个并发 + 全局限速 (不超过接口 rpm - 2);
- 单次失败重试 3 次 (退避); 仍失败的批次记入结果, 重跑即可补上 (写入按 symbol+datetime 去重);
- 每个时间段拉完立即落盘, 中断后重跑从头再来也不会产生重复。

TickFlow 分钟数据只保留约 14 个月 (2026-12 实测最早到 2025-10-13), 更早的无法获取。
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

PERIODS: tuple[str, ...] = ("5m", "30m")
BARS_PER_DAY = {"5m": 48, "30m": 8}
# 每个时间段的自然日长度: 5 分钟 ≈ 10 个交易日, 30 分钟 ≈ 60 个交易日 → 每只每段约 480 根
SEGMENT_DAYS = {"5m": 15, "30m": 90}
SYMBOLS_PER_REQUEST = 100
WORKERS = 3
RETRIES = 3
# TickFlow 分钟数据最早可取日期 (滚动保留窗口, 2026-12-20 实测)
EARLIEST = date(2025, 10, 13)

_SYNC_LOCK = threading.Lock()


def minute_dir(data_dir: Path, period: str) -> Path:
    return Path(data_dir) / f"kline_minute_{period}"


@dataclass
class SyncResult:
    period: str
    start: date
    end: date
    requests: int = 0
    rows_written: int = 0
    failed_symbols: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0

    def summary(self) -> str:
        return (
            f"{self.period} [{self.start} ~ {self.end}]: {self.requests} 次请求, "
            f"写入 {self.rows_written} 行, 失败 {len(self.failed_symbols)} 只, {self.elapsed_s:.0f}s"
        )


class _RateLimiter:
    """线程安全的最小间隔限速 (每分钟不超过 rpm 次)。"""

    def __init__(self, rpm: int) -> None:
        self._interval = 60.0 / max(1, rpm)
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self._interval
        if slot > now:
            time.sleep(slot - now)


def _segments(start: date, end: date, days: int) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    cur = start
    while cur <= end:
        seg_end = min(end, cur + timedelta(days=days - 1))
        out.append((cur, seg_end))
        cur = seg_end + timedelta(days=1)
    return out


def _ms(d: date, end_of_day: bool = False) -> int:
    t = datetime.combine(d, datetime.max.time() if end_of_day else datetime.min.time())
    return int(t.timestamp() * 1000)


def _fetch_chunk(tf, symbols: list[str], period: str, seg: tuple[date, date],
                 limiter: _RateLimiter) -> pl.DataFrame:
    """拉一批标的一个时间段; 失败重试 RETRIES 次, 仍失败抛出最后的异常。"""
    from app.services.kline_sync import _compact_klines_to_df, _normalize_minute

    last: Exception | None = None
    for attempt in range(RETRIES + 1):
        limiter.wait()
        try:
            raw = tf.klines.batch(
                symbols, period=period, adjust="none",
                start_time=_ms(seg[0]), end_time=_ms(seg[1], end_of_day=True),
                count=10000, as_dataframe=False, show_progress=False,
            )
            df = _normalize_minute(_compact_klines_to_df(raw))
            if df.is_empty():
                return df
            cols = ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
            return df.select([c for c in cols if c in df.columns])
        except Exception as exc:  # 网络 / 超时 / 限流: 退避后重试
            last = exc
            if attempt < RETRIES:
                time.sleep(3 * (attempt + 1))
    assert last is not None
    raise last


def sync_period(
    data_dir: Path,
    symbols: list[str],
    period: str,
    start: date,
    end: date,
    *,
    rpm: int = 30,
    client=None,
    on_progress: Callable[[str], None] | None = None,
) -> SyncResult:
    """把 [start, end] 的 ``period`` 分钟 K 拉下来并落盘 (按段写入, 可重复执行)。"""
    from app.services.kline_sync import _write_minute_partition

    if period not in BARS_PER_DAY:
        raise ValueError(f"不支持的周期: {period}")
    start = max(start, EARLIEST)
    result = SyncResult(period=period, start=start, end=end)
    if start > end or not symbols:
        return result
    if client is None:
        from app.tickflow.client import get_client

        client = get_client()
    t0 = time.time()
    limiter = _RateLimiter(max(1, rpm - 2))
    out_dir = minute_dir(data_dir, period)
    chunks = [symbols[i:i + SYMBOLS_PER_REQUEST] for i in range(0, len(symbols), SYMBOLS_PER_REQUEST)]
    segs = _segments(start, end, SEGMENT_DAYS[period])
    for si, seg in enumerate(segs, start=1):
        frames: list[pl.DataFrame] = []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {pool.submit(_fetch_chunk, client, c, period, seg, limiter): c for c in chunks}
            for fut in as_completed(futs):
                result.requests += 1
                try:
                    df = fut.result()
                    if not df.is_empty():
                        frames.append(df)
                except Exception as exc:
                    result.failed_symbols.extend(futs[fut])
                    logger.warning("分钟K %s %s~%s 批次失败 (%d 只): %s",
                                   period, seg[0], seg[1], len(futs[fut]), exc)
        if frames:
            result.rows_written += _write_minute_partition(
                pl.concat(frames, how="diagonal_relaxed"), out_dir
            )
        msg = f"分钟K {period} 段 {si}/{len(segs)} [{seg[0]} ~ {seg[1]}] 完成, 累计写入 {result.rows_written} 行"
        logger.info(msg)
        if on_progress:
            on_progress(msg)
    result.elapsed_s = time.time() - t0
    logger.info("分钟K 同步: %s", result.summary())
    return result


def latest_stored_date(data_dir: Path, period: str) -> date | None:
    base = minute_dir(data_dir, period)
    if not base.is_dir():
        return None
    days = sorted(
        p.name.split("=", 1)[1] for p in base.iterdir()
        if p.name.startswith("date=") and (p / "part.parquet").exists()
    )
    return date.fromisoformat(days[-1]) if days else None


def incremental_start(data_dir: Path, period: str, today: date) -> date:
    """增量起点: 已存最新日期 (重拉这一天, 防止上次只拉到半天); 没有数据时从最早可取日期开始。"""
    last = latest_stored_date(data_dir, period)
    if last is None:
        return EARLIEST
    return min(last, today)


def _universe(data_dir: Path) -> list[str]:
    """标的池 = 最近一个交易日的日 K 里出现的股票 (与日 K 同一口径)。"""
    base = Path(data_dir) / "kline_daily"
    days = sorted(p for p in base.iterdir() if p.name.startswith("date=")) if base.is_dir() else []
    for p in reversed(days):
        part = p / "part.parquet"
        if part.exists():
            return sorted(pl.read_parquet(part, columns=["symbol"])["symbol"].unique().to_list())
    return []


def run_incremental(data_dir: Path, *, today: date | None = None, rpm: int | None = None) -> list[SyncResult]:
    """每个交易日收盘后的增量同步: 各周期从已存最新日期拉到今天。同一时间只允许一个在跑。"""
    from app.market_time import cn_today

    if not _SYNC_LOCK.acquire(blocking=False):
        logger.info("分钟K 增量同步跳过: 上一次仍在运行")
        return []
    try:
        today = today or cn_today()
        symbols = _universe(data_dir)
        if rpm is None:
            rpm = _minute_rpm()
        results = []
        for period in PERIODS:
            start = incremental_start(data_dir, period, today)
            results.append(sync_period(data_dir, symbols, period, start, today, rpm=rpm))
        return results
    finally:
        _SYNC_LOCK.release()


def _minute_rpm() -> int:
    """读能力探测里 kline.minute.batch 的 rpm; 读不到按 30。"""
    try:
        import json

        from app.config import settings

        caps = json.loads((Path(settings.data_dir) / "capabilities.json").read_text(encoding="utf-8"))
        return int(caps["capabilities"]["kline.minute.batch"]["rpm"]) or 30
    except Exception:
        return 30


def has_minute_capability() -> bool:
    try:
        import json

        from app.config import settings

        caps = json.loads((Path(settings.data_dir) / "capabilities.json").read_text(encoding="utf-8"))
        return "kline.minute.batch" in (caps.get("capabilities") or {})
    except Exception:
        return False


__all__ = [
    "EARLIEST",
    "PERIODS",
    "SyncResult",
    "has_minute_capability",
    "incremental_start",
    "latest_stored_date",
    "minute_dir",
    "run_incremental",
    "sync_period",
]
