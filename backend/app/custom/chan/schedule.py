"""缠论定时选股: 多套命名方案, 每天定时按条件扫描全市场, 命中结果推送飞书。

使用者确认的口径 (2026-12-01):
- 多套方案, 每套有自己的名字、条件与启用开关; 每套推送一张飞书卡片;
- **每天都跑** (含周末、节假日; 非交易日结果与前一交易日相同);
- 命中 0 只**不推送** (每套方案可开 ``notify_empty``, 改为推送一条「今日无命中」提示, 2026-12-06);
- 卡片最多列 **前 10 只** (排序同选股页), 注明总命中数。

调度: 缠论扩展自带一个 ``BackgroundScheduler`` (线程版, daemon), 不改核心盘后管道。
所有启用的方案共用一个运行时间 (默认 18:00), 到点依次执行。
飞书 Webhook 地址 / 签名密钥复用「设置 → 监控」里的全局配置。

方案存放在 ``data/user_data/chan_screen_plans.json`` (data/ 不入库)。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from app.custom.chan.screener import ChanScreenConditions, ChanScreenQuery, scan_market

logger = logging.getLogger(__name__)

PUSH_TOP_N = 10
DEFAULT_HOUR, DEFAULT_MINUTE = 18, 0
_JOB_ID = "chan_screen_daily"

SIGNAL_LABEL = {
    "b1": "一买", "b2": "二买", "b3": "三买",
    "s1": "一卖", "s2": "二卖", "s3": "三卖",
    "b1s": "结构一买", "s1s": "结构一卖",
}
TREND_LABEL = {"up": "上涨", "down": "下跌", "oscillation": "盘整"}
SCOPE_LABEL = {"trend": "趋势背驰", "consolidation": "盘整背驰"}


# ================================================================
# 方案存储
# ================================================================


@dataclass
class ScreenPlan:
    """一套定时选股方案 (条件字段与 /api/chan/screen 请求体一致)。"""

    id: str
    name: str
    enabled: bool = True
    days: int = 250
    signal_kinds: list[str] = field(default_factory=list)
    trend: list[str] = field(default_factory=list)
    divergence_scope: list[str] = field(default_factory=list)
    require_divergence: bool = False
    require_segment_divergence: bool = False
    require_segment_pivot: bool = False
    max_signal_age: int = 0
    symbols: list[str] = field(default_factory=list)
    # 命中 0 只时也推送一条「今日无命中」提示 (默认关, 即命中 0 只不推送)
    notify_empty: bool = False
    # 运行记录 (每次执行后更新)
    last_run_at: str | None = None
    last_status: str | None = None     # pushed / notified (无命中已提示) / no_match / skipped / failed
    last_matched: int | None = None
    last_message: str | None = None

    def conditions(self) -> ChanScreenConditions:
        return ChanScreenConditions(
            signal_kinds=tuple(self.signal_kinds),
            trend=tuple(self.trend),
            divergence_scope=tuple(self.divergence_scope),
            require_divergence=self.require_divergence,
            require_segment_divergence=self.require_segment_divergence,
            require_segment_pivot=self.require_segment_pivot,
            max_signal_age=self.max_signal_age,
        )

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("方案名称不能为空")
        if len(self.name) > 40:
            raise ValueError("方案名称最多 40 个字")
        if not 30 <= self.days <= 750:
            raise ValueError("days 须在 30 ~ 750 之间")
        self.conditions().validate()


_LOCK = threading.Lock()


def _store_path(data_dir: Path) -> Path:
    return Path(data_dir) / "user_data" / "chan_screen_plans.json"


def load_store(data_dir: Path) -> dict:
    """``{"schedule": {"hour", "minute"}, "plans": [...]}``; 文件不存在返回默认值。"""
    path = _store_path(data_dir)
    if not path.exists():
        return {"schedule": {"hour": DEFAULT_HOUR, "minute": DEFAULT_MINUTE}, "plans": []}
    raw = json.loads(path.read_text(encoding="utf-8"))
    sched = raw.get("schedule") or {}
    return {
        "schedule": {
            "hour": int(sched.get("hour", DEFAULT_HOUR)),
            "minute": int(sched.get("minute", DEFAULT_MINUTE)),
        },
        "plans": [p for p in raw.get("plans", []) if isinstance(p, dict)],
    }


def _save_store(data_dir: Path, store: dict) -> None:
    path = _store_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)  # 原子替换, 写一半断电不会留下坏文件


_PLAN_FIELDS = set(ScreenPlan.__dataclass_fields__)


def _to_plan(d: dict) -> ScreenPlan:
    return ScreenPlan(**{k: v for k, v in d.items() if k in _PLAN_FIELDS})


def list_plans(data_dir: Path) -> list[ScreenPlan]:
    return [_to_plan(p) for p in load_store(data_dir)["plans"]]


def upsert_plan(data_dir: Path, payload: dict, plan_id: str | None = None) -> ScreenPlan:
    """新建 (plan_id=None) 或更新方案; 运行记录字段不可由调用方写入。"""
    run_fields = {"last_run_at", "last_status", "last_matched", "last_message"}
    body = {k: v for k, v in payload.items() if k in _PLAN_FIELDS - run_fields - {"id"}}
    with _LOCK:
        store = load_store(data_dir)
        plans = store["plans"]
        if plan_id is None:
            plan = _to_plan({"id": uuid.uuid4().hex[:12], **body})
            plan.validate()
            plans.append(asdict(plan))
        else:
            idx = next((i for i, p in enumerate(plans) if p.get("id") == plan_id), None)
            if idx is None:
                raise KeyError(plan_id)
            plan = _to_plan({**plans[idx], **body})
            plan.validate()
            plans[idx] = asdict(plan)
        _save_store(data_dir, store)
    return plan


def delete_plan(data_dir: Path, plan_id: str) -> None:
    with _LOCK:
        store = load_store(data_dir)
        before = len(store["plans"])
        store["plans"] = [p for p in store["plans"] if p.get("id") != plan_id]
        if len(store["plans"]) == before:
            raise KeyError(plan_id)
        _save_store(data_dir, store)


def set_schedule_time(data_dir: Path, hour: int, minute: int) -> dict:
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("时间不合法")
    with _LOCK:
        store = load_store(data_dir)
        store["schedule"] = {"hour": hour, "minute": minute}
        _save_store(data_dir, store)
    return store["schedule"]


def _record_run(data_dir: Path, plan_id: str, status: str, matched: int | None, message: str) -> None:
    with _LOCK:
        store = load_store(data_dir)
        for p in store["plans"]:
            if p.get("id") == plan_id:
                p.update(
                    last_run_at=datetime.now().isoformat(timespec="seconds"),
                    last_status=status,
                    last_matched=matched,
                    last_message=message,
                )
        _save_store(data_dir, store)


# ================================================================
# 卡片内容
# ================================================================


def describe_conditions(plan: ScreenPlan) -> str:
    """一行条件摘要: 「250 日 · 一买/二买 · 下跌 · 趋势背驰 · 5 根内」。"""
    from app.custom.chan.api import ANALYSIS_DAYS

    parts = [f"{ANALYSIS_DAYS} 日结构"]
    if plan.signal_kinds:
        parts.append("/".join(SIGNAL_LABEL.get(k, k) for k in plan.signal_kinds))
    if plan.trend:
        parts.append("/".join(TREND_LABEL.get(t, t) for t in plan.trend))
    if plan.divergence_scope:
        parts.append("/".join(SCOPE_LABEL.get(s, s) for s in plan.divergence_scope))
    if plan.require_divergence:
        parts.append("有笔背驰")
    if plan.require_segment_divergence:
        parts.append("有段背驰")
    if plan.require_segment_pivot:
        parts.append("有段中枢")
    if plan.max_signal_age > 0:
        parts.append(f"信号 {plan.max_signal_age} 根内")
    parts.append(f"股票池 {len(plan.symbols)} 只" if plan.symbols else "全市场")
    return " · ".join(parts)


def build_card_markdown(plan: ScreenPlan, result: dict, names: dict[str, str]) -> str:
    """飞书卡片正文 (lark_md): 条件摘要 + 前 N 只 + 总数。"""
    matches = result["matches"]
    total = result["total_matched"]
    lines = [f"条件: {describe_conditions(plan)}", ""]
    for i, m in enumerate(matches[:PUSH_TOP_N], start=1):
        sym = m["symbol"]
        name = names.get(sym) or sym
        trend = TREND_LABEL.get(m["trend"], m["trend"])
        # 只列被条件命中的那类买卖点的最近一个; 未限定买卖点时列最近一个
        wanted = [s for s in m["signals"] if not plan.signal_kinds or s["kind"] in plan.signal_kinds]
        sig = wanted[-1] if wanted else None
        sig_text = (
            f"{SIGNAL_LABEL.get(sig['kind'], sig['kind'])} {sig['date'][5:]} @{sig['price']:.2f}"
            if sig else "—"
        )
        lines.append(f"{i}. **{name}** {sym}  现价 {m['last_close']:.2f} · {trend} · {sig_text}")
    if total > PUSH_TOP_N:
        lines.append("")
        lines.append(f"…共命中 {total} 只, 以上为前 {PUSH_TOP_N} 只 (最近买卖点优先), 完整列表见缠论选股页。")
    return "\n".join(lines)


def build_empty_card_markdown(plan: ScreenPlan) -> str:
    """命中 0 只时的提示卡片正文 (开启 notify_empty 时推送)。"""
    return (
        f"条件: {describe_conditions(plan)}\n\n"
        "今日没有符合条件的标的。定时任务已正常运行。"
    )


# ================================================================
# 执行
# ================================================================


# 定时任务推送失败后的补发间隔 (秒)。飞书在整点 / 半点限流 (code 11232, 2026-12-02
# 18:00 实测), 项目公共推送层对业务错误不重试 —— 只在定时选股这里补发, 不影响其它推送。
SCHEDULED_PUSH_RETRY_DELAYS: tuple[float, ...] = (60, 180)


def run_plan(
    repo,
    data_dir: Path,
    plan: ScreenPlan,
    *,
    push: bool = True,
    retry_delays: tuple[float, ...] = (),
) -> dict:
    """执行一套方案: 扫描 → (命中 > 0 时) 推送飞书 → 记录运行结果。

    返回 ``{"status", "matched", "message", "as_of"}``。``push=False`` 只扫描不推送
    (页面「试运行」用)。异常不外抛, 记为 failed (定时任务不因单个方案失败中断)。
    ``retry_delays``: 推送失败后依次等待这些秒数再补发 (定时任务用; 页面「立即推送」
    不补发, 避免请求等几分钟)。
    """
    from app.services import preferences

    status, matched, message, as_of = "failed", None, "", None
    try:
        from app.custom.chan.api import ANALYSIS_DAYS

        query = ChanScreenQuery(
            days=ANALYSIS_DAYS,  # 与结构页 / 选股页同一计算样本; plan.days 不再决定样本
            symbols=tuple(plan.symbols) if plan.symbols else None,
            conditions=plan.conditions(),
            limit=200,
        )
        result = scan_market(repo, query)
        matched, as_of = result["total_matched"], result.get("as_of")
        empty = matched == 0
        if empty and not plan.notify_empty:
            status, message = "no_match", f"数据截至 {as_of}, 无命中, 未推送"
        elif not push:
            status, message = "dry_run", (
                f"数据截至 {as_of}, 无命中 (试运行, 未推送提示)" if empty
                else f"数据截至 {as_of}, 命中 {matched} 只 (试运行, 未推送)"
            )
        else:
            url = preferences.get_feishu_webhook_url()
            what = "无命中" if empty else f"命中 {matched} 只"
            if not url:
                status, message = "skipped", f"{what}, 但未配置飞书 Webhook (设置 → 监控)"
            else:
                if empty:
                    subtitle = f"{as_of} · 今日无命中"
                    body = build_empty_card_markdown(plan)
                else:
                    subtitle = f"{as_of} · 命中 {matched} 只"
                    names = repo.get_name_map([m["symbol"] for m in result["matches"][:PUSH_TOP_N]])
                    body = build_card_markdown(plan, result, names)
                ok, attempts = _send_with_retry(
                    plan, url, preferences.get_feishu_webhook_secret(), subtitle, body, retry_delays,
                )
                tries = f" (第 {attempts} 次发送)" if attempts > 1 else ""
                if ok:
                    status = "notified" if empty else "pushed"
                    message = f"{what}, 飞书{'已推送提示' if empty else '推送成功'}{tries}"
                else:
                    status = "failed"
                    message = f"{what}, 飞书推送失败, 已发送 {attempts} 次 (见后端日志)"
    except Exception as exc:  # 定时任务不能因单个方案崩溃
        logger.exception("chan screen plan %s failed", plan.id)
        status, message = "failed", f"执行出错: {exc}"
    logger.info("chan screen plan %s (%s): %s — %s", plan.id, plan.name, status, message)
    if push:  # 试运行不覆盖定时运行记录
        _record_run(data_dir, plan.id, status, matched, message)
    return {"status": status, "matched": matched, "message": message, "as_of": as_of}


def _send_with_retry(
    plan: ScreenPlan,
    url: str,
    secret: str,
    subtitle: str,
    body: str,
    retry_delays: tuple[float, ...],
) -> tuple[bool, int]:
    """发送一张卡片; 失败后按 ``retry_delays`` 依次等待再补发。返回 (是否成功, 发送次数)。"""
    from app.services import webhook_adapter

    attempts = 0
    for delay in (0.0, *retry_delays):
        if delay:
            logger.info("chan screen plan %s: 推送失败, %.0f 秒后补发", plan.id, delay)
            time.sleep(delay)
        attempts += 1
        if webhook_adapter.send_feishu_card(url, f"缠论选股 · {plan.name}", subtitle, body, secret):
            return True, attempts
    return False, attempts


def run_all_enabled(repo, data_dir: Path) -> None:
    plans = [p for p in list_plans(data_dir) if p.enabled]
    logger.info("chan screen daily: %d enabled plans", len(plans))
    for plan in plans:
        run_plan(repo, data_dir, plan, retry_delays=SCHEDULED_PUSH_RETRY_DELAYS)


# ================================================================
# 调度
# ================================================================


class ChanScreenScheduler:
    """每天固定时刻执行所有启用方案 (含周末、节假日)。"""

    def __init__(self) -> None:
        self._scheduler: Any = None
        self._repo = None
        self._data_dir: Path | None = None
        self._run_lock = threading.Lock()

    def start(self, repo, data_dir: Path) -> None:
        from apscheduler.schedulers.background import BackgroundScheduler

        self._repo, self._data_dir = repo, Path(data_dir)
        if self._scheduler is None:
            self._scheduler = BackgroundScheduler(timezone="Asia/Shanghai", daemon=True)
            self._scheduler.start()
        self.reschedule()

    def reschedule(self) -> dict:
        from apscheduler.triggers.cron import CronTrigger

        if self._scheduler is None or self._data_dir is None:
            return {}
        sched = load_store(self._data_dir)["schedule"]
        self._scheduler.add_job(
            self._run,
            trigger=CronTrigger(hour=sched["hour"], minute=sched["minute"], timezone="Asia/Shanghai"),
            id=_JOB_ID,
            replace_existing=True,
            misfire_grace_time=3600,  # 到点时进程恰好在重启, 1 小时内起来仍补跑
            coalesce=True,
            max_instances=1,
        )
        logger.info("chan screen daily scheduled @%02d:%02d (every day)", sched["hour"], sched["minute"])
        return sched

    def next_run_time(self) -> str | None:
        job = self._scheduler.get_job(_JOB_ID) if self._scheduler else None
        return job.next_run_time.isoformat(timespec="minutes") if job and job.next_run_time else None

    def _run(self) -> None:
        if not self._run_lock.acquire(blocking=False):
            logger.info("chan screen daily skipped: previous run still in progress")
            return
        try:
            run_all_enabled(self._repo, self._data_dir)  # type: ignore[arg-type]
        finally:
            self._run_lock.release()


scheduler = ChanScreenScheduler()


__all__ = [
    "PUSH_TOP_N",
    "ScreenPlan",
    "build_card_markdown",
    "delete_plan",
    "describe_conditions",
    "list_plans",
    "load_store",
    "run_plan",
    "scheduler",
    "set_schedule_time",
    "upsert_plan",
]
