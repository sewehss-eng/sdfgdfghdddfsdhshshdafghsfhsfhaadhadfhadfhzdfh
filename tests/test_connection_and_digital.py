import asyncio
import base64
import json
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from mosdiary.exceptions import APIConnectionException, TokenExpired

from mesh_bot.__main__ import connect_from_chat, daily_briefings, deliver_notifications, poll_mesh, send_tomorrow
from mesh_bot.core import MSK, Homework, Snapshot, Store, notifications
from mesh_bot.digital import DIARY_URL, DigitalMaterial, material_links, official_material_url
from mesh_bot.menu import ChatMenu, MonitorStatus, digital_homework
from mesh_bot.services import MeshSession, access_expires_at, homework_text, snapshot_from_mesh

UUID = "123e4567-e89b-12d3-a456-426614174000"
MATERIAL = f"https://uchebnik.mos.ru/cms/materials/{UUID}/launch"


def fake_jwt(expiry):
    data = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode())
    return f"header.{data.decode().rstrip('=')}.signature"


class DigitalTests(TestCase):
    def test_selects_executable_materials_and_keeps_fallback(self):
        raw = [
            {"selected_mode": "learn", "uuids": [UUID]},
            {"selected_mode": "execute", "uuids": [UUID], "title": "Дроби"},
            {"selected_mode": "execute", "amount": 1, "title": "Задание партнёра"},
        ]
        items = material_links(raw, "")
        launcher = items[0].url
        self.assertIn("https://school.mos.ru/api/launcher/v1/launch?activity_url=", launcher)
        self.assertEqual(official_material_url(launcher), launcher)
        self.assertIsNone(items[1].url)
        self.assertEqual(material_links(raw[:1], ""), [])

        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            snapshot = Snapshot(homework={"1": Homework(
                "Алгебра", "2026-12-11", "Решить тест", digital_materials=items,
            )})
            store.record("owner", snapshot)
            saved = store.previous("owner")
            body, markup = digital_homework(saved, date(2026, 12, 11), "")
            self.assertIn("Алгебра · к 11.12.2026", body)
            self.assertIn("в разделе «Задания» МЭШ", body)
            self.assertEqual(markup["inline_keyboard"][0][0]["url"], launcher)
            self.assertEqual(markup["inline_keyboard"][-1][0]["url"], DIARY_URL)
            self.assertIn(launcher, notifications(Snapshot(), saved)[0])

    def test_official_link_from_html_and_rejects_sensitive_or_untrusted_urls(self):
        text, links = homework_text(f'<p>Открыть <a href="{MATERIAL}">задание</a></p>')
        self.assertEqual(text, "Открыть задание")
        self.assertEqual(material_links([], text, links), [])
        self.assertEqual(official_material_url(MATERIAL), MATERIAL)
        self.assertIsNone(official_material_url(MATERIAL + "?token=private"))
        self.assertIsNone(official_material_url(MATERIAL.replace("uchebnik.mos.ru", "fake.invalid")))
        self.assertIsNone(official_material_url(MATERIAL.replace("uchebnik.mos.ru", "x@uchebnik.mos.ru")))
        self.assertIsNone(official_material_url(
            "https://school.mos.ru/api/launcher/v1/launch?activity_url=https://fake.invalid/"
        ))
        self.assertIsNone(official_material_url(
            "https://school.mos.ru/api/launcher/v1/launch?activity_url=" + MATERIAL + "&token=private"
        ))

    def test_digital_homework_without_direct_url_opens_the_diary(self):
        task = Homework("История", "2026-12-18", "Пройти ЦДЗ", digital_materials=material_links([], "Пройти ЦДЗ"))
        body, markup = digital_homework(Snapshot(homework={"1": task}), date(2026, 12, 11), "")
        self.assertIn("Открой задание в разделе", body)
        self.assertEqual(markup["inline_keyboard"], [[{"text": "Открыть дневник МЭШ", "url": DIARY_URL}]])

    def test_selects_test_bindings_and_skips_videos_and_attachments(self):
        raw = [
            {"type": "atomic_object", "type_name": "Прочее", "selected_mode": "execute", "url": MATERIAL},
            {"type": "attachments", "type_name": "Прочее", "url": MATERIAL},
            {"type": "fizikon_module", "type_name": "Облако знаний", "selected_mode": "homework_creation", "url": MATERIAL},
            {"type": "test_task_binding", "type_name": "Прочее", "selected_mode": "homework_creation", "title": "Задача", "uuid": UUID},
            {"type": "test_spec_binding", "type_name": "Тестовая спецификация (Тест)", "title": "Тест", "uuid": "42"},
        ]
        self.assertEqual(material_links(raw[:3], "Посмотреть видео", [MATERIAL]), [])
        self.assertEqual([item.title for item in material_links(raw, "")], ["Задача", "Тест"])


