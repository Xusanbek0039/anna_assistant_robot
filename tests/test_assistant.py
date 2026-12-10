"""🧠 Shaxsiy yordamchi: topshiriqni tanish, vaqtni hisoblash, budilnik sikli (AI va Telegram soxta)."""
import asyncio
import time
from datetime import datetime

import pytest

import ai
import assistant
import config


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def fresh(fake_storage, monkeypatch):
    monkeypatch.setattr(assistant, "_items", None)
    monkeypatch.setattr(assistant, "_lock", asyncio.Lock())
    assistant._history.clear()
    assistant._last_ring_msg.clear()
    return fake_storage


def fake_ai(monkeypatch, payload):
    seen = {}

    async def chat_json(system, user, **kw):
        seen.update(system=system, user=user, **kw)
        return dict(payload), 42

    monkeypatch.setattr(ai, "chat_json", chat_json)
    return seen


def test_looks_like_task():
    for t in ("ertaga 7 da uyg'ot", "meni soat 6:30 da uygot", "budilnik qo'y", "mushuk rasmini chizib ber",
              "soat 3 da eslat", "разбуди в 7", "draw a cat", "Toshkentda ob-havo qanday?", "nima gap"):
        assert assistant.looks_like_task(t), t
    for t in ("nonga 25 ming ishlatdim", "Alidan 200 ming oldim", "chizg'ich 5000"):
        assert not assistant.looks_like_task(t), t


def test_parse_at_future_and_tomorrow():
    ref = datetime(2026, 12, 9, 8, 0, tzinfo=assistant._TZ)
    assert assistant.parse_at("2026-12-09 09:15", ref).hour == 9
    assert assistant.parse_at("2026-12-09 07:00", ref).day == 10      # o'tib ketgan -> ertaga
    assert assistant.parse_at("06:30", ref).day == 10
    assert assistant.parse_at("2026-11-01 07:00", ref) is None         # juda eski
    assert assistant.parse_at("kecha", ref) is None


def test_answer_passes_web_and_history(monkeypatch):
    seen = fake_ai(monkeypatch, {"action": "answer", "text": "Toshkent — O'zbekiston poytaxti."})
    res = run(assistant.handle(1, "O'zbekiston poytaxti qayer?"))
    assert res["text"].startswith("Toshkent") and res["tokens"] == 42
    assert seen["web"] is config.ASSISTANT_WEB and "Yangi topshiriq: O'zbekiston" in seen["user"]
    run(assistant.handle(1, "aholisi-chi?"))
    assert "Oldingi suhbat" in seen["user"] and "poytaxti" in seen["user"]


def test_alarm_is_saved_and_listed(monkeypatch, fresh):
    when = datetime.fromtimestamp(time.time() + 3600, assistant._TZ)
    fake_ai(monkeypatch, {"action": "alarm", "at": f"{when:%Y-%m-%d %H:%M}", "text": "Ishga turish"})
    res = run(assistant.handle(7, "1 soatdan keyin uyg'ot"))
    assert res["alarm"]["kind"] == "alarm" and "Budilnik qo'yildi" in res["text"]
    assert fresh.d_runtime["_alarms"][0]["uid"] == 7
    assert "Ishga turish" in run(assistant.list_text(7))
    assert "Bekor qilindi: 1" in run(assistant.cancel(7, "all"))
    assert run(assistant.mine(7)) == []


def test_image_action(monkeypatch):
    fake_ai(monkeypatch, {"action": "image", "image_prompt": "a cute cat", "text": "Mushuk"})

    async def draw(prompt):
        assert prompt == "a cute cat"
        return b"\xff\xd8jpeg"

    monkeypatch.setattr(assistant, "draw", draw)
    res = run(assistant.handle(1, "mushuk chizib ber"))
    assert res["image"] == b"\xff\xd8jpeg" and res["text"] == "Mushuk"


def test_alarm_rings_until_ack(monkeypatch):
    sent, calls = [], []

    async def ring(a, text, final):
        sent.append((text, final))

    async def call(a):
        calls.append(a["id"])

    async def scenario():
        item = await assistant.add(5, "alarm", datetime.fromtimestamp(time.time() - 1, assistant._TZ), "Tur")
        await assistant._tick(ring, call)
        await asyncio.sleep(0)                        # qo'ng'iroq vazifasi ishlasin
        assert sent and "UYG'ONING" in sent[-1][0] and not sent[-1][1] and calls == [item["id"]]
        await assistant._tick(ring, call)              # hali ALARM_RING_SECONDS o'tmagan — jim
        assert len(sent) == 1
        assistant._items[0]["last_ring"] -= config.ALARM_RING_SECONDS
        await assistant._tick(ring, call)              # bir daqiqadan keyin — yana
        assert len(sent) == 2
        assert "Xayrli tong" in await assistant.ack(item["id"])
        assert await assistant.mine(5) == []

    run(scenario())


def test_daily_reminder_moves_to_tomorrow():
    sent = []

    async def ring(a, text, final):
        sent.append((text, final))

    async def scenario():
        item = await assistant.add(5, "reminder", datetime.fromtimestamp(time.time() - 1, assistant._TZ),
                                   "Dori", "daily")
        await assistant._tick(ring, None)
        left = await assistant.mine(5)
        assert sent == [("🔔 Eslatma: Dori", True)]
        assert left and left[0]["id"] == item["id"] and left[0]["at"] > time.time() + 86000

    run(scenario())


def test_pollinations_waits_on_free_limit_then_succeeds(monkeypatch):
    import httpx
    calls, sleeps = [], []

    def handler(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(402, json={"error": {"message": "Free limit reached. Retry after 36s"}})
        return httpx.Response(200, content=b"\xff\xd8img", headers={"content-type": "image/jpeg"})

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(assistant.config, "POLLINATIONS_KEY", "")
    monkeypatch.setattr(assistant.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(assistant, "_last_free_draw", 0.0)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await assistant._pollinations(c, "a cat")

    assert run(go()) == b"\xff\xd8img"
    assert len(calls) == 2 and "image.pollinations.ai" in calls[0]
    assert 38 in sleeps


def test_draw_falls_back_to_horde(monkeypatch):
    async def bad(client, prompt):
        raise RuntimeError("pollinations: HTTP 503")

    async def good(client, prompt):
        return b"horde"

    monkeypatch.setattr(assistant, "_pollinations", bad)
    monkeypatch.setattr(assistant, "_horde", good)
    assert run(assistant.draw("x")) == b"horde"
