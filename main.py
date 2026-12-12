import asyncio
import logging
import os
import signal
import sys


import ai
import archive
import assistant
import backup
import blocked
import channels
import cold
import config
import control_bot
import deleted_accounts
import finance
import gdrive
import groups
import health
import instagram
import instance
import report
import runtime
import storage
import tg_login
import userbot
import voicelab
import weekly
from bio_updater import BioUpdater, validate_settings
from presence import keep_online
from tg_client import login, setup_logging, start_bot

log = logging.getLogger("main")


async def supervise(name: str, coro) -> None:
    """Fon vazifasi: kutilmagan xato bilan to'xtasa — logga yozadi va egasini ogohlantiradi,
    lekin qolgan qismlarni (kotiba, bot) to'xtatmaydi."""
    log.info("▶️ %s", name)   # bot jim qolsa, logdan qaysi qismlar ishga tushganini ko'rish uchun
    try:
        await coro
        log.warning("%s vazifasi tugadi", name)
        await control_bot.alert(f"⚠️ {name} to'xtadi. Logni tekshiring.")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("%s vazifasi xato bilan to'xtadi", name)
        await control_bot.alert(f"💥 {name} xato bilan to'xtadi: {type(e).__name__}. "
                                "Qolgan qismlar ishlashda davom etyapti.")


async def supervise_once(name: str, coro) -> None:
    """Bir martalik fon vazifasi: tugashi normal; xato bo'lsa — logga, qolganlar ishlashda davom etadi."""
    try:
        await coro
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("%s bo'lmadi", name)
        await control_bot.alert(f"⚠️ {name} bo'lmadi: {type(e).__name__}. Asosiy akkaunt ishlayapti.")


async def _archive_sync(user) -> None:
    """Mavjud chatlardagi yozishmalarni arxivga nusxalash (bir martalik fon vazifasi)."""
    await asyncio.sleep(20)  # avval kotiba va bot to'liq ishga tushib olsin
    try:
        chats, added = await archive.sync_existing(user, config.ARCHIVE_SYNC_LIMIT)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("Mavjud chatlar arxivga nusxalanmadi")
        await control_bot.alert(f"⚠️ Mavjud chatlarni arxivga nusxalab bo'lmadi: {type(e).__name__}")
        return
    if added:
        await control_bot.alert(f"🗂 Arxiv: {chats} ta chatdan {added} ta xabar nusxalandi. "
                                "Endi ular o'chirilsa ham HTML qilib olasiz.")
    try:  # akkaunti o'chirilgan odamlar bilan yozishmalar — to'liq arxivga va taxminiy ism bilan
        found, gone_added, _ = await deleted_accounts.refresh(user)
        if gone_added:
            await control_bot.alert(f"👻 {found} ta o'chirilgan akkaunt bilan yozishmadan {gone_added} ta xabar "
                                    "arxivga olindi. Ro'yxat: /deleted")
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("O'chirilgan akkauntlar arxivlanmadi")


# Hosting sahifasida ko'rinadigan holat (maxfiy ma'lumotsiz): qaysi bosqichda turibdi va oxirgi xato
STATUS = {"stage": "ishga tushyapti", "error": ""}


class _StageTracker(logging.Handler):
    """main logidagi «1/6 … 6/6» bosqich qatorlarini STATUS ga yozadi."""

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if len(msg) > 3 and msg[0].isdigit() and msg[1:3] == "/6":
            STATUS["stage"] = msg.split(" (xotira", 1)[0]


log.addHandler(_StageTracker())


async def _health_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Hosting health-check uchun: har qanday so'rovga «200 OK» + joriy bosqich va oxirgi xato."""
    try:
        await asyncio.wait_for(reader.read(1024), timeout=5)
        body = f"OK\nBosqich: {STATUS['stage']}\nXotira: {health.memory_note()}\n"
        if STATUS["error"]:
            body += f"Oxirgi xato: {STATUS['error']}\n"
        data = body.encode("utf-8")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                     b"Content-Length: " + str(len(data)).encode() + b"\r\nConnection: close\r\n\r\n" + data)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()


