from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .core import AverageCheckpoint, Snapshot, moscow_time, number

FONT_DIR = Path(__file__).with_name("assets")
HUNDREDTH = Decimal("0.01")


@dataclass(frozen=True)
class Change:
    subject: str
    before: Decimal
    after: Decimal

    @property
    def delta(self) -> Decimal:
        return self.after - self.before

    def signed(self) -> str:
        return ("+" if self.delta > 0 else "−") + number(abs(self.delta))


@dataclass(frozen=True)
class WeeklyReport:
    start: date
    end: date
    days: list[int]
    grades: Counter
    subjects: Counter
    changes: list[Change]
    method: str
    uses_lesson_dates: bool

    @property
    def totals(self) -> int:
        return sum(self.days)

    @property
    def rising(self) -> list[Change]:
        return [change for change in self.changes if change.delta > 0]

    @property
    def falling(self) -> list[Change]:
        return [change for change in self.changes if change.delta < 0]

    def period(self) -> str:
        return f"{self.start:%d.%m} — {self.end:%d.%m.%Y}"


def grade_day(grade) -> date:
    return moscow_time(grade.created).date() if grade.created else date.fromisoformat(grade.date)


def period_subject(key: str, today: date) -> str | None:
    parts = key.rsplit("|", 2)
    if len(parts) == 3 and parts[1] <= today.isoformat() <= parts[2]:
        return parts[0]
    return None


def weighted_comparison(snapshot: Snapshot, start: date, today: date):
    marks = defaultdict(list)
    for grade in snapshot.grades.values():
        day = grade_day(grade)
        if day <= today:
            marks[grade.period].append((day, grade.value, grade.weight))
    for key, items in marks.items():
        subject = period_subject(key, today)
        if not subject or any(value not in {"1", "2", "3", "4", "5"} or weight <= 0 for _, value, weight in items):
            continue
        earlier = [item for item in items if item[0] < start]
        if not earlier or len(earlier) == len(items):
            continue
        def weighted(collection):
            return Decimal(sum(int(value) * weight for _, value, weight in collection)) / sum(
                weight for _, _, weight in collection
            )
        yield subject, weighted(earlier), weighted(items)


def observed_comparison(baseline: AverageCheckpoint, snapshot: Snapshot, today: date):
    for key, old in baseline.averages.items():
        subject = period_subject(key, today)
        if subject and key in snapshot.averages:
            yield subject, Decimal(old), Decimal(snapshot.averages[key])


def weekly_report(snapshot: Snapshot, history: list[AverageCheckpoint], today: date) -> WeeklyReport:
    start = today - timedelta(days=6)
    days = [0] * 7
    values: Counter = Counter()
    subjects: Counter = Counter()
    uses_lesson_dates = False
    for grade in snapshot.grades.values():
        day = grade_day(grade)
        if start <= day <= today:
            days[(day - start).days] += 1
            values[grade.value] += 1
            subjects[grade.subject] += 1
            uses_lesson_dates |= grade.created is None

    history = sorted(history, key=lambda row: moscow_time(row.at))
    preceding = [row for row in history if moscow_time(row.at).date() == start - timedelta(days=1)]
    if preceding:
        baseline = preceding[-1]
        comparison = list(observed_comparison(baseline, snapshot, today))
        method = f"По данным МЭШ с {moscow_time(baseline.at):%d.%m %H:%M}"
    else:
        comparison = list(weighted_comparison(snapshot, start, today))
        method = "Расчёт по оценкам и их весам"
        if not comparison and snapshot.checked_at:
            dated = [row for row in history if moscow_time(row.at) < moscow_time(snapshot.checked_at)]
            if dated:
                baseline = dated[0]
                comparison = list(observed_comparison(baseline, snapshot, today))
                method = f"По доступной истории МЭШ с {moscow_time(baseline.at):%d.%m %H:%M}"
    if not comparison:
        method = "Для динамики пока мало данных"
    changes = [
        Change(subject, before.quantize(HUNDREDTH), after.quantize(HUNDREDTH))
        for subject, before, after in comparison
        if before.quantize(HUNDREDTH) != after.quantize(HUNDREDTH)
    ]
    changes.sort(key=lambda item: (-abs(item.delta), item.subject.casefold()))
    return WeeklyReport(start, today, days, values, subjects, changes, method, uses_lesson_dates)


