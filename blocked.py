"""🚫 Kim bloklaganini kuzatish: Telegram buni to'g'ridan-to'g'ri aytmaydi, lekin sizni bloklagan odamda
siz tomondan ikki belgi bir vaqtda paydo bo'ladi:
  - «oxirgi faollik» — «uzoq vaqt oldin» (UserStatusEmpty) bo'lib qoladi;
  - profil rasmi ko'rinmay qoladi.
Shu ikkalasi BIRDAN paydo bo'lsa (oldin ko'rinib turgan bo'lsa) — egasiga bot orqali xabar keladi.
Blokdan chiqarsa — yana xabar keladi.

- Real vaqtda: Telegram bloklaganda «status bo'sh» yangilanishini yuboradi — darhol tekshiriladi;
- Zaxira: har BLOCK_CHECK_MINUTES daqiqada shaxsiy chatlar ko'rib chiqiladi (yangilanish o'tib ketgan bo'lsa).
Birinchi tekshiruvda faqat holat eslab qolinadi (eski bloklar uchun xabar kelmaydi).
Bu — taxmin: odam rasmini o'chirib, akkauntiga uzoq kirmasa ham shunday ko'rinadi.
"""
import asyncio
import html
import logging
import time

from telethon import events
from telethon.tl.types import User, UserStatusEmpty

import config
import storage

log = logging.getLogger("blocked")

BLOCKED, OK = "blocked", "ok"
_lock = asyncio.Lock()


def state_of(u) -> str | None:
    """Foydalanuvchi holati: blocked / ok. Kuzatilmaydiganlar (bot, o'chirilgan, rasmiy) — None."""
    if not isinstance(u, User) or u.bot or u.deleted or u.is_self or u.support or u.id == 777000:
        return None
    no_status = u.status is None or isinstance(u.status, UserStatusEmpty)
    no_photo = u.photo is None or type(u.photo).__name__ == "UserProfilePhotoEmpty"
    return BLOCKED if (no_status and no_photo) else OK


def _name(u) -> str:
    return " ".join(p for p in (u.first_name, u.last_name) if p) or str(u.id)


def _text(u, blocked: bool) -> str:
    who = f"<b>{html.escape(_name(u))}</b>" + (f" (@{html.escape(u.username)})" if u.username else "")
    who += f"  <code>{u.id}</code>"
    if blocked:
        return (f"🚫 {who} sizni <b>bloklagan</b> ko'rinadi.\n"
                "<i>Belgilar: oxirgi faollik «uzoq vaqt oldin» bo'ldi va profil rasmi yo'qoldi.</i>")
    return f"✅ {who} sizni <b>blokdan chiqardi</b> (oxirgi faollik va rasmi yana ko'rinyapti)."


async def check(u, notify, realtime: bool = False) -> None:
    """Bitta foydalanuvchini tekshiradi; holat o'zgargan bo'lsa — egasiga xabar."""
    new = state_of(u)
    if new is None:
        return
    async with _lock:
        prof = await storage.profile_get(u.id) or {}
        old = prof.get("blk")
        if old == new:
            return
        await storage.profile_set(u.id, blk=new, blk_at=time.time(), known_name=_name(u))
    # birinchi marta ko'rilgan odam: faqat real vaqt «status bo'sh» yangilanishi bo'lsa xabar beriladi
    if old is None and not (realtime and new == BLOCKED):
        return
    log.info("Blok holati o'zgardi: %s -> %s (%s)", old, new, u.id)
    await notify(_text(u, new == BLOCKED))


def setup(client, notify) -> None:
    """Real vaqt: kimdir «status bo'sh» bo'lsa — profilini yangidan olib tekshiradi."""

    async def on_status(event):
        if not isinstance(event.status, UserStatusEmpty) or not event.is_private:
            return
        try:
            await asyncio.sleep(3)   # rasm yangilanishi ham yetib kelsin
            u = await client.get_entity(event.user_id)
            await check(u, notify, realtime=True)
        except Exception as e:
            log.debug("Blok tekshiruvi bo'lmadi (%s)", type(e).__name__)

    client.add_event_handler(on_status, events.UserUpdate)


async def run(client, notify) -> None:
    """Zaxira: shaxsiy chatlarni muntazam ko'rib chiqadi."""
    await asyncio.sleep(60)
    while True:
        n = 0
        try:
            async for d in client.iter_dialogs(limit=config.BLOCK_SCAN_DIALOGS):
                if d.is_user:
                    await check(d.entity, notify)
                    n += 1
            log.debug("Blok tekshiruvi: %d ta chat", n)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Blok tekshiruvi bo'lmadi (%s)", type(e).__name__)
        await asyncio.sleep(max(5, config.BLOCK_CHECK_MINUTES) * 60)
