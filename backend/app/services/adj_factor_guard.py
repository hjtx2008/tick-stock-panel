"""复权因子写入前的涨跌停自检 (2026-12-07)。

背景: 2026-09 复权因子数据源为 stock-sdk 时, 它的因子算法是「后复权收盘 ÷ 原始收盘」
(累积比值), 被当作单次事件因子写进 adj_factor 表 (如 600410 在 2026-09-11 写入 9.097,
实际当天并无除权事件), 导致前复权序列出现巨大假跳空。扶摇 provider 内部已有同样的自检,
这里把它提到所有数据源共用的写入口, 不管哪个数据源都受保护。

检验公式 (与扶摇 provider 自检相同): 设除权日 D 的单次事件因子为 f, 前一交易日原始收盘
为 P, D 日原始收盘为 C, 则复权后 D 日涨跌幅 = C / (P / f) - 1。错误因子会让它超出
涨跌停 (加 2% 容差); 超出就拒绝写入这一行。

无法检验的行 (本地没有除权日或前一交易日的原始日 K, 比如未来已公告事件、新股) 放行,
并在日志里计数 —— 拒绝它们会丢掉合法因子, 而错误因子的典型特征 (偏离几倍) 在有日 K
的场景下都能抓到。
"""
from __future__ import annotations

import logging
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

# 涨跌停之外的容差: 价格最小单位取整、除权参考价四舍五入带来的误差
_TOLERANCE = 0.02


def price_limit_expr(asset_type: str) -> pl.Expr:
    """按代码给涨跌停幅度: 创业板 / 科创板 20%, 北交所 30%, 其它 (主板、ETF) 10%。"""
    if asset_type == "etf":
        return pl.lit(0.10)
    code = pl.col("symbol").str.split(".").list.first()
    return (
        pl.when(code.str.starts_with("30") | code.str.starts_with("688") | code.str.starts_with("689"))
        .then(0.20)
        .when(code.str.starts_with("8") | code.str.starts_with("4") | code.str.starts_with("92"))
        .then(0.30)
        .otherwise(0.10)
    )


def _daily_closes(data_dir: Path, asset_type: str, symbols: list[str]) -> pl.DataFrame:
    """读这些标的的原始收盘 (symbol, date, close); 读不到返回空表。"""
    table = "kline_etf_daily" if asset_type == "etf" else "kline_daily"
    base = Path(data_dir) / table
    if not base.exists() or not any(base.rglob("*.parquet")):
        return pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date, "close": pl.Float64})
    from app.parquet import scan_daily_parquet

    return (
        scan_daily_parquet(str(base / "**" / "*.parquet"))
        .select("symbol", "date", "close")
        .filter(pl.col("symbol").is_in(symbols))
        .collect()
    )


def validate_new_factors(
    new_data: pl.DataFrame,
    data_dir: Path,
    asset_type: str = "stock",
    *,
    closes: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """返回通过自检的因子行; 不通过的行记 WARNING 并丢弃。

    ``closes`` 供测试注入 (symbol, date, close); 缺省从本地日 K 读取。
    """
    if new_data.is_empty():
        return new_data
    data = new_data.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
    symbols = data["symbol"].unique().to_list()
    if closes is None:
        try:
            closes = _daily_closes(data_dir, asset_type, symbols)
        except Exception as exc:  # 日 K 读不出来时不能因此丢掉所有因子
            logger.warning("复权因子自检: 读取原始日K失败, 本次不做自检: %s", exc)
            return new_data
    closes = closes.with_columns(pl.col("date").cast(pl.Date)).sort(["symbol", "date"])
    pairs = closes.with_columns(pl.col("close").shift(1).over("symbol").alias("prev_close"))

    checked = data.join(
        pairs.select("symbol", pl.col("date").alias("trade_date"), "close", "prev_close"),
        on=["symbol", "trade_date"],
        how="left",
    ).with_columns(
        (pl.col("close") / (pl.col("prev_close") / pl.col("ex_factor")) - 1).alias("_adj_ret"),
        price_limit_expr(asset_type).alias("_limit"),
    )
    testable = checked["_adj_ret"].is_not_null() & checked["_adj_ret"].is_finite()
    bad_mask = testable & (checked["_adj_ret"].abs() > checked["_limit"] + _TOLERANCE)
    bad = checked.filter(bad_mask)
    untestable = int((~testable).sum())

    if bad.height:
        sample = [
            f"{r['symbol']} {r['trade_date']} 因子 {r['ex_factor']:.4f} → 复权后涨跌 {r['_adj_ret'] * 100:+.1f}%"
            for r in bad.head(10).iter_rows(named=True)
        ]
        logger.warning(
            "复权因子自检: 拒绝写入 %d/%d 行 (复权后除权日涨跌幅超出涨跌停), 样例: %s",
            bad.height, data.height, "; ".join(sample),
        )
    if untestable:
        logger.info("复权因子自检: %d/%d 行本地无日K可检验, 放行", untestable, data.height)
    return new_data.filter(~bad_mask)


__all__ = ["price_limit_expr", "validate_new_factors"]