def report_text(report: WeeklyReport) -> str:
    lines = [f"📊 Статистика за неделю · {report.period()}", f"Оценок · {report.totals}"]
    if report.grades:
        values = sorted(report.grades.items(), key=lambda pair: pair[0], reverse=True)
        lines.append(" · ".join(f"{value} × {count}" for value, count in values))
    if report.subjects:
        lines.extend(["", "Оценки по предметам"])
        lines.extend(f"{subject} · {count}" for subject, count in report.subjects.most_common())
    lines.extend(["", "Изменение среднего балла", report.method])
    for change in report.changes:
        arrow = "⬆️" if change.delta > 0 else "⬇️"
        lines.append(
            f"{arrow} {change.subject} · {number(change.before)} → "
            f"{number(change.after)} ({change.signed()})"
        )
    if not report.changes and report.method != "Для динамики пока мало данных":
        lines.append("По сравнимым предметам изменений нет.")
    if report.uses_lesson_dates:
        lines.extend(["", "Если время выставления отсутствует, используется дата урока."])
    return "\n".join(lines)


@lru_cache(maxsize=12)
def font(size: int, bold: bool = False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(str(FONT_DIR / name), size)


def compact(draw, value: str, width: int, face) -> str:
    if draw.textlength(value, font=face) <= width:
        return value
    while value and draw.textlength(value + "…", font=face) > width:
        value = value[:-1]
    return value + "…"


def report_png(report: WeeklyReport) -> bytes:
    width = 1000
    count = max(1, min(5, len(report.rising)), min(5, len(report.falling)))
    height = 698 + count * 52
    image = Image.new("RGB", (width, height), "#EDF2F8")
    draw = ImageDraw.Draw(image)

    def label(x, y, value, size=28, color="#18304B", bold=False):
        draw.text((x, y), value, fill=color, font=font(size, bold))

    def card(box, fill="#FFFFFF"):
        draw.rounded_rectangle(box, radius=24, fill=fill)

    card((32, 32, 968, 202), "#102943")
    label(64, 59, "Статистика за неделю", 46, "#FFFFFF", True)
    label(66, 131, report.period(), 29, "#C6D9EE")
    metrics = [
        ("Оценок", report.totals),
        ("Предметов", len(report.subjects)),
        ("Средний вырос", len(report.rising)),
    ]
    for index, (caption, value) in enumerate(metrics):
        x = 32 + index * 316
        card((x, 222, x + 304, 332))
        label(x + 24, 232, str(value), 43, "#102943", True)
        label(x + 24, 289, caption, 22, "#42617E")

    card((32, 350, 968, 580))
    label(60, 369, "Оценки по дням", 30, bold=True)
    maximum = max(max(report.days), 1)
    for index, count_on_day in enumerate(report.days):
        day = report.start + timedelta(days=index)
        x = 77 + index * 127
        bar = 8 if not count_on_day else 12 + int(84 * count_on_day / maximum)
        draw.rounded_rectangle((x, 526 - bar, x + 64, 526), radius=8, fill="#3576D5" if count_on_day else "#D9E5F4")
        label(x + 18, 497 - bar, str(count_on_day), 20, bold=True)
        label(x + 1, 536, f"{day:%d.%m}", 21, "#42617E")

    card((32, 599, 968, height - 31))
    label(62, 617, "Средний вырос", 28, "#126647", True)
    label(518, 617, "Средний снизился", 28, "#A23638", True)
    for x, changes, color in [(62, report.rising, "#126647"), (518, report.falling, "#A23638")]:
        if not changes:
            label(x, 661, "—", 24, "#42617E")
        for index, change in enumerate(changes[:5]):
            y = 663 + index * 52
            name = compact(draw, change.subject, 310, font(22))
            label(x, y, name, 22)
            label(x + 326, y, change.signed(), 22, color, True)

    caption = compact(draw, report.method, 850, font(18))
    label(62, height - 61, caption, 18, "#42617E")
    result = BytesIO()
    image.save(result, "PNG", compress_level=3)
    return result.getvalue()
