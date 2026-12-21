from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from mosdiary.types.homework import Homework as MeshHomework
from mosdiary.types.marks import SubjectMark

from mesh_bot.core import Grade, Homework, Snapshot, Store, notifications, telegram_chunks
from mesh_bot.services import mesh_snapshot, select_student, snapshot_from_mesh


BEFORE = Snapshot(averages={"algebra": "4.20", "history": "4.67"})
AFTER = Snapshot(
    grades={
        "1": Grade("Алгебра", "algebra", "2026-12-11", "5", 2, created="2026-12-11T11:32:07Z"),
        "2": Grade("История", "history", "2026-12-11", "3", 1),
    },
    homework={
        "10": Homework("Алгебра", "2026-12-15", "Задачи 24 и 25"),
    },
    averages={"algebra": "4.40", "history": "4.25"},
)


class NotificationTests(TestCase):
    def test_exact_time_and_average_directions(self):
        up, down, homework = notifications(BEFORE, AFTER)
        self.assertIn("14:32:07 МСК", up)
        self.assertIn("⬆️ Средний балл за период 4,20 → 4,40 (+0,20)", up)
        self.assertIn("⬇️ Средний балл за период 4,67 → 4,25 (−0,42)", down)
        self.assertIn("МЭШ не передала время", down)
        self.assertIn("К 15.12.2026", homework)

    def test_edits_and_batched_averages(self):
        grade = Grade("Алгебра", "algebra", "2026-12-11", "4", 2, updated="2026-12-11T20:01:00+03:00")
        current = Snapshot(
            grades={**AFTER.grades, "1": grade, "3": AFTER.grades["1"]},
            homework={"10": Homework("Алгебра", "2026-12-16", "Задачи 24 и 25")},
            averages=AFTER.averages,
        )
        edit, new, homework = notifications(AFTER, current)
        self.assertIn("Оценка 5 → 4", edit)
        self.assertIn("Изменена · 11.12.2026 20:01:00 МСК", edit)
        self.assertIn("➡️ Средний балл за период 4,40", edit)
        self.assertIn("Изменение среднего за всю проверку", new)
        self.assertIn("Изменилось ДЗ", homework)

    def test_long_telegram_message_is_reconstructible(self):
        message = "📚 " + "📘" * 8000
        parts = list(telegram_chunks(message))
        self.assertEqual("".join(parts), message)
        self.assertTrue(all(len(item.encode("utf-16-le")) // 2 <= 4096 for item in parts))

    def test_homework_uses_mapped_deadline_and_visible_text(self):
        task = MeshHomework.model_validate({
            "type": "oo", "description": "", "comments": [],
            "materials": [{"id": 123}], "homework": "<p>Решить № 24</p><p>Задача 25</p>",
            "homework_entry_student_id": 1, "attachments": [], "subject_id": 2,
            "group_id": 3, "date": "2026-12-16", "date_assigned_on": "2026-12-11",
            "subject_name": "Алгебра", "lesson_date_time": "2026-12-16T13:00:00+03:00",
            "is_done": False, "has_teacher_answer": None, "homework_id": 4,
            "homework_entry_id": 5, "homework_created_at": "2026-12-11T11:32:07Z",
            "homework_updated_at": "2026-12-11T11:32:07Z", "written_answer": None,
            "date_prepared_for": "2026-12-16",
        })
        current = mesh_snapshot([], [task])
        message, = notifications(Snapshot(), current)
        self.assertIn("К 16.12.2026", message)
        self.assertIn("Решить № 24\n\nЗадача 25", message)
        self.assertIn("Материалы: 1", message)


class MonitorTests(IsolatedAsyncioTestCase):
    async def test_store_keeps_failed_deliveries_across_restarts(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "state.db"
            with closing(Store(path)) as store:
                store.record("private", BEFORE)
                send = AsyncMock()
                await store.deliver("private", send)
                send.assert_not_awaited()
                store.record("private", AFTER)
                await store.deliver("another-user", send)
                send.assert_not_awaited()
                failing = AsyncMock(side_effect=[None, RuntimeError("offline")])
                with self.assertRaises(RuntimeError):
                    await store.deliver("private", failing)

            with closing(Store(path)) as store:
                store.record("private", AFTER)
                await store.deliver("private", send)
                self.assertEqual(send.await_count, 2)
                self.assertIn("История", send.await_args_list[0].args[0])
                self.assertIn("Новое ДЗ", send.await_args_list[1].args[0])

    async def test_parent_can_select_child(self):
        profile = SimpleNamespace(id=1, role="agent")
        child = SimpleNamespace(id=10, first_name="Аня")
        diary = SimpleNamespace(get_family_info=AsyncMock(
            return_value=SimpleNamespace(profile=profile, children=[child])
        ))
        self.assertEqual(await select_student(diary, None), (10, None))
        self.assertEqual(diary.id, 10)

    async def test_own_student_profile_provides_its_account_id(self):
        profile = SimpleNamespace(id=10, user_id=20, role="student", first_name="Аня")
        diary = SimpleNamespace(get_family_info=AsyncMock(
            return_value=SimpleNamespace(profile=profile, children=[])
        ))
        self.assertEqual(await select_student(diary, None), (10, 20))
        self.assertEqual(diary.id, 10)

    async def test_missing_summary_timestamp_comes_from_dated_marks(self):
        data = {
            "average": "4.4", "dynamic": "UP", "subject_name": "Алгебра",
            "average_by_all": "4.4", "year_mark": None,
            "periods": [{
                "start": "12.01", "title": "Период", "dynamic": "UP", "value": "4.4",
                "count": 1, "target": None, "fixed_value": None,
                "start_iso": "2026-12-01", "end_iso": "2027-02-28",
                "marks": [{
                    "id": 123, "value": "5", "comment": None, "weight": 2,
                    "point_date": None, "control_form_name": "Контрольная",
                    "comment_exists": False, "criteria": None, "has_files": False,
                    "date": "2026-12-11", "is_point": False, "is_exam": True,
                    "original_grade_system_type": "five", "values": None,
                    "created_at": None, "updated_at": None,
                }],
            }],
        }
        subject = SubjectMark.model_validate(data)
        summary = mesh_snapshot([subject], [])
        self.assertIsNone(summary.grades["123"].created)
        self.assertEqual(list(summary.averages.values()), ["4.4"])
        mark = SimpleNamespace(id=123, created_at=datetime.fromisoformat("2026-12-11T11:32:07Z"), updated_at=None)
        diary = SimpleNamespace(
            get_marks=AsyncMock(return_value=[subject]),
            get_homework=AsyncMock(return_value=[]),
            get_date_marks=AsyncMock(return_value=[mark]),
        )
        current = await snapshot_from_mesh(diary, Snapshot())
        self.assertIn("14:32:07 МСК", notifications(Snapshot(), current)[0])
        diary.get_date_marks.assert_awaited_once()