class ConnectionTests(IsolatedAsyncioTestCase):
    async def test_login_in_private_chat_replaces_session_and_resumes_poller(self):
        diary = SimpleNamespace(aupd_token="expired", aupd_refresh_token="old-refresh",
                                refresh_session=AsyncMock(side_effect=TokenExpired()), close=AsyncMock())
        expired = asyncio.Event()
        code_requested = asyncio.Event()
        resumed = asyncio.Event()
        messages = []

        async def send(chat, message, markup=None):
            messages.append(message)
            if "/connect" in message and "МЭШ просит войти" in message:
                expired.set()
            if "/mesh_code" in message:
                code_requested.set()

        async def finish_login(expires, get_code, verification_method):
            self.assertEqual(await get_code(), "123456")
            return "new-access", "new-refresh"

        async def fetch(*args):
            if diary.aupd_token == "expired":
                raise TokenExpired()
            resumed.set()
            return Snapshot()

        candidate = AsyncMock()
        candidate.__aenter__.return_value = candidate
        candidate.start_qr_login.return_value = ("https://login.mos.ru/example", int(time()) + 600)
        candidate.wait_qr_login.side_effect = finish_login
        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            token_path = Path(folder) / "session.json"
            token_path.write_text("old-session")
            menu = ChatMenu(SimpleNamespace(bot_id="123", send=send), 456, store,
                            MonitorStatus(scope="123:456:789"), 15)
            menu.connect_handler = lambda: connect_from_chat(diary, menu, None)
            with patch("mesh_bot.__main__.SESSION", token_path), patch(
                "mesh_bot.__main__.MOSDiaryClient", return_value=candidate
            ), patch("mesh_bot.__main__.select_student", new=AsyncMock(return_value=(789, 12))) as select, patch(
                "mesh_bot.__main__.snapshot_from_mesh", side_effect=fetch
            ):
                worker = asyncio.create_task(poll_mesh(diary, menu, None))
                try:
                    await asyncio.wait_for(expired.wait(), 2)
                    self.assertTrue(menu.status.expired)
                    self.assertFalse(worker.done())
                    await menu.handle("/connect")
                    await asyncio.wait_for(code_requested.wait(), 2)
                    self.assertEqual(token_path.read_text(), "old-session")
                    await menu.handle("/mesh_code 123456")
                    await asyncio.wait_for(menu.connect_task, 2)
                    await asyncio.wait_for(resumed.wait(), 2)
                    select.assert_awaited_once_with(candidate, 789)
                    self.assertFalse(menu.status.expired)
                    self.assertEqual(json.loads(token_path.read_text())["aupd_refresh_token"], "new-refresh")
                    self.assertIn("https://login.mos.ru/example", "\n".join(messages))
                    self.assertNotIn("123456", "\n".join(messages))
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                    await menu.close()

    async def test_tomorrow_report_uses_fresh_schedule_homework_and_formats_html(self):
        day = date(2026, 12, 22)
        lesson = SimpleNamespace(begin_time=datetime(2026, 12, 22, 8, 30), subject_name="История",
                                 group_name="", lesson_name="")
        diary = SimpleNamespace(get_lessons=AsyncMock(return_value=[SimpleNamespace(date=day, lessons=[lesson])]),
                                get_homework=AsyncMock(return_value=[]))
        telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), send_html=AsyncMock())
        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            menu = ChatMenu(telegram, 456, store, MonitorStatus(scope="123:456:789"), 15)
            snapshot = Snapshot(homework={"1": Homework("История", day.isoformat(), "Повторить <тему>",
                                  digital_materials=[DigitalMaterial("Тест")])})
            with patch("mesh_bot.__main__.mesh_snapshot", return_value=snapshot):
                self.assertTrue(await send_tomorrow(diary, menu, today=date(2026, 12, 21)))
            diary.get_lessons.assert_awaited_once_with([day])
            diary.get_homework.assert_awaited_once_with(day, day)
            report = telegram.send_html.await_args.args[1]
            self.assertIn("Завтра, вт, 22.12", report)
            self.assertIn("08:30 История", report)
            self.assertIn("<b>История</b>: Повторить &lt;тему&gt; · ЦДЗ 1", report)

    async def test_daily_report_waits_until_15_and_persists_sent_date(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "state.db"
            for hour, expected in ((14, 0), (15, 1), (16, 0)):
                with closing(Store(path)) as store:
                    menu = ChatMenu(SimpleNamespace(bot_id="123", send=AsyncMock()), 456, store,
                                    MonitorStatus(scope="123:456:789"), 15)
                    with patch("mesh_bot.__main__.datetime", wraps=datetime) as clock, patch(
                        "mesh_bot.__main__.send_tomorrow", new=AsyncMock(return_value=True)
                    ) as send, patch("mesh_bot.__main__.asyncio.sleep", side_effect=asyncio.CancelledError):
                        clock.now.return_value = datetime(2026, 12, 21, hour, 0, tzinfo=MSK)
                        with self.assertRaises(asyncio.CancelledError):
                            await daily_briefings(None, menu)
                        self.assertEqual(send.await_count, expected)
                        self.assertEqual(store.daily_briefing_sent(menu.preferences_scope, "2026-12-21"), hour >= 15)

    async def test_diary_fetches_marks_and_homework_at_the_same_time(self):
        marks_started = asyncio.Event()
        homework_started = asyncio.Event()

        async def marks():
            marks_started.set()
            await homework_started.wait()
            return []

        async def homework(from_date, to_date):
            homework_started.set()
            await marks_started.wait()
            return []

        diary = SimpleNamespace(get_marks=marks, get_homework=homework)
        result = await asyncio.wait_for(snapshot_from_mesh(diary, None), timeout=1)
        self.assertIsNotNone(result.checked_at)

    async def test_refresh_rotates_session_and_does_not_repeat_immediately(self):
        diary = SimpleNamespace(
            aupd_token=fake_jwt(time() + 90),
            refresh_session=AsyncMock(return_value=("next-access", "next-refresh")),
        )
        with TemporaryDirectory() as folder:
            path = Path(folder) / "session.json"
            session = MeshSession(diary, path)
            await session.renew_if_due()
            await session.renew_if_due()
            diary.refresh_session.assert_awaited_once()
            self.assertEqual(json.loads(path.read_text()), {
                "aupd_token": "next-access", "aupd_refresh_token": "next-refresh",
            })

    async def test_opaque_token_refreshes_on_denial_and_transient_early_refresh_preserves_session(self):
        diary = SimpleNamespace(
            aupd_token=fake_jwt(time() + 90),
            refresh_session=AsyncMock(side_effect=APIConnectionException("offline")),
        )
        with TemporaryDirectory() as folder:
            path = Path(folder) / "session.json"
            path.write_text("existing")
            session = MeshSession(diary, path)
            await session.renew_if_due()
            await session.renew_if_due()
            self.assertEqual(path.read_text(), "existing")
            diary.refresh_session.assert_awaited_once()
        self.assertIsNone(access_expires_at("opaque"))
        self.assertIsNone(access_expires_at(fake_jwt(True)))

        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            token_path = Path(folder) / "session.json"
            diary.aupd_token = "opaque"
            diary.refresh_session = AsyncMock(return_value=("new-access", "new-refresh"))
            menu = ChatMenu(
                SimpleNamespace(bot_id="123", send=AsyncMock()), 456, store,
                MonitorStatus(scope="123:456:789"), 15,
            )
            with patch("mesh_bot.__main__.SESSION", token_path), patch(
                "mesh_bot.__main__.snapshot_from_mesh",
                new=AsyncMock(side_effect=[TokenExpired(), Snapshot()]),
            ) as fetch:
                worker = asyncio.create_task(poll_mesh(diary, menu, None))
                try:
                    await asyncio.wait_for(menu.status.delivery_wake.wait(), timeout=1)
                    self.assertEqual(fetch.await_count, 2)
                    self.assertEqual(json.loads(token_path.read_text())["aupd_refresh_token"], "new-refresh")
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

    async def test_delivery_wait_does_not_hold_mesh_polling(self):
        sending = asyncio.Event()
        fetched = asyncio.Event()
        never = asyncio.Event()

        async def send(*args):
            sending.set()
            await never.wait()

        async def fetch(*args):
            await sending.wait()
            fetched.set()
            return Snapshot()

        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            menu = ChatMenu(
                SimpleNamespace(bot_id="123", send=send), 456, store,
                MonitorStatus(scope="123:456:789"), 15,
            )
            store.record(menu.status.scope, Snapshot())
            store.record(menu.status.scope, Snapshot(homework={
                "1": Homework("Алгебра", "2026-12-11", "№ 24"),
            }))
            menu.status.delivery_wake.set()
            with patch("mesh_bot.__main__.snapshot_from_mesh", side_effect=fetch):
                tasks = [
                    asyncio.create_task(poll_mesh(SimpleNamespace(aupd_token=None), menu, None)),
                    asyncio.create_task(deliver_notifications(menu)),
                ]
                try:
                    await asyncio.wait_for(fetched.wait(), timeout=1)
                    self.assertTrue(sending.is_set())
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
