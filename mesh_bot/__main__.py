import argparse
import asyncio
import json
import logging
import sqlite3
import sys
from contextlib import contextmanager, closing, nullcontext
from datetime import date, datetime, time, timedelta
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
from mosdiary import MOSDiaryClient
from mosdiary.exceptions import APIHTTPException, MOSDiaryBaseException, TokenExpired

from .ai import Solver, SolverError
from .core import MSK, Grade, Homework, Snapshot, Store
from .digital import DigitalMaterial
from .fill import bridge_key, open_fill_bridge
from .menu import ChatMenu, MonitorStatus, RECONNECT_MESSAGE, digital_homework, homework_for
from .services import (
    MeshSession, SetupError, Telegram, TelegramError, local_settings, positive_id,
    save_session, select_student, snapshot_from_mesh, telegram_token, mesh_snapshot, tomorrow_briefing,
)

LOG = logging.getLogger("mesh_bot")
DATA = Path("data")
SESSION = DATA / "mesh-session.json"
BRIDGE_KEY = DATA / "fill-bridge.key"
DEFAULT_POLL_SECONDS = 15
MIN_POLL_SECONDS = 10


@contextmanager
def installation_lock():
    DATA.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(DATA / "monitor.lock", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            raise SetupError("Закрой другой процесс бота перед запуском этой команды") from error
        yield


async def login(method: str):
    async with MOSDiaryClient() as diary:
        url, expires = await diary.start_qr_login()
        print(f"Открой ссылку на своём устройстве и подтверди вход в Mos ID:\n{url}", flush=True)

        async def code():
            return await asyncio.to_thread(getpass, "Код подтверждения Mos ID: ")

        access, refresh = await diary.wait_qr_login(
            expires, get_code=code, verification_method=method,
        )
        save_session(SESSION, access, refresh)
    print("Сессия МЭШ сохранена.")


async def connect_from_chat(diary: MOSDiaryClient, menu: ChatMenu, student: int | None):
    status = menu.status
    result = "Не удалось завершить вход. Запроси новую ссылку командой /connect."
    try:
        async with MOSDiaryClient() as candidate:
            url, expires = await candidate.start_qr_login()
            await menu.send(f"🔑 Вход в МЭШ\nОткрой ссылку и подтверди вход в Mos ID:\n{url}\n"
                            f"Ссылка действует до {datetime.fromtimestamp(expires, MSK):%H:%M} МСК.")
            access, refresh = await candidate.wait_qr_login(
                expires, get_code=menu.request_login_code, verification_method="sms",
            )
            # Keep the same student if the bot has already selected a profile.
            expected = int(status.scope.rsplit(":", 1)[1]) if status.scope else student
            profile, account_id = await select_student(candidate, expected)
            async with status.diary_lock:
                await diary.close()
                save_session(SESSION, access, refresh)
                diary.aupd_token = access
                diary.aupd_refresh_token = refresh
                diary.id = profile
                diary.uid = None
                status.scope = f"{menu.preferences_scope}:{profile}"
                status.student_account_id = account_id
                status.expired = False
                status.next_manual = 0
                status.result = "Вход в МЭШ выполнен. Обновляю данные."
                status.delivery_wake.set()
        result = "✅ Вход в МЭШ выполнен. Сессия обновлена, бот продолжает работу."
    except TimeoutError:
        result = "Время подтверждения входа истекло. Отправь /connect для новой ссылки."
    except (MOSDiaryBaseException, TelegramError, SetupError, OSError) as error:
        LOG.warning("Вход из Telegram не завершён (%s).", type(error).__name__)
    finally:
        status.reconnecting = False
        status.wake.set()
    try:
        await menu.send(result)
    except TelegramError as error:
        LOG.warning("Результат входа не отправлен (%s).", error.status)


async def send_tomorrow(diary: MOSDiaryClient, menu: ChatMenu, *, manual: bool = False, today: date | None = None) -> bool:
    status = menu.status
    day = (today or datetime.now(MSK).date()) + timedelta(days=1)
    try:
        async with status.diary_lock:
            if status.expired or status.reconnecting or status.scope is None:
                if manual:
                    await menu.send(RECONNECT_MESSAGE if status.expired else "Расписание пока недоступно. Дождись проверки МЭШ.")
                return False
            schedule, tasks = await asyncio.gather(diary.get_lessons([day]), diary.get_homework(day, day), return_exceptions=True)
            for result in (schedule, tasks):
                if isinstance(result, TokenExpired):
                    raise result
            for result in (schedule, tasks):
                if isinstance(result, BaseException):
                    raise result
            homework = [task for task in mesh_snapshot([], tasks).homework.values() if task.due == day.isoformat()]
        plain, formatted = tomorrow_briefing(day, schedule, homework)
        if len(plain.encode("utf-16-le")) // 2 <= 4096:
            try:
                await menu.telegram.send_html(menu.chat, formatted)
            except TelegramError as error:
                if error.status != 400:
                    raise
                await menu.send(plain)
        else:
            await menu.send(plain)
    except TokenExpired:
        status.wake.set()
        if manual:
            await menu.send("Сессия МЭШ обновляется. Повтори /schedule через несколько секунд.")
        return False
    except (MOSDiaryBaseException, TelegramError) as error:
        LOG.warning("Расписание на завтра не отправлено (%s).", type(error).__name__)
        if manual:
            await menu.send("Не удалось получить или отправить расписание. Попробуй /schedule позже.")
        return False
    return True


async def daily_briefings(diary: MOSDiaryClient, menu: ChatMenu):
    while True:
        now = datetime.now(MSK)
        today = now.date().isoformat()
        due = datetime.combine(now.date(), time(15), tzinfo=MSK)
        if now < due:
            await asyncio.sleep((due - now).total_seconds())
            continue
        if (not menu.status.expired and not menu.status.reconnecting
                and menu.status.scope is not None and not menu.store.daily_briefing_sent(menu.preferences_scope, today)):
            if await send_tomorrow(diary, menu, today=now.date()):
                menu.store.mark_daily_briefing(menu.preferences_scope, today)
        if menu.store.daily_briefing_sent(menu.preferences_scope, today):
            midnight = datetime.combine(now.date() + timedelta(days=1), time(0), tzinfo=MSK)
            await asyncio.sleep(max(1, (midnight - datetime.now(MSK)).total_seconds()))
        else:
            await asyncio.sleep(30)


async def monitor(telegram: Telegram, settings: dict):
    chat = positive_id(settings, "TELEGRAM_CHAT_ID", required=True)
    student = positive_id(settings, "MESH_STUDENT_ID")
    seconds = positive_id(settings, "POLL_SECONDS") or DEFAULT_POLL_SECONDS
    if not MIN_POLL_SECONDS <= seconds <= 3600:
        raise SetupError(f"Укажи POLL_SECONDS от {MIN_POLL_SECONDS} до 3600 секунд")
    try:
        tokens = json.loads(SESSION.read_text(encoding="utf-8"))
        access = tokens["aupd_token"]
        refresh = tokens["aupd_refresh_token"]
        if not all(isinstance(value, str) and value for value in (access, refresh)):
            raise ValueError
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        access = refresh = None

    with closing(Store(DATA / "state.sqlite3")) as store:
        async with MOSDiaryClient(aupd_token=access, aupd_refresh_token=refresh) as diary:
            status = MonitorStatus(expired=not access)
            if status.expired:
                status.result = RECONNECT_MESSAGE
            menu = ChatMenu(telegram, chat, store, status, seconds)
            menu.diary_access = lambda: None if status.expired or status.reconnecting else diary.aupd_token
            menu.connect_handler = lambda: connect_from_chat(diary, menu, student)
            menu.schedule_handler = lambda: send_tomorrow(diary, menu, manual=True)
            try:
                menu.solver = Solver.from_settings(telegram.session, settings)
            except SetupError as error:
                menu.solver_setup_error = str(error)
                LOG.warning("ИИ выключен: %s", error)
            workers = [asyncio.create_task(worker) for worker in (
                poll_mesh(diary, menu, student), menu.listen(), deliver_notifications(menu), daily_briefings(diary, menu),
            )]
            try:
                if status.expired:
                    try:
                        await menu.send(f"🔑 {RECONNECT_MESSAGE}")
                    except TelegramError as error:
                        LOG.warning("Статус проверки не отправлен (%s).", error.status)
                await asyncio.gather(*workers)
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                await menu.close()


async def poll_mesh(diary: MOSDiaryClient, menu: ChatMenu, student: int | None):
    status = menu.status
    store = menu.store
    seconds = menu.interval
    clock = asyncio.get_running_loop().time
    session = MeshSession(diary, SESSION)
    delay = seconds
    LOG.info("Частота проверок — каждые %s сек.", seconds)

    async def report(message: str):
        try:
            await menu.send(message)
        except TelegramError as error:
            LOG.warning("Статус проверки не отправлен (%s).", error.status)

    while True:
        if status.expired or status.reconnecting:
            status.wake.clear()
            await status.wake.wait()
            continue
        started = clock()
        manual = status.manual_requested
        status.manual_requested = False
        status.wake.clear()
        status.checking = True
        status.next_manual = started + MIN_POLL_SECONDS
        try:
            async with status.diary_lock:
                if status.reconnecting:
                    continue
                await session.renew_if_due()
                for attempt in range(2):
                    try:
                        if status.scope is None:
                            profile, status.student_account_id = await select_student(diary, student)
                            status.scope = f"{menu.preferences_scope}:{profile}"
                            status.delivery_wake.set()
                        previous = store.previous(status.scope)
                        current = await snapshot_from_mesh(diary, previous)
                        store.record(status.scope, current, menu.preferences_scope)
                        status.delivery_wake.set()
                        if previous is None:
                            LOG.info("Сохранена начальная история МЭШ.")
                        break
                    except TokenExpired:
                        if attempt:
                            raise
                        await session.renew()
        except TokenExpired:
            status.expired = True
            status.result = RECONNECT_MESSAGE
            LOG.error("%s", status.result)
            await report(f"🔑 {status.result}")
            continue
        except MOSDiaryBaseException as error:
            code = error.status_code if isinstance(error, APIHTTPException) else type(error).__name__
            LOG.warning("Ошибка проверки МЭШ (%s). Повторим позже.", code)
            minimum = 60 if code == 429 else seconds
            delay = min(max(delay * 2, minimum), max(seconds, 600))
            status.next_manual = clock() + delay
            status.result = "Не удалось обновить МЭШ. Доступны данные последней успешной проверки."
        else:
            delay = seconds
            status.result = "Данные МЭШ обновлены."
        finally:
            status.checking = False

        if manual:
            await report(status.result)

        wait = max(1, delay - (clock() - started), status.next_manual - clock())
        try:
            await asyncio.wait_for(status.wake.wait(), timeout=wait)
        except TimeoutError:
            pass


async def deliver_notifications(menu: ChatMenu):
    status = menu.status
    delay = 2
    while True:
        await status.delivery_wake.wait()
        status.delivery_wake.clear()
        if status.scope is None:
            continue
        try:
            await menu.store.deliver(status.scope, menu.send)
        except TelegramError as error:
            LOG.warning("Ошибка отправки Telegram (%s). Уведомления остаются в очереди.", error.status)
            await asyncio.sleep(max(delay, error.retry_after + 1))
            delay = min(delay * 2, 60)
            status.delivery_wake.set()
        else:
            delay = 2


async def demo():
    now = datetime.now(MSK)
    stamp = now.isoformat()
    today = now.date().isoformat()
    initial = Snapshot(averages={"algebra": "4.20", "history": "4.67"})
    changed = Snapshot(
        grades={
            "1": Grade("Алгебра", "algebra", today, "5", 2, "Контрольная", created=stamp),
            "2": Grade("История", "history", today, "3", 1, "Ответ на уроке", created=stamp),
        },
        homework={
            "1": Homework(
                "Алгебра", today, "Решить задачи № 24 и 25.", created=stamp,
                digital_materials=[DigitalMaterial("Тест по алгебре")],
            ),
        },
        averages={"algebra": "4.40", "history": "4.25"},
    )

    async def show(message: str):
        print(f"{message}\n")

    with TemporaryDirectory() as directory:
        with closing(Store(Path(directory) / "demo.sqlite3")) as store:
            store.record("demo", initial)
            store.record("demo", changed)
            await store.deliver("demo", show)
            await show(homework_for(changed, "/today", now.date()))
            await show(digital_homework(changed, now.date(), "")[0])


async def main():
    parser = argparse.ArgumentParser(description="Уведомления МЭШ в Telegram")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("pair", "привязать личный чат Telegram"),
        ("demo", "показать примеры без подключения"),
        ("check-ai", "проверить ИИ одним запросом с тестовым вопросом"),
        ("bridge-key", "получить ключ локального расширения"),
        ("fill-bridge", "запустить локальное автозаполнение ЦДЗ"),
    ):
        commands.add_parser(name, help=description)
    run = commands.add_parser("run", help="запустить мониторинг")
    run.add_argument("--login-if-missing", action="store_true", help="выдать ссылку на вход при отсутствии сессии МЭШ")
    auth = commands.add_parser("connect", aliases=["login"], help="один раз подключить МЭШ через Mos ID")
    auth.add_argument("--verification", choices=["sms", "email", "flash_call"], default="sms")
    args = parser.parse_args()
    if args.command == "demo":
        await demo()
        return
    if args.command in {"connect", "login"}:
        with installation_lock():
            await login(args.verification)
        return
    if args.command == "bridge-key":
        print(bridge_key(BRIDGE_KEY))
        return
    settings = local_settings()
    if args.command == "fill-bridge":
        async with aiohttp.ClientSession() as session:
            solver = Solver.from_settings(session, settings)
            if solver is None:
                raise SetupError("Сначала включи ИИ в .env")
            async with open_fill_bridge(solver, BRIDGE_KEY):
                print("Локальное автозаполнение ЦДЗ запущено.", flush=True)
                await asyncio.Event().wait()
        return
    if args.command == "check-ai":
        async with aiohttp.ClientSession() as session:
            solver = Solver.from_settings(session, settings)
            if solver is None:
                raise SetupError("Сначала включи ИИ в .env")
            print(await solver.solve("Сколько будет 2 + 2?"))
        return
    with installation_lock() if args.command == "run" else nullcontext():
        if args.command == "run" and args.login_if_missing and not SESSION.exists():
            await login("sms")
        token = telegram_token(settings)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35)) as session:
            telegram = Telegram(session, token)
            if args.command == "pair":
                chat = await telegram.pair()
                print(f"Добавь в .env строку TELEGRAM_CHAT_ID={chat}")
                return
            await monitor(telegram, settings)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Бот остановлен.")
    except (SetupError, SolverError, TelegramError) as error:
        raise SystemExit(str(error)) from None
    except TimeoutError:
        raise SystemExit("Время ожидания вышло. Запусти команду повторно.") from None
    except MOSDiaryBaseException as error:
        raise SystemExit(f"Ошибка МЭШ ({type(error).__name__}). Проверь вход и повтори команду.") from None
