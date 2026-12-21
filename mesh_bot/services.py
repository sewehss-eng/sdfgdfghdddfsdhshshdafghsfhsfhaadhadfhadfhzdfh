import asyncio
import base64
import binascii
import hashlib
import json
import logging
import math
import os
import re
import secrets
import tempfile
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from time import time
from urllib.parse import urlsplit

import aiohttp
from mosdiary import MOSDiaryClient
from mosdiary.exceptions import APIException, APIHTTPException, MOSDiaryBaseException, TokenExpired

from .core import MSK, Grade, Homework, Snapshot, grade_changes
from .digital import diary_image_url, homework_images, material_links

LOG = logging.getLogger(__name__)


class SetupError(Exception):
    pass


class TelegramError(Exception):
    def __init__(self, status: int, retry_after: int = 0):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"Telegram вернул HTTP {status}")


def local_settings(path: Path = Path(".env")) -> dict[str, str]:
    settings = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            if separator and not key.lstrip().startswith("#"):
                settings[key.strip()] = value.strip().strip("\"'")
    return settings | dict(os.environ)


def positive_id(settings: dict, key: str, required: bool = False) -> int | None:
    raw = settings.get(key, "")
    if not raw and not required:
        return None
    if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
        raise SetupError(f"Укажи положительное число в {key}")
    return int(raw)


def telegram_token(settings: dict) -> str:
    token = settings.get("TELEGRAM_BOT_TOKEN", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SetupError("Укажи TELEGRAM_BOT_TOKEN в файле .env")
    return token


def save_session(path: Path, access: str, refresh: str):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        pending = Path(stream.name)
        try:
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o600)
            json.dump({"aupd_token": access, "aupd_refresh_token": refresh}, stream)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def access_expires_at(token: str | None) -> float | None:
    # The expiry claim is used only to schedule renewal. МЭШ validates the token.
    if not token or len(token) > 16000:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
        value = claims.get("exp") if isinstance(claims, dict) else None
        if type(value) in (int, float) and math.isfinite(value):
            return float(value)
    except (ValueError, binascii.Error, OverflowError):
        pass
    return None


class MeshSession:
    def __init__(self, diary: MOSDiaryClient, path: Path):
        self.diary = diary
        self.path = path
        self.next_early_refresh = 0.0

    async def renew(self):
        access, refresh = await self.diary.refresh_session()
        try:
            save_session(self.path, access, refresh)
        except OSError:
            raise SetupError("Не удалось сохранить обновлённую сессию МЭШ. Проверь доступ к папке data.") from None
        self.next_early_refresh = asyncio.get_running_loop().time() + 60

    async def renew_if_due(self):
        now = asyncio.get_running_loop().time()
        expiry = access_expires_at(self.diary.aupd_token)
        if now < self.next_early_refresh or expiry is None or expiry - time() > 180:
            return
        try:
            await self.renew()
        except TokenExpired:
            raise
        except MOSDiaryBaseException as error:
            self.next_early_refresh = now + 60
            LOG.warning("Раннее продление сессии МЭШ недоступно (%s).", type(error).__name__)


async def select_student(diary: MOSDiaryClient, student_id: int | None) -> tuple[int, int | None]:
    family = await diary.get_family_info()
    choices = {child.id: child.first_name for child in family.children}
    if family.profile.role == "student":
        choices[family.profile.id] = family.profile.first_name
    if student_id in choices:
        diary.id = student_id
    elif student_id is None and len(choices) == 1:
        diary.id = next(iter(choices))
    else:
        options = ", ".join(f"{key} ({name})" for key, name in choices.items())
        if not options:
            raise SetupError("МЭШ не вернула доступный профиль ученика")
        raise SetupError(f"Укажи MESH_STUDENT_ID в .env. Доступные профили — {options}")
    account_id = family.profile.user_id if family.profile.role == "student" and diary.id == family.profile.id else None
    return diary.id, account_id