async def start_health_server():
    """PORT o'zgaruvchisi bo'lsa (Docker/PaaS) — 0.0.0.0:$PORT da tinglaydi, aks holda hech narsa qilmaydi."""
    port = os.environ.get("PORT", "").strip()
    if not port.isdigit():
        return None
    server = await asyncio.start_server(_health_http, "0.0.0.0", int(port))
    log.info("Health-check: 0.0.0.0:%s da tinglayapti", port)
    return server


async def serve() -> None:
    """Server rejimi (PORT bor): xato bo'lsa jarayon o'lmaydi — sahifada sababi ko'rinadi va 60 s dan keyin
    qayta urinadi. PORT bo'lmasa (kompyuter, run.bat) — avvalgidek: xato bo'lsa chiqadi."""
    server = await start_health_server()
    if server is None:
        await main()
        return
    while True:
        try:
            await main()
            STATUS["error"] = "dastur to'xtadi (Telegram uzildi?) — qayta ishga tushyapti"
        except asyncio.CancelledError:
            raise
        except SystemExit as e:   # config.require: «.env faylida to'ldirilmagan: ...» — maxfiy qiymat yo'q
            STATUS["error"] = str(e.code)
            log.error("Ishga tushmadi: %s", e.code)
        except Exception as e:    # xabar matnida maxfiy narsa bo'lishi mumkin — sahifaga faqat turi
            STATUS["error"] = f"{type(e).__name__} ({STATUS['stage']} bosqichida) — to'liq matni logda"
            log.exception("Ishga tushishda kutilmagan xato")
        STATUS["stage"] = "60 soniyadan keyin qayta urinadi"
        await asyncio.sleep(60)


async def main() -> None:
    # Ishga tushish bosqichlari logga yoziladi: dastur biror joyda kutib qolsa (Google Drive, boshqa nusxa,
    # Telegram), oxirgi qator qayerda to'xtaganini ko'rsatadi
    if health.limit_malloc_arenas():
        log.info("Xotira: glibc arenalari 2 taga cheklandi (MALLOC_ARENA_MAX=2 kabi)")
    log.info("1/6 Sozlamalar tekshirilyapti (xotira %s)", health.memory_note())
    config.require("API_ID", "API_HASH", "BOT_TOKEN", *([] if ai.is_claude() else ["OPENAI_API_KEY"]),
                   "GOOGLE_OAUTH_CLIENT_ID",
                   "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_DRIVE_ROOT_FOLDER_ID")
    if config.BIO_ENABLED:
        validate_settings()
    log.info("2/6 Google Drive tekshirilyapti — baza shu yerda saqlanadi (xotira %s)", health.memory_note())
    await storage.init(load_db=False)   # baza nusxa qulfi olingandan KEYIN yuklanadi
    main_task = asyncio.current_task()
    if main_task is not None and hasattr(signal, "SIGTERM"):
        try:
            # Render/Linux qayta joylashda SIGTERM yuboradi — qulfni darhol bo'shatish uchun toza to'xtaymiz
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main_task.cancel)
        except (NotImplementedError, RuntimeError):
            pass  # Windows'da add_signal_handler qo'llab-quvvatlanmaydi

    startup_hb = None
    if config.SINGLE_INSTANCE:
        log.info("3/6 Nusxa qulfi olinyapti (xotira %s)", health.memory_note())
        await instance.wait_until_only()  # boshqa nusxa ishlayotgan bo'lsa, Telegram'ga ulanmasdan kutadi

        async def _startup_lost() -> None:
            if main_task is not None:
                main_task.cancel()

        # Login (via_bot) yoki FloodWait uzoq cho'zilsa ham qulf eskirib qolmasligi uchun
        startup_hb = asyncio.create_task(instance.heartbeat(_startup_lost))
    else:
        log.warning("3/6 SINGLE_INSTANCE=false — nusxa qulfi O'CHIQ. Deploy paytida eski va yangi nusxa (yoki "
                    "kompyuter va server) bir vaqtda bitta Telegram sessiyasini ishlatsa, Telegram uni bloklaydi va "
                    "bot qotib qoladi. Tavsiya: SINGLE_INSTANCE=true")
    try:
        # eski nusxa to'xtab, oxirgi o'zgarishlarini Drive'ga yozib bo'lgach — baza yuklanadi
        log.info("Baza Google Drive'dan yuklanyapti (xotira %s)", health.memory_note())
        await storage.load()
        log.info("Baza yuklandi (xotira %s)", health.memory_note())
        await _run(startup_hb)
    finally:
        await storage.close()   # oxirgi o'zgarishlar Drive'ga — qulf bo'shatilishidan OLDIN
        if startup_hb is not None and not startup_hb.done():
            startup_hb.cancel()
            try:
                await startup_hb
            except asyncio.CancelledError:
                pass
        if config.SINGLE_INSTANCE:
            await instance.release()  # ishga tushishda xato/chiqish bo'lsa ham qulf darhol bo'shaydi


