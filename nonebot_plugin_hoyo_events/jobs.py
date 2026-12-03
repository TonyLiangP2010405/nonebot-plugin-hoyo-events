from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

import nonebot
from nonebot.adapters.onebot.v11 import Bot, MessageSegment

from .formatter import MAX_LINES, REMINDER_FOOTER, MentionLine
from .messaging import append_lines, build_activity_message
from .models import now, parse_datetime
from .runtime import service, store
from .service import build_message_view_key, build_scope_key, build_view_key

logger = logging.getLogger("nonebot_plugin_hoyo_events")

MAX_PUSH_ATTEMPTS = 5
PUSH_TITLE = "米哈游活动"
_push_lock = asyncio.Lock()


def _bots() -> list:
    result = []
    for bot in nonebot.get_bots().values():
        if isinstance(bot, Bot):
            result.append(bot)
    return result


def daily_push_sent(group_id: int, at: Optional[datetime] = None) -> bool:
    """本群今天是否真的发过集体提醒（没有待提醒成员时不发送）。"""

    day = (at or now()).date().isoformat()
    state = store.group(group_id).get("daily_push") or {}
    return state.get("day") == day and bool(state.get("done") and state.get("sent"))


def _reached(settings, at: datetime) -> bool:
    return (at.hour, at.minute) >= (settings.hour, settings.minute)


async def push_group_once(
    group_id: int,
    bot: Optional[Bot] = None,
    *,
    current: Optional[datetime] = None,
    scheduled: bool = False,
) -> bool:
    """发送本群今天的集体提醒：一张公共活动卡 + 逐个 @ 还没完成的群友。

    没有「@全体成员」权限也能用：插件对名单里的每个人单独发 at 段，
    已完成、免打扰的人会跳过。
    """

    await service.startup()
    candidates = [bot] if bot else _bots()
    if not candidates:
        return False
    if not scheduled and not service.has_data():
        await service.ensure_data()

    async with _push_lock:
        at = current or now()
        settings = service.group_settings(group_id)
        day = at.date().isoformat()
        state = store.group(group_id).get("daily_push") or {}

        if scheduled:
            if not settings.push_enabled or not _reached(settings, at):
                return False
            if state.get("day") == day and state.get("done"):
                return False

        scope = build_scope_key(group_id)
        targets = service.pending_players(scope, group_id, at=at)
        if not targets:
            if scheduled:
                store.update_group(
                    group_id, daily_push={"day": day, "done": True, "attempts": 0}
                )
                await store.commit()
            return False

        view = service.build_view(None, scope="", user_id=0, at=at, group_id=group_id)
        message = await build_activity_message(
            view,
            title=PUSH_TITLE,
            remind_days=settings.remind_days,
            footer=REMINDER_FOOTER,
        )
        # 渲染需要时间，期间可能有人刚完成，发送前按最新进度再确认一次 @ 名单。
        targets = service.pending_players(scope, group_id, at=at)
        if not targets or (scheduled and not service.group_settings(group_id).push_enabled):
            if scheduled:
                store.update_group(
                    group_id, daily_push={"day": day, "done": True, "attempts": 0}
                )
                await store.commit()
            return False

        message += MessageSegment.text("\n\n📣 今天还没完成的群友：")
        append_lines(
            message,
            [
                MentionLine(prefix="· ", users=[uid], suffix=f"还差 {count} 个")
                for uid, count in targets
            ],
        )

        for candidate in candidates:
            try:
                result = await candidate.send_group_msg(group_id=group_id, message=message)
            except Exception as exc:  # noqa: BLE001 - 单个 bot 失败时换下一个
                logger.warning("群 %s 的集体提醒发送失败：%s", group_id, exc)
                continue

            message_id = result.get("message_id") if isinstance(result, dict) else None
            for uid, _count in targets:
                service.remember_view(build_view_key(group_id, uid), view, limit=MAX_LINES)
            service.remember_view(
                scope,
                view,
                build_message_view_key(scope, str(candidate.self_id), message_id),
                limit=MAX_LINES,
            )
            store.update_group(
                group_id,
                daily_push={
                    "day": day,
                    "done": True,
                    "sent": True,
                    "attempts": 0,
                    "sent_at": at.isoformat(),
                },
            )
            await store.commit()
            logger.info("群 %s 已发送集体活动提醒（@ %s 人）", group_id, len(targets))
            return True

        if scheduled:
            attempts = int(state.get("attempts") or 0) + 1 if state.get("day") == day else 1
            store.update_group(
                group_id,
                daily_push={
                    "day": day,
                    "done": attempts >= MAX_PUSH_ATTEMPTS,
                    "attempts": attempts,
                },
            )
            await store.commit()
        return False


async def push_due_groups(current: Optional[datetime] = None) -> list:
    """检查各群，到点的群发一条集体提醒。"""

    await service.startup()
    pushed = []
    for key in list(store.all_groups()):
        if key.isdecimal() and await push_group_once(int(key), current=current, scheduled=True):
            pushed.append(int(key))
    return pushed


async def refresh_all(force: bool = True) -> dict:
    await service.startup()
    return await service.ensure_data(force=force)


async def refresh_if_due(current: Optional[datetime] = None) -> bool:
    """按「刷新分钟」设置决定这次要不要拉数据（设置改了立刻生效）。"""

    await service.startup()
    interval = service.settings.global_settings().refresh_interval
    if interval <= 0:
        return False
    current = current or now()
    last = parse_datetime(store.meta("last_refresh"))
    if last and (current - last).total_seconds() < interval * 60 - 5:
        return False
    await service.ensure_data(force=True)
    return True


def register_jobs(scheduler) -> None:  # noqa: ANN001 - apscheduler 实例
    @scheduler.scheduled_job(
        "interval",
        minutes=1,
        id="hoyo_events_refresh",
        coalesce=True,
        max_instances=1,
        misfire_grace_time=120,
    )
    async def _refresh_job() -> None:
        try:
            await refresh_if_due()
        except Exception as exc:  # noqa: BLE001
            logger.warning("定时刷新活动数据失败：%s", exc)

    @scheduler.scheduled_job(
        "interval",
        seconds=10,
        id="hoyo_events_reminders",
        coalesce=True,
        max_instances=1,
        misfire_grace_time=120,
    )
    async def _reminder_job() -> None:
        try:
            await push_due_groups()
        except Exception as exc:  # noqa: BLE001
            logger.warning("活动推送任务异常：%s", exc)


__all__ = [
    "daily_push_sent",
    "push_due_groups",
    "push_group_once",
    "refresh_all",
    "register_jobs",
]