class HomeworkText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.images: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "li"}:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("• ")
        if tag == "a":
            self.links.extend(value for key, value in attrs if key == "href" and value)
        if tag == "img":
            self.images.extend(value for key, value in attrs if key == "src" and value)

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def homework_text(text: str, images: list[str] | None = None) -> tuple[str, list[str]]:
    if not re.search(r"<[a-zA-Z/!]", text):
        return text.strip(), []
    parser = HomeworkText()
    parser.feed(text)
    parser.close()
    if images is not None:
        images.extend(parser.images)
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip(), parser.links


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def mesh_snapshot(subjects, tasks) -> Snapshot:
    snapshot = Snapshot()
    for subject in subjects:
        for period in subject.periods:
            key = f"{subject.subject_name}|{period.start_date}|{period.end_date}"
            if period.count and period.value.is_finite() and period.value > 0:
                snapshot.averages[key] = str(period.value)
            for mark in period.marks:
                if mark.is_point:
                    continue
                snapshot.grades[str(mark.id)] = Grade(
                    subject.subject_name, key, mark.date.isoformat(),
                    mark.value, mark.weight, mark.control_form_name,
                    mark.comment or "", iso(mark.created_at), iso(mark.updated_at),
                )

    for task in tasks:
        embedded: list[str] = []
        text, links = homework_text(task.homework or task.description, embedded)
        material_data = json.dumps(
            [task.materials, task.attachments], sort_keys=True, ensure_ascii=False
        )
        snapshot.homework[str(task.id)] = Homework(
            subject=task.subject_name,
            due=task.date_prepared_for.isoformat(),
            text=text,
            digital=len(task.materials),
            attachments=len(task.attachments),
            created=iso(task.created_at),
            updated=iso(task.updated_at),
            materials_signature=hashlib.sha256(material_data.encode()).hexdigest(),
            done=task.is_done,
            digital_materials=material_links(task.materials, text, links),
            images=homework_images(embedded, task.attachments),
            entry_id=task.homework_entry_id,
            student_entry_id=task.homework_entry_student_id,
        )
    return snapshot


async def snapshot_from_mesh(diary: MOSDiaryClient, previous: Snapshot | None) -> Snapshot:
    today = datetime.now(MSK).date()
    subjects, tasks = await asyncio.gather(
        diary.get_marks(),
        diary.get_homework(today - timedelta(days=14), today + timedelta(days=30)),
        return_exceptions=True,
    )
    for result in (subjects, tasks):
        if isinstance(result, TokenExpired):
            raise result
    for result in (subjects, tasks):
        if isinstance(result, BaseException):
            raise result
    current = mesh_snapshot(subjects, tasks)
    current.checked_at = datetime.now(MSK).isoformat()
    if previous is None:
        return current

    # The summary can omit timestamps. Look up only affected lesson dates.
    dates = {
        item.date
        for _, item, old in grade_changes(previous, current)
        if not (item.updated if old else item.created)
    }
    for value in sorted(dates, reverse=True):
        day = datetime.fromisoformat(value).date()
        try:
            marks = await diary.get_date_marks(day, day)
        except APIHTTPException as error:
            if error.status_code == 429:
                raise
            LOG.warning("Подробности оценок недоступны (%s)", error.status_code)
            break
        except APIException as error:
            LOG.warning("Подробности оценок недоступны (%s)", type(error).__name__)
            break
        for mark in marks:
            key = str(mark.id)
            item = current.grades.get(key)
            if item is not None:
                current.grades[key] = replace(
                    item, created=item.created or iso(mark.created_at),
                    updated=item.updated or iso(mark.updated_at),
                )
    for key, item in current.grades.items():
        old = previous.grades.get(key)
        if old is not None and not item.created and old.created:
            current.grades[key] = replace(item, created=old.created)
    return current


def tomorrow_briefing(day: date, schedule, homework: list[Homework]) -> tuple[str, str]:
    weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
    title = f"📅 Завтра, {weekdays[day.weekday()]}, {day:%d.%m}"
    lessons = []
    for lesson_day in schedule:
        if lesson_day.date == day:
            lessons.extend(lesson_day.lessons)
    def local_start(lesson):
        stamp = lesson.begin_time
        return stamp.astimezone(MSK) if stamp.tzinfo else stamp.replace(tzinfo=MSK)

    lessons.sort(key=local_start)
    subjects = [lesson.subject_name or lesson.group_name or lesson.lesson_name or "Занятие" for lesson in lessons]
    schedule_lines = [f"{local_start(lesson):%H:%M} {subject}" for lesson, subject in zip(lessons, subjects)] or ["Уроков нет"]
    order = {subject.casefold(): index for index, subject in reversed(list(enumerate(subjects)))}
    homework = sorted(homework, key=lambda task: (order.get(task.subject.casefold(), len(subjects)), task.subject))
    plain_lines = []
    html_lines = []
    for task in homework:
        parts = [" ".join(task.text.split())] if task.text else []
        if task.digital_materials:
            parts.append(f"ЦДЗ {len(task.digital_materials)}")
        if task.attachments and not task.text:
            parts.append(f"Вложений {task.attachments}")
        if task.digital and not parts:
            parts.append(f"Материалов {task.digital}")
        description = " · ".join(parts) or "Смотри дневник"
        subject = ("✅ " if task.done else "") + task.subject
        plain_lines.append(f"{subject}: {description}")
        html_lines.append(f"<b>{escape(subject)}</b>: {escape(description)}")
    if not plain_lines:
        plain_lines = html_lines = ["Домашних заданий нет"]
    schedule_text = "\n".join(schedule_lines)
    plain = f"{title}\n{schedule_text}\n\n📚 Домашка\n" + "\n".join(plain_lines)
    quote = "<blockquote expandable>" if len(html_lines) > 2 else "<blockquote>"
    formatted = (f"<b>{escape(title)}</b>\n<blockquote>{escape(schedule_text)}</blockquote>\n"
                 f"<b>📚 Домашка</b>\n{quote}" + "\n".join(html_lines) + "</blockquote>")
    return plain, formatted


