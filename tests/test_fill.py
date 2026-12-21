import base64
from contextlib import closing
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp.test_utils import TestServer
from PIL import Image

from mesh_bot.core import Homework, Snapshot, Store
from mesh_bot.digital import DigitalMaterial, homework_images
from mesh_bot.fill import bridge_key, fill_app, parse_answers
from mesh_bot.menu import ChatMenu, MonitorStatus, digital_homework
from mesh_bot.services import homework_text

OFFICIAL = "https://school.mos.ru/attachments/files/test.png"
KEY = "A" * 43
QUESTION = {"id": "q1", "kind": "one", "prompt": "2 + 2 = ?", "options": ["3", "4"]}


def make_photo(format="JPEG"):
    buffer = BytesIO()
    Image.new("RGB", (36, 36), "blue").save(buffer, format)
    return buffer.getvalue()


class FillTests(TestCase):
    def test_extracts_only_supported_official_homework_photos(self):
        pictures = []
        text, links = homework_text(
            '<p>По рисунку <img src="/attachments/files/test.png"></p>', pictures,
        )
        self.assertEqual(text, "По рисунку")
        self.assertEqual(links, [])
        self.assertEqual(homework_images(pictures, [
            OFFICIAL, "https://other.invalid/private.jpg",
            "https://school.mos.ru/attachments/files/signed.jpg?token=redacted",
        ]), [OFFICIAL])

    def test_rejects_bad_model_indexes_and_unknown_id(self):
        answers = parse_answers(
            '[{"id":"q1","choices":[7]},{"id":"q2","choices":[1]},'
            '{"id":"q1","choices":[true]},{"id":"q1","choices":[1]}]',
            {"q1": QUESTION},
        )
        self.assertEqual(answers, [{"id": "q1", "choices": [1]}])

    def test_local_key_remains_the_same_after_restart(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "data" / "bridge.key"
            key = bridge_key(path)
            self.assertEqual(len(key), 43)
            self.assertEqual(bridge_key(path), key)


class BridgeIntegrationTests(IsolatedAsyncioTestCase):
    async def test_bridge_requires_key_and_forwards_question_with_photo(self):
        solver = SimpleNamespace(vision=True, solve=AsyncMock(return_value='[{"id":"q1","choices":[1]}]'))
        picture = "data:image/jpeg;base64," + base64.b64encode(make_photo()).decode()
        app = fill_app(solver, KEY)
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            url = server.make_url("/solve")
            request = {"items": [{**QUESTION, "images": [picture]}]}
            async with session.post(url, json=request) as response:
                self.assertEqual(response.status, 401)
            async with session.post(
                url, json=request, headers={"Authorization": f"Bearer {KEY}", "Origin": "https://example.test"},
            ) as response:
                self.assertEqual(response.status, 403)
            solver.solve.assert_not_awaited()
            async with session.post(url, json=request, headers={"Authorization": f"Bearer {KEY}"}) as response:
                self.assertEqual((await response.json())["answers"], [{"id": "q1", "choices": [1]}])
            prompt, photo = solver.solve.await_args.args
            self.assertIn("image_labels", prompt)
            self.assertTrue(photo.startswith(b"\xff\xd8"))

    async def test_diary_button_sends_cached_text_and_photo_without_pasting(self):
        task = Homework(
            "Алгебра", "2026-12-11", "Найди число на рисунке",
            digital_materials=[DigitalMaterial("Тест")], images=[OFFICIAL],
        )
        current = Snapshot(homework={"24": task})
        _, buttons = digital_homework(current, date(2026, 12, 11), "", True)
        self.assertIn("solve_hw:24", str(buttons))
        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            scope = "123:456:789"
            store.record(scope, current)
            telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), call=AsyncMock(), session=object())
            solver = SimpleNamespace(vision=True, solve=AsyncMock(return_value="Ответ: 4."))
            menu = ChatMenu(telegram, 456, store, MonitorStatus(scope=scope), 15, solver)
            menu.diary_access = lambda: "mesh-access"
            callback = {
                "data": "solve_hw:24", "id": "cb-1", "message": {"chat": {"type": "private", "id": 456}},
            }
            await menu.handle_callback({**callback, "from": {"id": 789}})
            solver.solve.assert_not_awaited()
            with patch("mesh_bot.menu.fetch_diary_image", new=AsyncMock(return_value=make_photo("PNG"))) as fetch:
                await menu.handle_callback({**callback, "from": {"id": 456}})
                await menu.solver_task
                fetch.assert_awaited_once_with(telegram.session, OFFICIAL, "mesh-access")
            self.assertIn(task.text, solver.solve.await_args.args[0])
            self.assertTrue(solver.solve.await_args.args[1].startswith(b"\xff\xd8"))
            self.assertEqual(telegram.send.await_args.args[1], "Ответ: 4.")
