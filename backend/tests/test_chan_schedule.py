"""缠论定时选股: 方案存储、卡片内容、执行与推送口径 (构造数据, 不发真实网络请求)。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.custom.chan import schedule as sm


def _match(sym: str, signals: list[tuple[str, str, float]], trend: str = "down") -> dict:
    return {
        "symbol": sym,
        "trend": trend,
        "last_close": 10.0,
        "signals": [{"kind": k, "date": d, "price": p, "bar_index": 0} for k, d, p in signals],
    }


class _Repo:
    def get_name_map(self, symbols):
        return {s: f"名{s[:3]}" for s in symbols}


def test_plan_crud_roundtrip_and_validation(tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "近期一买", "signal_kinds": ["b1"], "max_signal_age": 5})
    assert [p.name for p in sm.list_plans(tmp_path)] == ["近期一买"]
    # 运行记录字段不能由调用方写入
    sm.upsert_plan(tmp_path, {"name": "近期一买2", "last_status": "pushed"}, plan_id=plan.id)
    [p] = sm.list_plans(tmp_path)
    assert p.name == "近期一买2" and p.last_status is None and p.signal_kinds == ["b1"]
    with pytest.raises(ValueError):
        sm.upsert_plan(tmp_path, {"name": "坏", "signal_kinds": ["b9"]})
    with pytest.raises(ValueError):
        sm.upsert_plan(tmp_path, {"name": "  "})
    with pytest.raises(KeyError):
        sm.upsert_plan(tmp_path, {"name": "x"}, plan_id="nope")
    sm.delete_plan(tmp_path, plan.id)
    assert sm.list_plans(tmp_path) == []
    assert sm.load_store(tmp_path)["schedule"] == {"hour": 18, "minute": 0}
    sm.set_schedule_time(tmp_path, 17, 30)
    assert sm.load_store(tmp_path)["schedule"] == {"hour": 17, "minute": 30}


def test_card_lists_top10_and_wanted_signal_only() -> None:
    plan = sm.ScreenPlan(id="x", name="一买", signal_kinds=["b1"], max_signal_age=5)
    matches = [
        _match(f"{600000 + i}.SH", [("b1", "2026-11-20", 9.5), ("s3", "2026-11-28", 10.2)])
        for i in range(12)
    ]
    body = sm.build_card_markdown(plan, {"matches": matches, "total_matched": 12}, {})
    lines = [ln for ln in body.splitlines() if ln[:1].isdigit()]
    assert len(lines) == sm.PUSH_TOP_N == 10
    assert "一买 11-20 @9.50" in lines[0] and "三卖" not in lines[0]  # 只列命中的那类信号
    assert "共命中 12 只" in body
    assert "一买 · 信号 5 根内 · 全市场" in body


def _patch_scan(monkeypatch, total: int):
    matches = [_match("600519.SH", [("b1", "2026-11-20", 1500.0)])] * total
    monkeypatch.setattr(
        sm, "scan_market",
        lambda repo, q: {"matches": matches, "total_matched": total, "as_of": "2026-12-01"},
    )


def _patch_push(monkeypatch, url: str = "https://open.feishu.cn/open-apis/bot/v2/hook/x"):
    from app.services import preferences, webhook_adapter

    sent: list[tuple] = []
    monkeypatch.setattr(preferences, "get_feishu_webhook_url", lambda: url)
    monkeypatch.setattr(preferences, "get_feishu_webhook_secret", lambda: "")
    monkeypatch.setattr(
        webhook_adapter, "send_feishu_card",
        lambda u, t, st, body, sec: sent.append((t, st, body)) or True,
    )
    return sent


def test_run_plan_pushes_when_matched_and_records(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买", "signal_kinds": ["b1"]})
    _patch_scan(monkeypatch, 3)
    sent = _patch_push(monkeypatch)
    out = sm.run_plan(_Repo(), tmp_path, plan)
    assert out["status"] == "pushed" and out["matched"] == 3
    assert sent and sent[0][0] == "缠论选股 · 一买" and "命中 3 只" in sent[0][1]
    [p] = sm.list_plans(tmp_path)
    assert (p.last_status, p.last_matched) == ("pushed", 3)


def test_run_plan_no_match_does_not_push(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买"})
    _patch_scan(monkeypatch, 0)
    sent = _patch_push(monkeypatch)
    assert sm.run_plan(_Repo(), tmp_path, plan)["status"] == "no_match"
    assert sent == []


def test_run_plan_without_webhook_is_skipped(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买"})
    _patch_scan(monkeypatch, 2)
    sent = _patch_push(monkeypatch, url="")
    out = sm.run_plan(_Repo(), tmp_path, plan)
    assert out["status"] == "skipped" and "未配置飞书" in out["message"] and sent == []


def test_dry_run_neither_pushes_nor_records(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买"})
    _patch_scan(monkeypatch, 2)
    sent = _patch_push(monkeypatch)
    assert sm.run_plan(_Repo(), tmp_path, plan, push=False)["status"] == "dry_run"
    assert sent == [] and sm.list_plans(tmp_path)[0].last_status is None


def test_scan_error_is_recorded_as_failed(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买"})

    def boom(repo, q):
        raise ValueError("日线数据为空")

    monkeypatch.setattr(sm, "scan_market", boom)
    out = sm.run_plan(_Repo(), tmp_path, plan)
    assert out["status"] == "failed" and "日线数据为空" in out["message"]


def test_run_all_enabled_skips_disabled(monkeypatch, tmp_path: Path) -> None:
    sm.upsert_plan(tmp_path, {"name": "开", "enabled": True})
    sm.upsert_plan(tmp_path, {"name": "关", "enabled": False})
    ran: list[str] = []
    monkeypatch.setattr(
        sm, "run_plan",
        lambda repo, d, plan, push=True, retry_delays=(): ran.append((plan.name, retry_delays)),
    )
    sm.run_all_enabled(_Repo(), tmp_path)
    # 定时任务带补发间隔
    assert ran == [("开", sm.SCHEDULED_PUSH_RETRY_DELAYS)]


def test_scheduled_push_retries_after_failure(monkeypatch, tmp_path: Path) -> None:
    """飞书整点限流 (code 11232) 时补发: 第 1 次失败, 第 2 次成功。"""
    from app.services import preferences, webhook_adapter

    plan = sm.upsert_plan(tmp_path, {"name": "一买"})
    _patch_scan(monkeypatch, 2)
    monkeypatch.setattr(preferences, "get_feishu_webhook_url", lambda: "https://open.feishu.cn/open-apis/bot/v2/hook/x")
    monkeypatch.setattr(preferences, "get_feishu_webhook_secret", lambda: "")
    results = iter([False, True])
    calls: list[int] = []
    monkeypatch.setattr(
        webhook_adapter, "send_feishu_card",
        lambda *a: calls.append(1) or next(results),
    )
    slept: list[float] = []
    monkeypatch.setattr(sm.time, "sleep", slept.append)
    out = sm.run_plan(_Repo(), tmp_path, plan, retry_delays=(60, 180))
    assert out["status"] == "pushed" and "第 2 次发送" in out["message"]
    assert len(calls) == 2 and slept == [60]


def test_manual_push_does_not_retry(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买"})
    _patch_scan(monkeypatch, 2)
    sent = _patch_push(monkeypatch)
    from app.services import webhook_adapter

    monkeypatch.setattr(webhook_adapter, "send_feishu_card", lambda *a: sent.append(a) and False)
    out = sm.run_plan(_Repo(), tmp_path, plan)
    assert out["status"] == "failed" and len(sent) == 1 and "已发送 1 次" in out["message"]


def test_notify_empty_off_by_default_keeps_silent(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买"})
    assert plan.notify_empty is False
    _patch_scan(monkeypatch, 0)
    sent = _patch_push(monkeypatch)
    assert sm.run_plan(_Repo(), tmp_path, plan)["status"] == "no_match" and sent == []


def test_notify_empty_pushes_hint_card(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买", "signal_kinds": ["b1"], "notify_empty": True})
    _patch_scan(monkeypatch, 0)
    sent = _patch_push(monkeypatch)
    out = sm.run_plan(_Repo(), tmp_path, plan)
    assert out["status"] == "notified" and "已推送提示" in out["message"]
    [(title, subtitle, body)] = sent
    assert title == "缠论选股 · 一买"
    assert subtitle == "2026-12-01 · 今日无命中"
    assert "条件: 750 日结构 · 一买" in body and "没有符合条件的标的" in body
    [p] = sm.list_plans(tmp_path)
    assert (p.last_status, p.last_matched) == ("notified", 0)


def test_notify_empty_dry_run_does_not_push(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买", "notify_empty": True})
    _patch_scan(monkeypatch, 0)
    sent = _patch_push(monkeypatch)
    out = sm.run_plan(_Repo(), tmp_path, plan, push=False)
    assert out["status"] == "dry_run" and "无命中" in out["message"] and sent == []


def test_notify_empty_without_webhook_is_skipped(monkeypatch, tmp_path: Path) -> None:
    plan = sm.upsert_plan(tmp_path, {"name": "一买", "notify_empty": True})
    _patch_scan(monkeypatch, 0)
    sent = _patch_push(monkeypatch, url="")
    out = sm.run_plan(_Repo(), tmp_path, plan)
    assert out["status"] == "skipped" and out["message"].startswith("无命中") and sent == []


def test_old_plan_file_without_notify_empty_loads_as_off(tmp_path: Path) -> None:
    """12-06 之前保存的方案没有 notify_empty 字段, 读出来按关闭处理。"""
    import json

    path = tmp_path / "user_data" / "chan_screen_plans.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schedule": {"hour": 18, "minute": 0},
                                "plans": [{"id": "a", "name": "旧方案"}]}), encoding="utf-8")
    [p] = sm.list_plans(tmp_path)
    assert p.notify_empty is False
