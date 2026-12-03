from __future__ import annotations

from base64 import b64decode
from io import BytesIO

import pytest
from helpers import group_event
from nonebot.message import handle_event
from PIL import Image

from nonebot_plugin_hoyo_events import cards, jobs
from nonebot_plugin_hoyo_events.runtime import config, store


def _png(message):
    assert message[0].type == "image"
    encoded = message[0].data["file"].removeprefix("base64://")
    with Image.open(BytesIO(b64decode(encoded))) as image:
        assert image.format == "PNG"
        assert image.width == cards.WIDTH
        return image.copy()


@pytest.mark.asyncio
async def test_activity_card_and_push_keep_indices_and_mentions(bot, offline, monkeypatch):
    if not cards._font_path(config.hoyo_events_card_font):
        pytest.skip("系统没有可用的中文字体")
    monkeypatch.setattr(config, "hoyo_events_cards", True)
    store.touch_player("g888", 200)
    store.mark_done("g888", 200, ["ys.a#1", "ys.b#1", "sr.a#1"])
    await handle_event(bot, group_event("/活动 提醒"))
    message = bot.messages[-1]
    _png(message)
    assert [item.data["qq"] for item in message if item.type == "at"] == ["100"]

    await handle_event(bot, group_event("/已完成 1"))
    _png(bot.messages[-1])
    assert store.done_uids("g888", 100) == {"ys.a#1"}

    assert await jobs.push_group_once(888, bot)
    message = bot.messages[-1]
    _png(message)
    assert [item.data["qq"] for item in message if item.type == "at"] == ["100"]
    assert len([item for item in message if item.type == "image"]) == 1


@pytest.mark.asyncio
async def test_push_falls_back_to_text_when_chinese_font_is_missing(bot, offline, monkeypatch):
    monkeypatch.setattr(config, "hoyo_events_cards", True)
    monkeypatch.setattr(cards, "_font_path", lambda _: None)
    store.touch_player("g888", 100)
    assert await jobs.push_group_once(888, bot)
    message = bot.messages[-1]
    assert message[0].type == "text"
    assert "幽境危战" in message.extract_plain_text()
    assert [item.data["qq"] for item in message if item.type == "at"] == ["100"]
