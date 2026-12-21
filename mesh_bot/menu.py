import asyncio
import logging
import re
import secrets
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import groupby

import aiohttp

from .ai import Solver, SolverError
from .core import (
    MSK, Homework, Snapshot, Store, date_label, moscow_time, number,
    telegram_chunks, time_label,
)
from .digital import DIARY_URL, cdz_link_identity, official_material_url, pasted_assignment_hint
from .fill import photo_sheet
from .native_cdz import NativeTest, material_id
from .services import Telegram, TelegramError, fetch_diary_image
from .stats import report_png, report_text, weekly_report

LOG = logging.getLogger(__name__)
HOMEWORK = "📚 ДЗ"
TODAY = "📚 ДЗ сегодня"
TOMORROW = "📚 ДЗ завтра"
WEEK = "🗓 ДЗ на неделю"
OVERDUE = "⏳ Просроченное ДЗ"
SEARCH = "🔎 Найти ДЗ"
CDZ = "💻 ЦДЗ"
GRADES = "📝 Последние оценки"
AVERAGES = "📊 Средние баллы"
SETTINGS = "⚙️ Уведомления"
REFRESH = "🔄 Проверить сейчас"
STATUS = "ℹ️ Статус"
SOLVE = "🧠 Решить с ИИ"
WEEK_STATS = "📈 Статистика за неделю"
BACK = "↩️ Главное меню"
CONNECT = "🔑 Войти в МЭШ"
SCHEDULE = "📅 Завтра — уроки и ДЗ"
RECONNECT_MESSAGE = "МЭШ просит войти заново. Нажми «Войти в МЭШ» или отправь /connect."

COMMANDS = (
    ("today", TODAY), ("tomorrow", TOMORROW), ("week", WEEK), ("overdue", OVERDUE),
    ("find", SEARCH), ("cdz", CDZ), ("grades", GRADES), ("averages", AVERAGES),
    ("settings", SETTINGS), ("refresh", REFRESH), ("status", STATUS),
    ("solve", SOLVE), ("stats", WEEK_STATS),
    ("connect", CONNECT), ("schedule", SCHEDULE),
)


def keyboard(rows: list[list[str]]) -> dict:
    return {
        "keyboard": [[{"text": text} for text in row] for row in rows],
        "resize_keyboard": True,
        "is_persistent": True,
    }


MENU = keyboard([
    [HOMEWORK, CDZ],
    [SCHEDULE],
    [SOLVE, WEEK_STATS],
    [GRADES, AVERAGES],
    [SETTINGS],
    [REFRESH, STATUS],
    [CONNECT],
])
HOMEWORK_MENU = keyboard([[TODAY, TOMORROW], [WEEK, OVERDUE], [SEARCH, BACK]])


def normalized(text: str) -> str:
    return text.casefold().replace("ё", "е")


def display_homework(title: str, items: list[Homework], empty: str) -> str:
    if not items:
        return f"{title}\n\n{empty}"
    parts = [title]
    has_materials = False
    ordered = sorted(items, key=lambda task: (task.due, task.done, normalized(task.subject)))
    for due, tasks in groupby(ordered, key=lambda task: task.due):
        blocks = [f"📅 {date_label(due)}"]
        for task in tasks:
            status = "✅" if task.done else "▫️"
            lines = [f"{status} {task.subject}"]
            if task.text:
                lines.append(task.text)
            if task.digital or task.attachments:
                has_materials = True
                lines.append(f"Материалы к ДЗ: {task.digital} · Вложения: {task.attachments}")
            if task.digital_materials:
                lines.append("💻 ЦДЗ · открыть через /cdz")
            if not (task.text or task.digital or task.attachments):
                has_materials = True
                lines.append("Задание доступно в дневнике")
            blocks.append("\n".join(lines))
        parts.append("\n\n".join(blocks))
    if has_materials:
        parts.append(f"Открыть дневник · {DIARY_URL}")
    return "\n\n".join(parts)


