from __future__ import annotations

from datetime import timedelta

import pytest
from helpers import activity_dict, group_event
from nonebot.message import handle_event

from nonebot_plugin_hoyo_events import jobs
from nonebot_plugin_hoyo_events.models import now
from nonebot_plugin_hoyo_events.runtime import service, store
from nonebot_plugin_hoyo_events.store import DataStore

ALL_DONE = ["ys.a#1", "ys.b#1", "sr.a#1"]


def _at_ids(message) -> list:
    return [int(seg.data["qq"]) for seg in message if seg.type == "at"]


def _enable(bot, monkeypatch, *uids, push_time="10:00"):
    monkeypatch.setattr(jobs, "_bots", lambda: [bot])
    store.update_group(888, push_enabled=True, push_time=push_time)
    for uid in uids:
        store.touch_player("g888", uid, f"群友{uid}")
    hour, minute = map(int, push_time.split(":"))
    return now().replace(hour=hour, minute=minute, second=0, microsecond=0)


@pytest.mark.asyncio
async def test_collective_push_ats_everyone_once_at_push_time(bot, offline, monkeypatch):
    start = _enable(bot, monkeypatch, 100, 200, 300)
    assert await jobs.push_due_groups(start - timedelta(minutes=1)) == []

    assert await jobs.push_due_groups(start) == [888]
    message = bot.messages[-1]
    assert _at_ids(message) == [100, 200, 300]
    assert "今天还没完成的群友" in message.extract_plain_text()
    assert "还差 3 个" in message.extract_plain_text()

    # 同一天不会重复，第二天再发一次。
    assert await jobs.push_due_groups(start + timedelta(minutes=10)) == []
    assert await jobs.push_due_groups(start + timedelta(days=1)) == [888]
    assert _at_ids(bot.messages[-1]) == [100, 200, 300]
    assert len(bot.messages) == 2


@pytest.mark.asyncio
async def test_collective_push_skips_finished_and_muted_members(bot, offline, monkeypatch):
    start = _enable(bot, monkeypatch, 100, 200, 300)
    store.mark_done("g888", 200, ALL_DONE)
    store.mute(888, 300)

    assert await jobs.push_due_groups(start) == [888]
    assert _at_ids(bot.messages[-1]) == [100]


@pytest.mark.asyncio
async def test_collective_push_has_no_at_all_segment(bot, offline, monkeypatch):
    """机器人不是群管，只能逐个 at，不能依赖「@全体成员」。"""

    start = _enable(bot, monkeypatch, 100, 200)
    assert await jobs.push_due_groups(start) == [888]
    ats = [seg.data["qq"] for seg in bot.messages[-1] if seg.type == "at"]
    assert ats == ["100", "200"]
    assert all(str(qq).isdigit() for qq in ats)


@pytest.mark.asyncio
async def test_collective_push_is_silent_when_everyone_finished(bot, offline, monkeypatch):
    start = _enable(bot, monkeypatch, 100)
    store.mark_done("g888", 100, ALL_DONE)

    assert await jobs.push_due_groups(start) == []
    assert not bot.messages
    # 当天已经处理过，即使后面出现新活动也等第二天；没有待提醒成员时不算“已发送”。
    assert store.group(888)["daily_push"]["day"] == start.date().isoformat()
    assert jobs.daily_push_sent(888, start) is False


@pytest.mark.asyncio
async def test_new_activity_waits_for_the_next_day(bot, offline, monkeypatch):
    start = _enable(bot, monkeypatch, 100)
    store.mark_done("g888", 100, ALL_DONE)
    assert await jobs.push_due_groups(start) == []

    store.snapshot("ys")["activities"].append(activity_dict("新活动", "ys", "ys.new#1", 5))
    assert await jobs.push_due_groups(start + timedelta(hours=1)) == []
    assert await jobs.push_due_groups(start + timedelta(days=1)) == [888]
    assert _at_ids(bot.messages[-1]) == [100]


@pytest.mark.asyncio
async def test_collective_push_saves_numbers_for_every_recipient(bot, offline, monkeypatch):
    start = _enable(bot, monkeypatch, 100, 200)
    assert await jobs.push_due_groups(start) == [888]

    await handle_event(bot, group_event("/已完成 1", user_id=200))
    assert store.done_uids("g888", 200) == {"ys.a#1"}


@pytest.mark.asyncio
async def test_manual_push_works_before_time_and_marks_the_day(bot, offline, monkeypatch):
    _enable(bot, monkeypatch, 100)
    early = now().replace(hour=8, minute=0, second=0, microsecond=0)

    assert await jobs.push_group_once(888, bot=bot, current=early) is True
    assert _at_ids(bot.messages[-1]) == [100]
    assert jobs.daily_push_sent(888, early) is True

    assert await jobs.push_due_groups(early.replace(hour=10)) == []


@pytest.mark.asyncio
async def test_failed_send_is_retried_then_gives_up(bot, offline, monkeypatch):
    start = _enable(bot, monkeypatch, 100)

    async def always_fail(api, **data):
        raise RuntimeError("测试：发送失败")

    monkeypatch.setattr(bot, "call_api", always_fail)
    for _ in range(jobs.MAX_PUSH_ATTEMPTS):
        assert await jobs.push_due_groups(start) == []

    state = store.group(888)["daily_push"]
    assert state["attempts"] == jobs.MAX_PUSH_ATTEMPTS
    assert state["done"] is True
    assert await jobs.push_due_groups(start + timedelta(minutes=1)) == []
    assert not bot.messages


@pytest.mark.asyncio
async def test_sent_state_survives_restart(bot, offline, tmp_path, monkeypatch):
    start = _enable(bot, monkeypatch, 100)
    monkeypatch.setattr(store, "path", tmp_path / "push.json")
    assert await jobs.push_due_groups(start) == [888]

    reloaded = DataStore(store.path)
    await reloaded.load()
    monkeypatch.setattr(store, "_data", reloaded.data)

    assert await jobs.push_due_groups(start + timedelta(minutes=5)) == []
    assert len(bot.messages) == 1


@pytest.mark.asyncio
async def test_disabled_group_stays_silent(bot, offline, monkeypatch):
    start = _enable(bot, monkeypatch, 100)
    store.update_group(888, push_enabled=False)

    assert await jobs.push_due_groups(start) == []
    assert not bot.messages


@pytest.mark.asyncio
async def test_refresh_all_uses_source(monkeypatch):
    calls = {}

    async def fake_ensure(force=False):
        calls["force"] = force
        return {"ys": "ok"}

    monkeypatch.setattr(service, "ensure_data", fake_ensure)
    result = await jobs.refresh_all(force=True)
    assert result == {"ys": "ok"}
    assert calls["force"] is True
