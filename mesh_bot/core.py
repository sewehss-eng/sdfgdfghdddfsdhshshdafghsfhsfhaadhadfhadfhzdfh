import json
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from .digital import DIARY_URL, DigitalMaterial

MSK = ZoneInfo("Europe/Moscow")


def moscow_time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=MSK)
    return timestamp.astimezone(MSK)


def time_label(value: str | None) -> str:
    if not value:
        return "МЭШ не передала время"
    return moscow_time(value).strftime("%d.%m.%Y %H:%M:%S МСК")


def date_label(value: str) -> str:
    return datetime.fromisoformat(value).strftime("%d.%m.%Y")


@dataclass(frozen=True)
class Grade:
    subject: str
    period: str
    date: str
    value: str
    weight: int
    work: str = ""
    comment: str = ""
    created: str | None = None
    updated: str | None = None

    def content(self) -> tuple:
        return self.value, self.weight, self.work, self.comment, self.date


@dataclass(frozen=True)
class Homework:
    subject: str
    due: str
    text: str
    digital: int = 0
    attachments: int = 0
    created: str | None = None
    updated: str | None = None
    materials_signature: str = ""
    done: bool = False
    digital_materials: list[DigitalMaterial] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    entry_id: int | None = None
    student_entry_id: int | None = None

    def content(self) -> tuple:
        return self.due, self.text, self.materials_signature


@dataclass
class Snapshot:
    grades: dict[str, Grade] = field(default_factory=dict)
    homework: dict[str, Homework] = field(default_factory=dict)
    averages: dict[str, str] = field(default_factory=dict)
    checked_at: str | None = None

    @classmethod
    def load(cls, data: str):
        raw = json.loads(data)
        return cls(
            grades={key: Grade(**item) for key, item in raw["grades"].items()},
            homework={
                key: Homework(**{
                    **item,
                    "digital_materials": [
                        DigitalMaterial(**entry) for entry in item.get("digital_materials", [])
                    ],
                })
                for key, item in raw["homework"].items()
            },
            averages=raw["averages"],
            checked_at=raw.get("checked_at"),
        )


@dataclass(frozen=True)
class Preferences:
    grades: bool = True
    homework: bool = True


@dataclass(frozen=True)
class AverageCheckpoint:
    at: str
    averages: dict[str, str]


def grade_changes(previous: Snapshot, current: Snapshot):
    for key, item in current.grades.items():
        old = previous.grades.get(key)
        if old is None or old.content() != item.content():
            yield key, item, old


def number(value: Decimal) -> str:
    return f"{value:.2f}".replace(".", ",")


def average_label(before: str | None, after: str | None) -> str:
    if after is None:
        return "Средний балл за период недоступен"
    new = Decimal(after).quantize(Decimal("0.01"))
    if before is None:
        return f"Средний балл за период {number(new)}"
    old = Decimal(before).quantize(Decimal("0.01"))
    delta = new - old
    if not delta:
        return f"➡️ Средний балл за период {number(new)}"
    arrow = "⬆️" if delta > 0 else "⬇️"
    sign = "+" if delta > 0 else "−"
    return f"{arrow} Средний балл за период {number(old)} → {number(new)} ({sign}{number(abs(delta))})"