def homework_for(snapshot: Snapshot, action: str, today: date) -> str:
    if action == "/overdue":
        items = [
            task for task in snapshot.homework.values()
            if task.due < today.isoformat() and not task.done
        ]
        return display_homework(OVERDUE, items, "За последние 14 дней просроченных заданий нет.")
    days_ahead = 1 if action == "/tomorrow" else 0
    start = today + timedelta(days=days_ahead)
    end = start + timedelta(days=6 if action == "/week" else 0)
    items = [
        task for task in snapshot.homework.values()
        if start.isoformat() <= task.due <= end.isoformat()
    ]
    title = {"/today": TODAY, "/tomorrow": TOMORROW, "/week": WEEK}[action]
    return display_homework(title, items, "На этот период заданий нет.")


def find_homework(snapshot: Snapshot, query: str) -> str:
    words = normalized(query).split()
    if not words:
        return "Напиши предмет или слова из задания, например «алгебра»."
    items = [
        task for task in snapshot.homework.values()
        if all(word in normalized(f"{task.subject} {task.text}") for word in words)
    ]
    return display_homework("🔎 Результаты поиска", items, "Ничего не найдено.")


def digital_homework(
    snapshot: Snapshot, today: date, argument: str, can_solve: bool = False
) -> tuple[str, dict]:
    page_size = 7
    tasks = sorted(
        ((key, task) for key, task in snapshot.homework.items() if task.digital_materials),
        key=lambda pair: (pair[1].done, pair[1].due < today.isoformat(), pair[1].due, pair[1].subject),
    )
    pages = max(1, (len(tasks) + page_size - 1) // page_size)
    if argument and not re.fullmatch(r"[1-9][0-9]{0,3}", argument):
        return "Чтобы открыть страницу, напиши, например, /cdz 2.", {}
    page = int(argument or "1")
    if page > pages:
        return f"Страница {page} недоступна. Всего страниц: {pages}.", {}
    buttons = []
    title = f"{CDZ} · {len(tasks)}"
    lines = [title if pages == 1 else f"{title} · страница {page} из {pages}"]
    start = (page - 1) * page_size
    for key, task in tasks[start:start + page_size]:
        marker = "✅" if task.done else "▫️"
        lines.append(f"{marker} {task.subject} · к {date_label(task.due)}")
        if task.text:
            excerpt = " ".join(task.text.split())
            lines.append(excerpt if len(excerpt) <= 135 else f"{excerpt[:132]}…")
        links = 0
        valid_key = key.isascii() and key.isdecimal() and len(key) <= 24
        for index, material in enumerate(task.digital_materials[:4]):
            if url := official_material_url(material.url):
                label = f"{task.subject} · {material.title}"[:60]
                buttons.append([{"text": label, "url": url}])
                links += 1
            if valid_key and (task.entry_id or task.student_entry_id) and (material_id(url) or material.assigned_url):
                actions = [{"text": "Проверить запуск", "callback_data": f"probe_hw:{key}:{index}"}]
                if can_solve and not task.done:
                    actions.insert(0, {
                        "text": f"Решить и сдать · {task.subject}"[:60],
                        "callback_data": f"submit_hw:{key}:{index}",
                    })
                buttons.append(actions)
        if links < len(task.digital_materials):
            if links:
                lines.append("Остальные материалы — в разделе «Задания» МЭШ.")
            else:
                lines.append("Открой задание в разделе «Задания» МЭШ.")
        if can_solve and valid_key and (task.text or task.images):
            buttons.append([{
                "text": f"Решить из дневника · {task.subject}"[:60], "callback_data": f"solve_hw:{key}",
            }])
    if not tasks:
        lines.append("В сохранённых данных цифровых заданий нет.")
    if page < pages:
        lines.append(f"Следующая страница · /cdz {page + 1}")
    buttons.append([{"text": "Открыть дневник МЭШ", "url": DIARY_URL}])
    return "\n".join(lines), {"inline_keyboard": buttons}


def assigned_link_matches(
    snapshot: Snapshot, identity: tuple[str, str], hint: tuple[str, str | None] | None = None,
):
    direct = []
    hinted = []
    for key, task in snapshot.homework.items():
        if task.done or not re.fullmatch(r"[0-9]{1,24}", key):
            continue
        for index, material in enumerate(task.digital_materials[:4]):
            links = (material.url, material.assigned_url)
            if any(link and cdz_link_identity(link) == identity for link in links):
                direct.append((key, index, task))
                break
            if hint and (material_id(material.url) or "").lower() == hint[0]:
                hinted.append((key, index, task))
                break
    if direct:
        return direct
    if hint and hint[1]:
        # The work ID only disambiguates candidates from the logged-in pupil's diary.
        selected = [
            item for item in hinted
            if hint[1] in {item[0], str(item[2].entry_id), str(item[2].student_entry_id)}
        ]
        if selected:
            return selected
    return hinted


def recent_grades(snapshot: Snapshot) -> str:
    def grade_time(grade):
        if grade.created:
            return moscow_time(grade.created)
        return datetime.combine(date.fromisoformat(grade.date), time.min, tzinfo=MSK)

    recent = sorted(snapshot.grades.values(), key=grade_time, reverse=True)[:10]
    if not recent:
        return "Оценок пока нет."
    lines = ["📝 Последние оценки"]
    for grade in recent:
        when = time_label(grade.created) if grade.created else date_label(grade.date)
        description = f" · {grade.work}" if grade.work else ""
        lines.append(f"{grade.subject} · {grade.value} (вес {grade.weight}){description}\n{when}")
    return "\n\n".join(lines)


def subject_averages(snapshot: Snapshot, today: date) -> str:
    periods = []
    for key, value in snapshot.averages.items():
        parts = key.rsplit("|", 2)
        if len(parts) == 3:
            subject, start, end = parts
            if start <= today.isoformat() <= end:
                periods.append((subject, start, end, number(Decimal(value))))
    if not periods:
        return "Средних баллов за текущий учебный период пока нет."
    lines = ["📊 Средние баллы за текущий период"]
    lines.extend(
        f"{subject} · {value}"
        for subject, _, _, value in sorted(periods, key=lambda row: normalized(row[0]))
    )
    return "\n".join(lines)


@dataclass
class MonitorStatus:
    scope: str | None = None
    student_account_id: int | None = None
    result: str = "Ожидаю первую проверку МЭШ."
    expired: bool = False
    reconnecting: bool = False
    checking: bool = False
    manual_requested: bool = False
    next_manual: float = 0.0
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    delivery_wake: asyncio.Event = field(default_factory=asyncio.Event)
    diary_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def request_refresh(self, now: float) -> str:
        if self.reconnecting:
            return "Ожидаю подтверждение входа в МЭШ."
        if self.expired:
            return RECONNECT_MESSAGE
        if self.checking or self.manual_requested:
            return "Проверка МЭШ уже запущена."
        if now < self.next_manual:
            seconds = int(self.next_manual - now) + 1
            return f"Повторная проверка будет доступна через {seconds} сек."
        self.manual_requested = True
        self.wake.set()
        return "Запросил проверку МЭШ."


class ChatMenu:
    def __init__(
        self, telegram: Telegram, chat: int, store: Store, status: MonitorStatus, interval: int,
        solver: Solver | None = None,
    ):
        self.telegram = telegram
        self.chat = chat
        self.store = store
        self.status = status
        self.interval = interval
        self.preferences_scope = f"{telegram.bot_id}:{chat}"
        self.awaiting_query = False
        self.awaiting_solve = False
        self.solver = solver
        self.solver_setup_error = ""
        self.solver_task: asyncio.Task | None = None
        self.diary_access = None
        self.connect_handler = None
        self.schedule_handler = None
        self.connect_task: asyncio.Task | None = None
        self.login_code: asyncio.Future | None = None
        self.pending_links: dict[str, tuple[float, str, int, str, bool]] = {}

    async def send(self, message: str, markup: dict | None = None):
        for index, part in enumerate(telegram_chunks(message)):
            await self.telegram.send(self.chat, part, markup if index == 0 else None)

    async def request_connect(self):
        if self.connect_handler is None:
            await self.send("Вход в МЭШ сейчас недоступен.")
            return
        if self.connect_task and not self.connect_task.done():
            await self.send("Вход уже запрошен. Используй последнюю ссылку или отправь /cancel_login, чтобы отменить вход.")
            return
        if self.solver_task and not self.solver_task.done():
            await self.send("Дождись завершения текущего задания.")
            return
        self.status.reconnecting = True
        self.status.wake.set()
        self.connect_task = asyncio.create_task(self.connect_handler())

    async def request_login_code(self) -> str:
        self.login_code = asyncio.get_running_loop().create_future()
        try:
            await self.send("Mos ID запросил SMS-код. Отправь в этот личный чат /mesh_code и шесть цифр. Код нужен только для текущего входа.")
            return await asyncio.wait_for(self.login_code, timeout=180)
        finally:
            self.login_code = None

    async def settings(self, action: str):
        preferences = self.store.preferences(self.preferences_scope)
        switches = {
            "/grades_on": ("grades", True),
            "/grades_off": ("grades", False),
            "/homework_on": ("homework", True),
            "/homework_off": ("homework", False),
        }
        if action in switches:
            field_name, enabled = switches[action]
            preferences = replace(preferences, **{field_name: enabled})
            self.store.set_preferences(self.preferences_scope, preferences)
        grades = "выкл." if not preferences.grades else "вкл."
        homework = "выкл." if not preferences.homework else "вкл."
        await self.send(
            f"⚙️ Уведомления\n\nОценки · {grades}\nДЗ · {homework}",
            keyboard([
                ["Выключить оценки" if preferences.grades else "Включить оценки"],
                ["Выключить ДЗ" if preferences.homework else "Включить ДЗ"],
                [BACK],
            ]),
        )

    async def week_stats(self, snapshot: Snapshot, scope: str, today: date):
        baseline_day = today - timedelta(days=7)
        history = self.store.average_history(scope, baseline_day.isoformat(), today.isoformat())
        report = weekly_report(snapshot, history, today)
        image = await asyncio.to_thread(report_png, report)
        await self.send(report_text(report))
        await self.telegram.send_photo(self.chat, image)

    async def request_solution(self, question: str, photo_id: str | None):
        if self.solver is None:
            await self.send(self.solver_setup_error or "ИИ пока выключен. Выбери AI_PROVIDER и AI_MODEL в .env по инструкции.")
            return
        if not question and not photo_id:
            self.awaiting_solve = True
            formats = "ссылку на ЦДЗ, текст с вариантами или фото" if self.solver.vision else "ссылку на ЦДЗ или текст с вариантами"
            await self.send(f"Пришли {formats}. Бот отправит это задание выбранному ИИ-провайдеру.")
            return
        if photo_id and not self.solver.vision:
            self.awaiting_solve = True
            await self.send("Для этой модели выключено распознавание фото. Вставь текст задания.")
            return
        if self.solver_task is not None and not self.solver_task.done():
            self.awaiting_solve = True
            await self.send("Предыдущее задание ещё решается. Пришли следующее после ответа.")
            return
        self.solver_task = asyncio.create_task(self.solve_and_reply(question, photo_id))

    async def request_link_solution(self, link: str, *, activate: bool):
        identity = cdz_link_identity(link)
        if identity is None:
            await self.send("Для решения по ссылке нужна ссылка на тест или материал Библиотеки МЭШ.")
            return
        scope = self.status.scope
        snapshot = self.store.previous(scope) if scope else None
        parsed_link = pasted_assignment_hint(link)
        hint = parsed_link[1:] if parsed_link else None
        matches = assigned_link_matches(snapshot, identity, hint) if snapshot else []
        if not matches:
            await self.send(
                "Этой ссылки нет среди незавершённых ЦДЗ в твоём дневнике. "
                "Обнови МЭШ кнопкой «Проверить сейчас» и скопируй ссылку из карточки нужного задания."
            )
            return
        if activate and len(matches) == 1:
            key, index, _ = matches[0]
            await self.request_native_submission(key, index, pasted_url=parsed_link[0] if parsed_link else None)
            return
        self.pending_links.clear()
        expires = asyncio.get_running_loop().time() + 300
        rows = []
        mode = "submit" if activate else "draft"
        label = "Решить и сдать" if activate else "Решить"
        for key, index, task in matches[:10]:
            callback = f"{mode}_hw:{key}:{index}"
            if parsed_link:
                nonce = secrets.token_urlsafe(8)
                self.pending_links[nonce] = (expires, key, index, parsed_link[0], not activate)
                callback = f"solve_link:{nonce}"
            rows.append([{
                "text": f"{label} · {task.subject}, к {date_label(task.due)}"[:60],
                "callback_data": callback,
            }])
        explanation = "Нашёл несколько назначений. Выбери нужное." if len(matches) > 1 else "Нашёл ЦДЗ в твоём дневнике."
        outcome = "Бот заполнит и сдаст тест." if activate else "Бот пришлёт ответы в чат."
        await self.send(
            f"{explanation} {outcome} Открытие вопросов может засчитать попытку.",
            {"inline_keyboard": rows},
        )

    async def request_homework_solution(self, key: str):
        if self.solver is None:
            await self.send("ИИ пока выключен. Проверь AI_PROVIDER в .env.")
            return
        if self.solver_task is not None and not self.solver_task.done():
            await self.send("Дождись решения предыдущего задания.")
            return
        snapshot = self.store.previous(self.status.scope) if self.status.scope else None
        task = snapshot.homework.get(key) if snapshot else None
        if task is None or not task.digital_materials:
            await self.send("Это ЦДЗ больше не доступно в сохранённом списке.")
            return
        if not task.text and not task.images:
            await self.send("МЭШ показала только ссылку. Открой тест и запусти автозаполнение в браузере.")
            return
        question = (
            f"Предмет: {task.subject}. Реши, только если условие или рисунок ниже действительно содержат вопрос. "
            f"Если дневник вернул только указание открыть ЦДЗ, так и сообщи.\n\n{task.text[:5000]}"
        )
        self.solver_task = asyncio.create_task(self.solve_and_reply(question, None, task.images))

    async def request_native_submission(
        self, key: str, index: int, *, probe: bool = False, draft_only: bool = False, pasted_url: str | None = None,
    ):
        if self.status.expired or self.status.reconnecting:
            await self.send(RECONNECT_MESSAGE if self.status.expired else "Ожидаю подтверждение входа в МЭШ.")
            return
        if self.solver is None and not probe:
            await self.send("ИИ пока выключен. Проверь AI_PROVIDER в .env.")
            return
        if self.solver_task is not None and not self.solver_task.done():
            await self.send("Дождись решения предыдущего задания.")
            return
        scope = self.status.scope
        snapshot = self.store.previous(scope) if scope else None
        homework = snapshot.homework.get(key) if snapshot else None
        if homework is None or index >= len(homework.digital_materials) or (homework.done and not probe):
            await self.send("Это ЦДЗ уже отмечено выполненным или недоступно.")
            return
        entry_id = homework.entry_id or homework.student_entry_id
        digital = homework.digital_materials[index]
        material = material_id(digital.url)
        if pasted_url:
            parsed_link = pasted_assignment_hint(pasted_url)
            identity = cdz_link_identity(pasted_url)
            pairs = (
                assigned_link_matches(snapshot, identity, parsed_link[1:]) if parsed_link and identity else []
            )
            if not any((candidate_key, candidate_index) == (key, index) for candidate_key, candidate_index, _ in pairs):
                await self.send("Ссылка больше не совпадает с заданием в дневнике. Обнови МЭШ и пришли её снова.")
                return
        token = self.diary_access() if self.diary_access else None
        if not (material or digital.assigned_url) or not entry_id or not token or not scope:
            await self.send("Данные для запуска ЦДЗ ещё недоступны. Проверь статус МЭШ.")
            return
        profile = int(scope.rsplit(":", 1)[1])
        options = {}
        if homework.student_entry_id and homework.student_entry_id != entry_id:
            options["student_entry_id"] = homework.student_entry_id
        if digital.assigned_url:
            options["assigned_url"] = digital.assigned_url
        if probe:
            options["probe"] = True
        if draft_only:
            options["draft_only"] = True
        if pasted_url:
            options["pasted_url"] = pasted_url
        self.solver_task = asyncio.create_task(
            self.submit_native(material, entry_id, profile, token, scope, **options)
        )

    async def submit_native(
        self, material: str | None, entry_id: int, profile: int, token: str, scope: str, *,
        student_entry_id: int | None = None, assigned_url: str | None = None,
        probe: bool = False, draft_only: bool = False, pasted_url: str | None = None,
    ):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=18)) as session:
                client = NativeTest(session, token, profile, student_account_id=self.status.student_account_id)
                if probe:
                    await self.send("Проверяю ссылку на тест. Запросов на создание попытки здесь нет.")
                    await client.resolve(
                        material, entry_id, student_entry_id=student_entry_id, assigned_url=assigned_url,
                    )
                    trace = "\n".join(client.launch_trace)
                    result = f"МЭШ вернула ссылку с контекстом попытки.\n\n{trace}"
                else:
                    outcome = "подготовлю ответы" if draft_only else "решу и сдам тест"
                    await self.send(f"Проверяю назначение. Если МЭШ подтвердит его, {outcome}. Открытие теста может засчитать попытку.")
                    result = await client.run(
                        material, entry_id, self.solver, self.store, scope,
                        student_entry_id=student_entry_id, assigned_url=assigned_url, draft_only=draft_only,
                        pasted_url=pasted_url,
                    )
        except SolverError as error:
            result = str(error)
        except (aiohttp.ClientError, TimeoutError):
            result = "МЭШ сейчас недоступна. Бот не получил ответ на проверку." if probe else (
                "МЭШ сейчас недоступна. Бот не получил подтверждение запуска."
            )
        except TelegramError:
            return
        except Exception as error:
            LOG.warning("Ошибка работы с тестом МЭШ (%s).", type(error).__name__)
            result = "Не удалось обработать тест. Проверь состояние попытки в МЭШ."
        try:
            await self.send(result)
        except TelegramError as error:
            LOG.warning("Статус сдачи ЦДЗ не отправлен (%s).", error.status)

    async def solve_and_reply(
        self, question: str, photo_id: str | None, diary_images: list[str] | None = None
    ):
        try:
            try:
                await asyncio.wait_for(self.telegram.call("sendChatAction", chat_id=self.chat, action="typing"), timeout=1)
            except (TimeoutError, TelegramError):
                pass
            photo = None
            if photo_id:
                try:
                    photo = await self.telegram.download_photo(photo_id)
                except TelegramError:
                    raise SolverError("Не удалось скачать фото. Пришли скриншот до 5 МБ или вставь текст.") from None
            elif diary_images:
                if not self.solver.vision:
                    raise SolverError("У задания есть фото. Включи AI_VISION и выбери модель с поддержкой изображений.")
                access = self.diary_access() if self.diary_access else None
                images = await asyncio.gather(*(
                    fetch_diary_image(self.telegram.session, url, access) for url in diary_images
                ))
                if any(image is None for image in images):
                    raise SolverError("МЭШ не отдала все изображения. Открой задание и пришли скриншот через /solve.")
                photo = await asyncio.to_thread(photo_sheet, [
                    (f"image {index + 1}", image) for index, image in enumerate(images) if image is not None
                ])
            answer = await self.solver.solve(question, photo)
        except SolverError as error:
            answer = str(error)
        except Exception as error:
            LOG.warning("Ошибка адаптера ИИ (%s).", type(error).__name__)
            answer = "Не удалось получить ответ от ИИ. Проверь настройки провайдера."
        try:
            await self.send(answer)
        except TelegramError as error:
            LOG.warning("Ответ ИИ не отправлен (%s).", error.status)

    async def close(self):
        tasks = [task for task in (self.solver_task, self.connect_task) if task and not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def handle(self, text: str, photo_id: str | None = None):
        aliases = {label: f"/{command}" for command, label in COMMANDS}
        aliases.update({
            BACK: "/start",
            HOMEWORK: "/homework",
            "Включить оценки": "/grades_on", "Выключить оценки": "/grades_off",
            "Включить ДЗ": "/homework_on", "Выключить ДЗ": "/homework_off",
        })
        action, _, argument = aliases.get(text, text).partition(" ")
        if action.startswith("/"):
            action = action.split("@", 1)[0].lower()
        elif self.awaiting_solve:
            action, argument = "/solve", text
        elif self.awaiting_query:
            action, argument = "/find", text

        self.awaiting_query = False
        self.awaiting_solve = False
        if action in {"/connect", "/login"}:
            await self.request_connect()
            return
        if action == "/cancel_login":
            if self.connect_task and not self.connect_task.done():
                self.connect_task.cancel()
                await asyncio.gather(self.connect_task, return_exceptions=True)
                self.status.reconnecting = False
                self.status.wake.set()
                await self.send("Вход отменён. Чтобы получить новую ссылку, отправь /connect.")
            else:
                await self.send("Сейчас нет активного входа. Для новой ссылки отправь /connect.")
            return
        if action == "/mesh_code" or (self.login_code is not None and re.fullmatch(r"[0-9]{6}", text)):
            if self.login_code is None or self.login_code.done():
                await self.send("Бот сейчас не ожидает SMS-код. Для нового входа отправь /connect.")
            else:
                code = argument.strip() if action == "/mesh_code" else text
                if re.fullmatch(r"[0-9]{6}", code):
                    self.login_code.set_result(code)
                else:
                    await self.send("Введи шесть цифр после /mesh_code.")
            return
        if action == "/schedule":
            if self.status.expired or self.status.reconnecting:
                await self.send(RECONNECT_MESSAGE if self.status.expired else "Ожидаю подтверждение входа в МЭШ.")
            elif self.schedule_handler is not None:
                await self.schedule_handler()
            else:
                await self.send("Расписание пока недоступно.")
            return
        if action in {"/start", "/menu", "/help"}:
            await self.send("Главное меню", MENU)
            return
        if action == "/homework":
            await self.send("Домашние задания", HOMEWORK_MENU)
            return
        if action in {"/settings", "/grades_on", "/grades_off", "/homework_on", "/homework_off"}:
            await self.settings(action)
            return
        if action == "/solve":
            question = argument.strip()
            if not photo_id and question.startswith(("https://", "http://")):
                await self.request_link_solution(question, activate=True)
            else:
                await self.request_solution(question, photo_id)
            return
        if not photo_id and cdz_link_identity(text):
            await self.request_link_solution(text, activate=False)
            return
        if photo_id:
            await self.send("Чтобы решить вопрос с фото, нажми «Решить с ИИ» или добавь подпись /solve.")
            return
        if action == "/refresh":
            await self.send(self.status.request_refresh(asyncio.get_running_loop().time()))
            return

        scope = self.status.scope
        snapshot = self.store.previous(scope) if scope is not None else None
        if action == "/status":
            checked_at = snapshot.checked_at if snapshot is not None else None
            checked = time_label(checked_at) if checked_at else "ещё нет данных"
            status = "Идёт проверка МЭШ." if self.status.checking else self.status.result
            await self.send(
                f"ℹ️ {status}\nПоследняя успешная проверка · {checked}"
                f"\nИнтервал · {self.interval} сек."
            )
            return
        if action == "/find" and not argument.strip():
            self.awaiting_query = True
            await self.send("Напиши предмет или слова из задания, например «алгебра» или «номер 24».")
            return

        known = {"/today", "/tomorrow", "/week", "/overdue", "/find", "/cdz", "/grades", "/averages", "/stats"}
        if action not in known:
            await self.send("Выбери действие в меню. Искать по ДЗ можно кнопкой «Найти ДЗ».", MENU)
            return
        if snapshot is None:
            await self.send("Данных ещё нет. Состояние проверки можно посмотреть кнопкой «Статус».")
            return

        today = datetime.now(MSK).date()
        if action == "/stats":
            await self.week_stats(snapshot, scope, today)
            return
        markup = None
        if action == "/find":
            message = find_homework(snapshot, argument)
        elif action == "/cdz":
            message, markup = digital_homework(snapshot, today, argument.strip(), self.solver is not None)
            if markup and self.solver is not None:
                message += (
                    "\n\n«Решить из дневника» пришлёт ответ в чат. "
                    "«Проверить запуск» покажет, отдаёт ли МЭШ ссылку на попытку. "
                    "«Решить и сдать» запускает попытку, отправляет ответы и завершает поддерживаемый тест."
                )
        elif action == "/grades":
            message = recent_grades(snapshot)
        elif action == "/averages":
            message = subject_averages(snapshot, today)
        else:
            message = homework_for(snapshot, action, today)
        if snapshot.checked_at:
            message += f"\n\nДанные на {time_label(snapshot.checked_at)}"
        await self.send(message, markup or None)

    async def listen(self):
        try:
            await self.telegram.call(
                "setMyCommands",
                scope={"type": "chat", "chat_id": self.chat},
                commands=[{"command": "start", "description": "Открыть меню"}] + [
                    {"command": command, "description": label} for command, label in COMMANDS
                ],
            )
        except TelegramError as error:
            LOG.warning("Не удалось зарегистрировать команды Telegram (%s).", error.status)

        offset = 0
        delay = 2
        while True:
            try:
                updates = await self.telegram.call(
                    "getUpdates", offset=offset, timeout=20, allowed_updates=["message", "callback_query"],
                )
            except TelegramError as error:
                if error.status in {401, 404, 409}:
                    LOG.error("Telegram не принимает команды (%s). Проверь токен, webhook и запущенные копии.", error.status)
                else:
                    LOG.warning("Не удалось получить команды Telegram (%s).", error.status)
                await asyncio.sleep(max(delay, error.retry_after))
                delay = min(delay * 2, 60)
                continue

            delay = 2
            for update in updates:
                offset = update["update_id"] + 1
                if callback := update.get("callback_query"):
                    await self.handle_callback(callback)
                    continue
                message = update.get("message", {})
                chat = message.get("chat", {})
                user = message.get("from", {})
                text = (message.get("text") or message.get("caption") or "").strip()
                photos = message.get("photo", [])
                photo_id = photos[-1].get("file_id") if photos else None
                if (
                    chat.get("type") == "private" and chat.get("id") == self.chat
                    and user.get("id") == self.chat and not user.get("is_bot") and (text or photo_id)
                ):
                    try:
                        await self.handle(text, photo_id)
                    except TelegramError as error:
                        LOG.warning("Ответ Telegram не отправлен (%s).", error.status)

    async def handle_callback(self, callback: dict):
        chat = callback.get("message", {}).get("chat", {})
        user = callback.get("from", {})
        action = callback.get("data") or ""
        action_match = re.fullmatch(
            r"(?:solve_hw:[0-9]{1,24}|(?:submit|probe|draft)_hw:[0-9]{1,24}:[0-3]|solve_link:[A-Za-z0-9_-]{11})",
            action,
        )
        if (
            chat.get("type") != "private" or chat.get("id") != self.chat
            or user.get("id") != self.chat or user.get("is_bot")
            or not action_match
        ):
            return
        try:
            await self.telegram.call("answerCallbackQuery", callback_query_id=callback["id"])
        except TelegramError as error:
            LOG.warning("Не удалось подтвердить кнопку Telegram (%s).", error.status)
        try:
            parts = action.split(":")
            if parts[0] == "submit_hw":
                await self.request_native_submission(parts[1], int(parts[2]))
            elif parts[0] == "probe_hw":
                await self.request_native_submission(parts[1], int(parts[2]), probe=True)
            elif parts[0] == "draft_hw":
                await self.request_native_submission(parts[1], int(parts[2]), draft_only=True)
            elif parts[0] == "solve_link":
                pending = self.pending_links.pop(parts[1], None)
                if pending and asyncio.get_running_loop().time() < pending[0]:
                    _, key, index, link, draft_only = pending
                    await self.request_native_submission(key, index, draft_only=draft_only, pasted_url=link)
                else:
                    await self.send("Ссылка для этой кнопки устарела. Пришли её снова.")
            else:
                await self.request_homework_solution(parts[1])
        except TelegramError as error:
            LOG.warning("Ответ на кнопку Telegram не отправлен (%s).", error.status)