async def fetch_diary_image(
    session: aiohttp.ClientSession, value: str, access: str | None,
) -> bytes | None:
    url = diary_image_url(value)
    if url is None:
        return None
    headers = {"Accept": "image/*"}
    cookies = {}
    if access and urlsplit(url).hostname == "school.mos.ru":
        headers["Authorization"] = f"Bearer {access}"
        cookies["aupd_token"] = access
    limit = 3 * 1024 * 1024
    try:
        async with session.get(
            url, headers=headers, cookies=cookies, allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=7),
        ) as response:
            if response.status != 200 or (response.content_length or 0) > limit:
                return None
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > limit:
                    return None
            return bytes(data)
    except (aiohttp.ClientError, TimeoutError):
        return None


class Telegram:
    def __init__(self, session: aiohttp.ClientSession, token: str):
        self.session = session
        self.bot_id = token.split(":", 1)[0]
        self.url = f"https://api.telegram.org/bot{token}"
        self.send_lock = asyncio.Lock()
        self.next_send = 0.0

    async def call(self, method: str, *, form: aiohttp.FormData | None = None, **payload):
        body = {"data": form} if form is not None else {"json": payload}
        try:
            async with self.session.post(
                f"{self.url}/{method}", allow_redirects=False, **body,
            ) as response:
                result = await response.json(content_type=None)
                if not isinstance(result, dict):
                    raise TelegramError(response.status)
                if response.status >= 300 or not result.get("ok"):
                    raise TelegramError(
                        result.get("error_code", response.status),
                        result.get("parameters", {}).get("retry_after", 0),
                    )
                return result["result"]
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise TelegramError(0) from None

    @asynccontextmanager
    async def paced_send(self):
        clock = asyncio.get_running_loop().time
        async with self.send_lock:
            await asyncio.sleep(max(0, self.next_send - clock()))
            try:
                yield
            except TelegramError as error:
                if error.retry_after:
                    self.next_send = clock() + error.retry_after + 1
                raise
            else:
                self.next_send = clock() + 1

    async def send(self, chat: int, message: str, reply_markup: dict | None = None):
        markup = {"reply_markup": reply_markup} if reply_markup is not None else {}
        async with self.paced_send():
            await self.call(
                "sendMessage", chat_id=chat, text=message,
                link_preview_options={"is_disabled": True}, **markup,
            )

    async def send_html(self, chat: int, message: str):
        async with self.paced_send():
            await self.call("sendMessage", chat_id=chat, text=message, parse_mode="HTML",
                            link_preview_options={"is_disabled": True})

    async def send_photo(self, chat: int, png: bytes):
        payload = aiohttp.FormData()
        payload.add_field("chat_id", str(chat))
        payload.add_field("photo", png, filename="week.png", content_type="image/png")
        async with self.paced_send():
            await self.call("sendPhoto", form=payload)

    async def download_photo(self, file_id: str) -> bytes:
        maximum = 5 * 1024 * 1024
        meta = await self.call("getFile", file_id=file_id)
        path = meta.get("file_path", "")
        if not re.fullmatch(r"photos/[A-Za-z0-9._-]+", path):
            raise TelegramError(400)
        if (meta.get("file_size") or 0) > maximum:
            raise TelegramError(413)
        token = self.url.rsplit("/bot", 1)[1]
        url = f"https://api.telegram.org/file/bot{token}/{path}"
        try:
            async with self.session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    raise TelegramError(response.status)
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > maximum:
                        raise TelegramError(413)
                return bytes(data)
        except (aiohttp.ClientError, TimeoutError):
            raise TelegramError(0) from None

    async def pair(self) -> int:
        code = secrets.token_hex(8)
        print(f"Открой личный чат со своим ботом и отправь /start {code}", flush=True)
        print("Код действует 3 минуты.", flush=True)
        offset = 0
        async with asyncio.timeout(180):
            while True:
                updates = await self.call(
                    "getUpdates", offset=offset, timeout=20, allowed_updates=["message"]
                )
                for update in updates:
                    offset = update["update_id"] + 1
                    message = update.get("message", {})
                    chat = message.get("chat", {})
                    if chat.get("type") == "private" and message.get("text") == f"/start {code}":
                        await self.send(
                            chat["id"],
                            "Чат подтверждён. Запусти бота по инструкции, затем отправь /start.",
                        )
                        return chat["id"]