async def _run(startup_hb: asyncio.Task | None = None) -> None:
    await runtime.load()
    await channels.load()       # 📢 arxivlanadigan kanallar (/kanallar)
    await groups.load()         # 👥 klonlanadigan va arxivlanadigan guruhlar (/guruhlar)
    await gdrive.load_token()   # botdan (/drive) qayta ulangan bo'lsa — yangi token bazada

    problem = await ai.check_key()
    if problem:
        log.error("AI: %s. Kotiba hozircha faqat shablon matn bilan javob beradi.", problem)
    else:
        log.info("AI ishlayapti: %s", ai.label())
    log.info("Ovoz sozlamalari: %s", voicelab.describe())
    if voicelab.audio_tools_problem():
        log.error(voicelab.audio_tools_problem())

    log.info("4/6 Shaxsiy akkauntga (userbot) ulanyapti (xotira %s)", health.memory_note())
    # Sessiya: SESSION_STRING -> anna.session -> bazadagi (bot orqali kirilgan) sessiya
    user = await tg_login.open_client()
    try:
        # Birinchi ishga tushishda telefon raqam, Telegram kodi (va 2FA parol) terminalda so'raladi;
        # terminal yo'q bo'lsa (server) — nazorat botida so'raladi
        await login(user, via_bot=True)
        bot = None
    except tg_login.NeedsBotLogin:
        log.info("5/6 Nazorat botiga ulanyapti — Telegram akkaunt bot orqali ulanadi (xotira %s)",
                 health.memory_note())
        bot, bot_me = await start_bot()
        await tg_login.via_bot(bot, user)
        await login(user)
    me = await user.get_me()
    log.info("Akkaunt: %s (id %s)", me.first_name, me.id)
    await tg_login.remember_owner(me.id)

    if bot is None:
        log.info("5/6 Nazorat botiga ulanyapti (BOT_TOKEN) (xotira %s)", health.memory_note())

        async def _tell_owner(text: str) -> None:   # bot hali yo'q — «Saqlangan xabarlar»ga yoziladi
            await user.send_message("me", text)

        bot, bot_me = await start_bot(notify=_tell_owner)
    log.info("Nazorat boti: @%s — botga /start bosishni unutmang", bot_me.username)

    control_bot.setup(bot, user, owner_id=me.id)
    await control_bot.load_allowed()   # 🔑 /ruxsat berilganlar
    await control_bot.set_commands(bot, me.id)  # "/" bosilganda chiqadigan menyu
    userbot.setup(user, me_id=me.id)
    # o'chirilgan / tahrirlangan yozishmalar
    archive.setup(user, me.id, control_bot.deleted_alert, control_bot.edited_alert)
    # 📸 Instagram: bir martalik media, avtojavob, arxiv
    instagram.setup(control_bot.alert, control_bot.send_ig_media, control_bot.ig_notify)
    # 👥 tanlangan guruhlarga kelgan xabarlar botga nusxalanadi (/guruhlar)
    groups.setup(user, control_bot.group_clone_text, control_bot.send_media)
    gdrive.set_auth_hook(control_bot.drive_auth_alert)  # token o'lsa — bitta xabar + qayta ulash tugmasi
    monitor = health.Monitor(user, control_bot.alert)
    control_bot.ctx.monitor = monitor

    try:
        await bot.send_message(me.id, "🟢 Anna ishga tushdi (v2). Pastdagi tugmalardan foydalaning.",
                               buttons=control_bot.main_keyboard())
    except Exception:
        log.warning("Botdan xabar yuborib bo'lmadi — Telegram'da @%s ga /start bosing", bot_me.username)

    # Online holat doim ishga tushadi: /online on|off uni botdan boshqaradi (standart — KEEP_ONLINE)
    background = [
        supervise("Bazani Drive'ga saqlash", storage.run_sync()),
        # 📱 2-akkaunt fonda ulanadi — u qotib qolsa ham asosiy akkaunt va bot ishlayveradi
        supervise_once("2-akkauntni ulash", control_bot.restore_second()),
        supervise("Online holat", keep_online(user)),
        supervise("Holat nazorati", monitor.run()),
        supervise("Budilnik va eslatmalar", assistant.run(control_bot.alarm_ring, control_bot.alarm_call)),
    ]
    if config.SINGLE_INSTANCE:
        if startup_hb is not None and not startup_hb.done():
            startup_hb.cancel()

        async def _lost() -> None:
            await control_bot.alert("⚠️ Anna'ning boshqa nusxasi ishga tushdi — bu nusxa to'xtadi "
                                    "(ikkalasi birga ishlasa, xabarlar ikki martadan kelardi).")
            await user.disconnect()
            await bot.disconnect()
        background.append(supervise("Nusxa nazorati", instance.heartbeat(_lost)))
    if config.BIO_ENABLED:
        background.append(supervise("Bio yangilash", BioUpdater(user).run()))
    else:
        log.info("Avtomatik bio o'chirilgan (BIO_ENABLED=false)")
    if config.ARCHIVE_SYNC_LIMIT > 0:
        background.append(_archive_sync(user))
    if gdrive.enabled():
        background.append(supervise("Google Drive arxivi", archive.drive_loop(control_bot.alert)))
        background.append(supervise("Google Drive media", archive.drive_media_loop(user, control_bot.alert)))
        background.append(supervise("Bazani zaxiralash", backup.run(control_bot.alert)))
        background.append(supervise("Eski arxivni Drive'ga ko'chirish", cold.run()))
    else:
        log.info("Google Drive arxivi o'chiq - .env da yo'q: %s", ", ".join(gdrive.missing()))
    background += [
        *([supervise("Instagram", instagram.run()),
           supervise("Instagram arxivi", instagram.backfill_loop(control_bot.alert)),
           supervise("Instagram media", instagram.media_loop()),
           *([supervise("Instagram Drive", instagram.drive_loop(control_bot.alert))] if gdrive.enabled() else []),
           ] if config.INSTAGRAM_ENABLED else []),
        supervise("Guruh xabarlarini klonlash", groups.run()),
        supervise("Haftalik chat hisoboti", weekly.run(control_bot.send_weekly, control_bot.account_slots)),
    ]
    if config.BLOCK_WATCH_ENABLED:   # 🚫 kimdir bloklasa — botga xabar
        blocked.setup(user, control_bot.send_html)
        background.append(supervise("Blok kuzatuvi", blocked.run(user, control_bot.send_html)))
    if config.REPORT_ENABLED:
        background.append(supervise("Kunlik hisobot", report.run(control_bot.send_html, control_bot.account_slots)))
    if config.FINANCE_ENABLED:
        background.append(supervise("Moliya hisoboti", finance.run_reports(control_bot.send_html)))

    log.info("6/6 Hammasi ishga tushdi: %d fon vazifasi, xotira %s. To'xtatish: Ctrl+C",
             len(background), health.memory_note())
    try:
        # Telegram klientlaridan biri uzilsa — dastur tugaydi (run.bat qayta ishga tushiradi)
        await asyncio.gather(user.run_until_disconnected(), bot.run_until_disconnected(), *background)
    except asyncio.CancelledError:
        # Ctrl+C — egasini xabardor qilib to'xtaymiz
        try:
            await asyncio.wait_for(bot.send_message(me.id, "🔴 Anna to'xtatildi."), timeout=5)
        except Exception:
            pass
        raise
    except Exception as e:
        log.exception("Dastur xato bilan to'xtadi")
        try:
            await asyncio.wait_for(
                bot.send_message(me.id, f"💥 Anna xato bilan to'xtadi: {type(e).__name__}. "
                                        "Logni tekshiring (run.bat bo'lsa, o'zi qayta ishga tushadi)."),
                timeout=5)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    setup_logging()
    try:
        asyncio.run(serve())
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("To'xtatildi")
    except SystemExit:
        raise
    except Exception:
        log.exception("Ishga tushishda kutilmagan xato")
        sys.exit(1)