def notifications(
    previous: Snapshot, current: Snapshot, preferences: Preferences = Preferences()
) -> list[str]:
    messages = []
    changes = list(grade_changes(previous, current)) if preferences.grades else []
    per_period = Counter(item.period for _, item, _ in changes)
    for _, item, old in changes:
        title = "Изменилась оценка" if old else "Новая оценка"
        value = f"{old.value} → {item.value}" if old and old.value != item.value else item.value
        when = time_label(item.updated if old else item.created)
        average = average_label(previous.averages.get(item.period), current.averages.get(item.period))
        lines = [
            f"📝 {title} · {item.subject}",
            f"Оценка {value} · вес {item.weight}",
        ]
        if item.work:
            lines.append(f"Работа · {item.work}")
        lines.extend([
            f"Дата в журнале · {date_label(item.date)}",
            f"{'Изменена' if old else 'Выставлена'} · {when}",
            average,
        ])
        if per_period[item.period] > 1:
            lines.append("Изменение среднего за всю проверку")
        if item.comment:
            lines.append(f"Комментарий · {item.comment}")
        messages.append("\n".join(lines))

    if not preferences.homework:
        return messages
    for key, item in current.homework.items():
        old = previous.homework.get(key)
        if old and old.content() == item.content():
            continue
        title = "Изменилось ДЗ" if old else "Новое ДЗ"
        when = time_label(item.updated if old else item.created)
        lines = [
            f"📚 {title} · {item.subject}",
            f"К {date_label(item.due)}",
            f"{'Изменено' if old else 'Добавлено'} · {when}",
        ]
        if item.text:
            lines.extend(["", item.text])
        if item.digital_materials:
            lines.extend(["", f"ЦДЗ · {len(item.digital_materials)} · список /cdz"])
            if direct := next((entry.url for entry in item.digital_materials if entry.url), None):
                lines.append(direct)
        if item.digital or item.attachments or not item.text:
            lines.extend([
                "",
                f"Материалы: {item.digital} · Вложения: {item.attachments}",
                DIARY_URL,
            ])
        messages.append("\n".join(lines))
    return messages


