import asyncio
import json
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from mesh_bot.__main__ import poll_mesh
from mesh_bot.core import Grade, Homework, Preferences, Snapshot, Store
from mesh_bot.menu import (
    SEARCH, TOMORROW, ChatMenu, MonitorStatus, find_homework, homework_for,
    recent_grades, subject_averages,
)

TODAY = date(2026, 12, 11)
PERIOD = "Алгебра|2026-12-01|2027-02-28"
SNAPSHOT = Snapshot(
    homework={
        "1": Homework("Алгебра", "2026-12-11", "Номер 24"),
        "2": Homework("Литература", "2026-12-12", "Читать «Мёртвые души»", done=True),
        "3": Homework("История", "2026-12-10", "Выучить даты"),
        "4": Homework("Русский", "2026-12-10", "Проверить текст", done=True),
        "5": Homework("Физика", "2026-12-18", "Прочитать параграф"),
    },
    grades={
        "1": Grade("Алгебра", PERIOD, "2026-12-07", "5", 2, created="2026-12-11T09:00:00Z"),
        "2": Grade("Алгебра", PERIOD, "2026-12-09", "4", 1, created="2026-12-09T15:00:00+03:00"),
    },
    averages={PERIOD: "4.67", "История|2026-09-01|2026-11-30": "4.3"},
    checked_at="2026-12-11T14:00:00+03:00",
)


class DiaryViewsTests(TestCase):
    def test_homework_lists_group_dates_and_filter_by_deadline(self):
        today = homework_for(SNAPSHOT, "/today", TODAY)
        self.assertIn("Номер 24", today)
        self.assertNotIn("Литература", today)

        tomorrow = homework_for(SNAPSHOT, "/tomorrow", TODAY)
        self.assertIn("✅ Литература", tomorrow)
        self.assertNotIn("Номер 24", tomorrow)

        week = homework_for(SNAPSHOT, "/week", TODAY)
        self.assertLess(week.index("11.12.2026"), week.index("12.12.2026"))
        self.assertNotIn("Физика", week)

        overdue = homework_for(SNAPSHOT, "/overdue", TODAY)
        self.assertIn("Выучить даты", overdue)
        self.assertNotIn("Проверить текст", overdue)
        self.assertNotIn("Номер 24", overdue)

    def test_search_matches_subject_and_text(self):
        self.assertIn("Литература", find_homework(SNAPSHOT, "ЛИТЕРАТУРА мертвые"))
        self.assertIn("ничего", find_homework(SNAPSHOT, "биология").lower())

    def test_averages_show_current_period_and_grades_sort_by_publication(self):
        grades = recent_grades(SNAPSHOT)
        self.assertLess(grades.index("5 (вес 2)"), grades.index("4 (вес 1)"))
        self.assertIn("12:00:00 МСК", grades)
        averages = subject_averages(SNAPSHOT, TODAY)
        self.assertIn("Алгебра · 4,67", averages)
        self.assertNotIn("История", averages)

    def test_previous_snapshot_without_new_fields_still_loads(self):
        stored = json.dumps({
            "grades": {},
            "homework": {"1": {"subject": "Алгебра", "due": "2026-12-11", "text": "№ 24"}},
            "averages": {},
        })
        snapshot = Snapshot.load(stored)
        self.assertIsNone(snapshot.checked_at)
        self.assertFalse(snapshot.homework["1"].done)


class MenuIntegrationTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), call=AsyncMock())
        self.status = MonitorStatus(scope="123:456:789")
        self.menu = ChatMenu(self.telegram, 456, self.store, self.status, 30)
        self.store.record(self.status.scope, SNAPSHOT)

    async def test_buttons_search_and_settings_use_cached_data(self):
        await self.menu.handle("/start")
        _, _, markup = self.telegram.send.await_args.args
        self.assertIn([{"text": "📚 ДЗ"}, {"text": "💻 ЦДЗ"}], markup["keyboard"])
        await self.menu.handle("📚 ДЗ")
        _, _, markup = self.telegram.send.await_args.args
        self.assertIn([{"text": "📚 ДЗ сегодня"}, {"text": TOMORROW}], markup["keyboard"])
        await self.menu.handle(SEARCH)
        self.assertTrue(self.menu.awaiting_query)
        await self.menu.handle("мертвые")
        answer = self.telegram.send.await_args.args[1]
        self.assertIn("Литература", answer)
        self.assertIn("Данные на 11.12.2026 14:00:00", answer)
        await self.menu.handle("Выключить оценки")
        self.assertEqual(self.store.preferences(self.menu.preferences_scope), Preferences(grades=False))
        await self.menu.handle("Выключить оценки")
        self.assertFalse(self.store.preferences(self.menu.preferences_scope).grades)

    async def test_flags_persist_and_only_mute_selected_alerts(self):
        await self.menu.handle("/homework_off")
        with closing(Store(self.path)) as restored:
            self.assertEqual(restored.preferences("123:456"), Preferences(homework=False))
            self.assertEqual(restored.preferences("123:999"), Preferences())
            changed = Snapshot(
                grades={**SNAPSHOT.grades, "3": Grade("Алгебра", PERIOD, "2026-12-11", "3", 1)},
                homework={
                    **SNAPSHOT.homework,
                    "6": Homework("Биология", "2026-12-15", "Нарисовать клетку"),
                },
            )
            restored.record(self.status.scope, changed, self.menu.preferences_scope)
            send = AsyncMock()
            await restored.deliver(self.status.scope, send)
            send.assert_awaited_once()
            self.assertIn("Новая оценка", send.await_args.args[0])
            self.assertIn("6", restored.previous(self.status.scope).homework)

            restored.set_preferences(self.menu.preferences_scope, Preferences())
            restored.record(self.status.scope, changed, self.menu.preferences_scope)
            await restored.deliver(self.status.scope, send)
            send.assert_awaited_once()

    async def test_refresh_wakes_poller_and_status_reads_last_success(self):
        diary = SimpleNamespace(aupd_token="opaque")
        with patch(
            "mesh_bot.__main__.snapshot_from_mesh", new=AsyncMock(return_value=SNAPSHOT)
        ) as fetch:
            self.status.request_refresh(asyncio.get_running_loop().time())
            self.assertTrue(self.status.wake.is_set())
            task = asyncio.create_task(poll_mesh(diary, self.menu, None))
            try:
                for _ in range(10):
                    await asyncio.sleep(0)
                    if self.telegram.send.await_count:
                        break
                fetch.assert_awaited_once()
                self.assertIn("Данные МЭШ обновлены", self.telegram.send.await_args.args[1])
                await self.menu.handle("/status")
                self.assertIn("Последняя успешная проверка · 11.12.2026", self.telegram.send.await_args.args[1])
                self.assertIn("сек.", self.status.request_refresh(asyncio.get_running_loop().time()))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_listener_ignores_outside_chat_group_and_wrong_sender(self):
        def event(update_id, chat_id, user_id, chat_type="private"):
            return {
                "update_id": update_id,
                "message": {
                    "chat": {"type": chat_type, "id": chat_id},
                    "from": {"id": user_id},
                    "text": "/grades",
                },
            }

        self.telegram.call.side_effect = [
            True,
            [event(1, 999, 999), event(2, 456, 456, "group"), event(3, 456, 999), event(4, 456, 456)],
            asyncio.CancelledError(),
        ]
        with self.assertRaises(asyncio.CancelledError):
            await self.menu.listen()
        self.telegram.send.assert_awaited_once()
        self.assertIn("Последние оценки", self.telegram.send.await_args.args[1])
        self.assertEqual(self.telegram.call.await_args.kwargs["offset"], 5)