def telegram_chunks(message: str):
    # Keep every part within the limit even when emoji occupy two UTF-16 units.
    while len(message.encode("utf-16-le")) // 2 > 4096:
        cut = 2000
        newline = message.rfind("\n", 0, cut)
        if newline > cut // 2:
            cut = newline + 1
        yield message[:cut]
        message = message[cut:]
    if message:
        yield message


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS snapshots (
                scope TEXT PRIMARY KEY,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY,
                scope TEXT NOT NULL,
                message TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS preferences (
                scope TEXT PRIMARY KEY,
                grades INTEGER NOT NULL,
                homework INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS average_history (
                scope TEXT NOT NULL,
                day TEXT NOT NULL,
                first_at TEXT NOT NULL,
                first_averages TEXT NOT NULL,
                last_at TEXT NOT NULL,
                last_averages TEXT NOT NULL,
                PRIMARY KEY (scope, day)
            );
            CREATE TABLE IF NOT EXISTS cdz_runs (
                scope TEXT NOT NULL,
                assignment TEXT NOT NULL,
                state TEXT NOT NULL,
                attempt INTEGER,
                PRIMARY KEY (scope, assignment)
            );
            CREATE TABLE IF NOT EXISTS cdz_drafts (
                scope TEXT NOT NULL,
                assignment TEXT NOT NULL,
                draft TEXT NOT NULL,
                PRIMARY KEY (scope, assignment)
            );
            CREATE TABLE IF NOT EXISTS daily_briefings (
                scope TEXT PRIMARY KEY,
                day TEXT NOT NULL
            );
        """)

    def previous(self, scope: str) -> Snapshot | None:
        row = self.db.execute("SELECT data FROM snapshots WHERE scope = ?", (scope,)).fetchone()
        return Snapshot.load(row[0]) if row else None

    def daily_briefing_sent(self, scope: str, day: str) -> bool:
        return self.db.execute("SELECT 1 FROM daily_briefings WHERE scope = ? AND day = ?", (scope, day)).fetchone() is not None

    def mark_daily_briefing(self, scope: str, day: str):
        with self.db:
            self.db.execute("INSERT INTO daily_briefings(scope, day) VALUES (?, ?) "
                            "ON CONFLICT(scope) DO UPDATE SET day = excluded.day", (scope, day))

    def preferences(self, scope: str) -> Preferences:
        row = self.db.execute(
            "SELECT grades, homework FROM preferences WHERE scope = ?", (scope,)
        ).fetchone()
        return Preferences(bool(row[0]), bool(row[1])) if row else Preferences()

    def set_preferences(self, scope: str, preferences: Preferences):
        with self.db:
            self.db.execute(
                "INSERT INTO preferences(scope, grades, homework) VALUES (?, ?, ?) "
                "ON CONFLICT(scope) DO UPDATE SET grades = excluded.grades, homework = excluded.homework",
                (scope, preferences.grades, preferences.homework),
            )

    def average_history(self, scope: str, start: str, end: str) -> list[AverageCheckpoint]:
        rows = self.db.execute(
            "SELECT first_at, first_averages, last_at, last_averages FROM average_history "
            "WHERE scope = ? AND day BETWEEN ? AND ? ORDER BY day",
            (scope, start, end),
        )
        return [
            AverageCheckpoint(stamp, json.loads(values))
            for first_at, first_values, last_at, last_values in rows
            for stamp, values in ((first_at, first_values), (last_at, last_values))
        ]

    def claim_cdz(self, scope: str, assignment: str) -> bool:
        with self.db:
            result = self.db.execute(
                "INSERT OR IGNORE INTO cdz_runs(scope, assignment, state) VALUES (?, ?, 'started')",
                (scope, assignment),
            )
        return result.rowcount == 1

    def update_cdz(self, scope: str, assignment: str, state: str, attempt: int | None = None):
        with self.db:
            self.db.execute(
                "UPDATE cdz_runs SET state = ?, attempt = COALESCE(?, attempt) WHERE scope = ? AND assignment = ?",
                (state, attempt, scope, assignment),
            )

    def get_cdz(self, scope: str, assignment: str):
        return self.db.execute(
            "SELECT state, attempt FROM cdz_runs WHERE scope = ? AND assignment = ?",
            (scope, assignment),
        ).fetchone()

    def save_cdz_draft(self, scope: str, assignment: str, draft: dict):
        with self.db:
            self.db.execute(
                "INSERT INTO cdz_drafts VALUES (?, ?, ?) "
                "ON CONFLICT(scope, assignment) DO UPDATE SET draft = excluded.draft",
                (scope, assignment, json.dumps(draft, ensure_ascii=False)),
            )
            self.db.execute(
                "UPDATE cdz_runs SET state = 'drafted' WHERE scope = ? AND assignment = ?",
                (scope, assignment),
            )

    def get_cdz_draft(self, scope: str, assignment: str) -> dict | None:
        row = self.db.execute(
            "SELECT draft FROM cdz_drafts WHERE scope = ? AND assignment = ?", (scope, assignment),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def record(self, scope: str, current: Snapshot, preferences_scope: str | None = None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.previous(scope)
            if previous is not None:
                preferences = self.preferences(preferences_scope or scope)
                self.db.executemany(
                    "INSERT INTO outbox(scope, message) VALUES (?, ?)",
                    (
                        (scope, part)
                        for message in notifications(previous, current, preferences)
                        for part in telegram_chunks(message)
                    ),
                )
            self.db.execute(
                "INSERT INTO snapshots(scope, data) VALUES (?, ?) "
                "ON CONFLICT(scope) DO UPDATE SET data = excluded.data",
                (scope, json.dumps(asdict(current), ensure_ascii=False)),
            )
            if current.checked_at:
                date = moscow_time(current.checked_at).date()
                averages = json.dumps(current.averages, ensure_ascii=False)
                self.db.execute(
                    "INSERT INTO average_history VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(scope, day) DO UPDATE SET "
                    "last_at = excluded.last_at, last_averages = excluded.last_averages",
                    (scope, date.isoformat(), current.checked_at, averages,
                     current.checked_at, averages),
                )
                self.db.execute(
                    "DELETE FROM average_history WHERE scope = ? AND day < ?",
                    (scope, (date - timedelta(days=35)).isoformat()),
                )

    async def deliver(self, scope: str, send):
        pending = self.db.execute(
            "SELECT id, message FROM outbox WHERE scope = ? ORDER BY id", (scope,)
        ).fetchall()
        for message_id, message in pending:
            await send(message)
            with self.db:
                self.db.execute("DELETE FROM outbox WHERE id = ?", (message_id,))

    def close(self):
        self.db.close()
