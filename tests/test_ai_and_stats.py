import asyncio
import json
import shutil
import ssl
from contextlib import closing
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from mesh_bot.ai import (
    MODELHUB_ENDPOINT, Solver, SolverError, connection_error, curl_chat, provider_error, provider_ssl_context,
)
from mesh_bot.core import AverageCheckpoint, Grade, Snapshot, Store
from mesh_bot.menu import ChatMenu, MonitorStatus, SOLVE
from mesh_bot.services import SetupError, Telegram
from mesh_bot.stats import report_png, report_text, weekly_report

TODAY = date(2026, 12, 11)
PERIOD = "2026-12-01|2027-02-28"
ALGEBRA = f"Алгебра|{PERIOD}"
SCIENCE = f"Физика|{PERIOD}"


def sample_snapshot():
    return Snapshot(
        grades={
            "a": Grade("Алгебра", ALGEBRA, "2026-12-02", "3", 1, created="2026-12-03T13:00:00Z"),
            "b": Grade("Алгебра", ALGEBRA, "2026-12-04", "5", 2, created="2026-12-04T22:00:00Z"),
            "c": Grade("Физика", SCIENCE, "2026-12-11", "2", 1),
        },
        averages={ALGEBRA: "4.33", SCIENCE: "3.75"},
        checked_at="2026-12-11T14:00:00+03:00",
    )


class WeeklyReportTests(TestCase):
    def test_week_uses_moscow_days_and_authoritative_baseline(self):
        snapshot = sample_snapshot()
        baseline = AverageCheckpoint(
            "2026-12-04T19:00:00+03:00", {ALGEBRA: "3.00", SCIENCE: "4.20", "old period": "5"}
        )
        report = weekly_report(snapshot, [baseline], TODAY)
        self.assertEqual(report.days, [1, 0, 0, 0, 0, 0, 1])
        self.assertEqual(report.grades, {"5": 1, "2": 1})
        self.assertEqual([item.subject for item in report.rising], ["Алгебра"])
        self.assertEqual([item.subject for item in report.falling], ["Физика"])
        text = report_text(report)
        self.assertIn("По данным МЭШ с 04.12 19:00", text)
        self.assertIn("⬆️ Алгебра · 3,00 → 4,33 (+1,33)", text)
        self.assertIn("используется дата урока", text)
        with Image.open(BytesIO(report_png(report))) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (1000, 750))
            image.load()

    def test_initial_week_falls_back_to_weighted_marks_without_claiming_mesh_history(self):
        report = weekly_report(sample_snapshot(), [], TODAY)
        self.assertEqual(report.method, "Расчёт по оценкам и их весам")
        self.assertEqual(report.rising[0].signed(), "+1,33")
        self.assertEqual(report.falling, [])

    def test_daily_storage_preserves_first_and_latest_percent_and_scope(self):
        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            store.record("owner", sample_snapshot())
            store.record("owner", Snapshot(
                averages={ALGEBRA: "4.40"}, checked_at="2026-12-11T17:00:00+03:00",
            ))
            history = store.average_history("owner", "2026-12-05", "2026-12-11")
            self.assertEqual([checkpoint.averages[ALGEBRA] for checkpoint in history], ["4.33", "4.40"])
            self.assertEqual(store.average_history("another", "2026-12-05", "2026-12-11"), [])


class SolverTests(IsolatedAsyncioTestCase):
    async def test_windows_uses_native_certificate_context_for_provider_requests(self):
        context = ssl.create_default_context()
        package = SimpleNamespace(SSLContext=Mock(return_value=context))
        with patch("mesh_bot.ai.sys.platform", "win32"), patch.dict("sys.modules", {"truststore": package}):
            self.assertIs(provider_ssl_context(), context)
        package.SSLContext.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)

    async def test_modelhub_accepts_provider_name_or_base_url(self):
        async with aiohttp.ClientSession() as session:
            for settings in (
                {"AI_PROVIDER": "modelhub"},
                {"AI_PROVIDER": "openai", "AI_URL": "https://modelhub.my/v1/"},
                {"AI_PROVIDER": "openai", "AI_URL": "https://www.modelhub.my"},
            ):
                solver = Solver.from_settings(session, {
                    **settings, "AI_MODEL": "test-model", "AI_API_KEY": "test-key",
                })
                self.assertEqual(solver.url, MODELHUB_ENDPOINT)
                headers, payload = solver.request("Тест", "")
                self.assertEqual(headers, {"Authorization": "Bearer test-key"})
                self.assertNotIn("max_tokens", payload)
                self.assertNotIn("max_completion_tokens", payload)
            self.assertIn("modelhub.my", connection_error(aiohttp.ServerDisconnectedError(), "modelhub.my"))

    async def test_modelhub_windows_uses_curl_and_displays_safe_api_error(self):
        async with aiohttp.ClientSession() as session:
            with patch("mesh_bot.ai.modelhub_windows_curl", return_value="system-curl"):
                solver = Solver.from_settings(session, {
                    "AI_PROVIDER": "modelhub", "AI_MODEL": "test-model", "AI_API_KEY": "test-key",
                })
            with patch("mesh_bot.ai.curl_chat", new=AsyncMock(return_value={
                "choices": [{"message": {"content": "Привет"}}],
            })) as request:
                self.assertEqual(await solver.solve("ку"), "Привет")
                self.assertEqual(request.await_args.args[:2], ("system-curl", MODELHUB_ENDPOINT))
        display = provider_error(400, b'{"error":{"message":"bad model test-key"}}', "test-key")
        self.assertIn("bad model", display)
        self.assertNotIn("test-key", display)

    async def test_curl_transport_posts_json_and_sends_key(self):
        executable = shutil.which("curl")
        if not executable:
            self.skipTest("curl unavailable")

        async def answer(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            self.assertEqual(await request.json(), {"question": 'ку "тест"'})
            return web.json_response({"answer": "Привет"})

        app = web.Application()
        app.router.add_post("/answer", answer)
        async with TestServer(app) as server:
            result = await curl_chat(
                executable, str(server.make_url("/answer")),
                {"Authorization": "Bearer test-key"}, {"question": 'ку "тест"'}, 5,
            )
        self.assertEqual(result, {"answer": "Привет"})

    async def test_native_provider_request_and_response_shapes(self):
        sample = "Какое число больше?"
        async with aiohttp.ClientSession() as session:
            for provider in ("openai", "anthropic", "gemini"):
                with self.subTest(provider=provider):
                    solver = Solver.from_settings(session, {
                        "AI_PROVIDER": provider, "AI_MODEL": "test-model", "AI_API_KEY": "test-key", "AI_VISION": "1",
                    })
                    headers, data = solver.request(sample, "abc")
                    if provider == "openai":
                        self.assertEqual(headers["Authorization"], "Bearer test-key")
                        self.assertEqual(data["messages"][1]["content"][1]["image_url"]["url"], "data:image/jpeg;base64,abc")
                        answer = {"choices": [{"message": {"content": "Б. 5"}}]}
                    elif provider == "anthropic":
                        self.assertEqual(headers["x-api-key"], "test-key")
                        self.assertEqual(data["messages"][0]["content"][1]["source"]["data"], "abc")
                        answer = {"content": [{"type": "text", "text": "Б. 5"}]}
                    else:
                        self.assertEqual(headers["x-goog-api-key"], "test-key")
                        self.assertEqual(data["contents"][0]["parts"][1]["inlineData"]["data"], "abc")
                        answer = {"candidates": [{"content": {"parts": [{"text": "Б. 5"}]}}]}
                    self.assertEqual(solver.answer_text(answer), "Б. 5")

    async def test_custom_http_provider_and_photo_integration(self):
        received = {}

        async def answer(request):
            received.update(await request.json())
            self.assertEqual(request.headers["X-Key"], "test")
            return web.json_response({"data": {"answers": [{"text": "Б. Двадцать четыре."}]}})

        app = web.Application()
        app.router.add_post("/answer", answer)
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            with TemporaryDirectory() as folder:
                config = Path(folder) / "config.json"
                config.write_text(json.dumps({
                    "headers": {"X-Key": "{api_key}"},
                    "body": {"question": "{prompt}", "picture": "{image_base64}"},
                    "response_path": "data.answers.0.text",
                }))
                solver = Solver.from_settings(session, {
                    "AI_PROVIDER": "custom", "AI_MODEL": "local-test",
                    "AI_URL": str(server.make_url("/answer")), "AI_VISION": "1",
                    "AI_API_KEY": "test", "AI_CUSTOM_CONFIG": str(config),
                })
                png = BytesIO()
                Image.new("RGB", (20, 20)).save(png, "PNG")
                result = await solver.solve('Вопрос "в кавычках"', png.getvalue())
                self.assertEqual(result, "Б. Двадцать четыре.")
                self.assertEqual(received["question"], 'Вопрос "в кавычках"')
                self.assertTrue(received["picture"].startswith("/9j/"))
                with self.assertRaises(SolverError):
                    await solver.solve("тест", b"not an image")

    async def test_api_with_key_needs_remote_https_and_off_does_not_send(self):
        async with aiohttp.ClientSession() as session:
            self.assertIsNone(Solver.from_settings(session, {"AI_PROVIDER": "off"}))
            with self.assertRaises(SetupError):
                Solver.from_settings(session, {
                    "AI_PROVIDER": "openai", "AI_MODEL": "test",
                    "AI_URL": "http://example.test/answer", "AI_API_KEY": "test",
                })

    async def test_python_adapter_can_use_its_own_provider_contract(self):
        plugin = SimpleNamespace(solve=AsyncMock(return_value="Вариант А."))
        async with aiohttp.ClientSession() as session:
            with patch("mesh_bot.ai.importlib.import_module", return_value=plugin) as load:
                solver = Solver.from_settings(session, {
                    "AI_PROVIDER": "python", "AI_ADAPTER_MODULE": "my_provider",
                })
            self.assertEqual(await solver.solve("Задание"), "Вариант А.")
            load.assert_called_once_with("my_provider")
            self.assertEqual(plugin.solve.await_args.kwargs["question"], "Задание")

    async def test_telegram_photo_multipart_upload(self):
        async def upload(request):
            parts = await request.multipart()
            chat = await parts.next()
            self.assertEqual(await chat.text(), "456")
            image = await parts.next()
            self.assertEqual(image.filename, "week.png")
            self.assertEqual(bytes(await image.read()), b"png payload")
            return web.json_response({"ok": True, "result": {}})

        app = web.Application()
        app.router.add_post("/sendPhoto", upload)
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            bot = Telegram(session, "123:abc")
            bot.url = str(server.make_url("")).rstrip("/")
            await bot.send_photo(456, b"png payload")


class MenuNewFeaturesTests(IsolatedAsyncioTestCase):
    async def test_menu_stats_sends_text_and_png(self):
        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            fake_api = SimpleNamespace(bot_id="123", send=AsyncMock(), send_photo=AsyncMock())
            status = MonitorStatus(scope="123:456:789")
            menu = ChatMenu(fake_api, 456, store, status, 15)
            store.record(status.scope, sample_snapshot())
            with patch("mesh_bot.menu.datetime", wraps=datetime) as clock:
                clock.now.return_value = SimpleNamespace(date=lambda: TODAY)
                await menu.handle("/stats")
            self.assertIn("Оценок · 2", fake_api.send.await_args.args[1])
            self.assertTrue(fake_api.send_photo.await_args.args[1].startswith(b"\x89PNG"))

    async def test_solver_runs_in_background_only_after_explicit_request(self):
        ready = asyncio.Event()
        finish = asyncio.Event()

        async def solve(question, photo):
            self.assertEqual((question, photo), ("Какой ответ?", b"fake photo"))
            ready.set()
            await finish.wait()
            return "Вариант Б. Объяснение."

        with TemporaryDirectory() as folder, closing(Store(Path(folder) / "state.db")) as store:
            fake_api = SimpleNamespace(
                bot_id="123", send=AsyncMock(), call=AsyncMock(),
                download_photo=AsyncMock(return_value=b"fake photo"),
            )
            menu = ChatMenu(fake_api, 456, store, MonitorStatus(), 15, SimpleNamespace(vision=True, solve=solve))
            await menu.handle("", "photo")
            fake_api.download_photo.assert_not_awaited()
            await menu.handle(SOLVE)
            await menu.handle("Какой ответ?", "photo")
            try:
                await asyncio.wait_for(ready.wait(), timeout=1)
                await menu.handle("/status")
                self.assertIn("Интервал", fake_api.send.await_args.args[1])
                finish.set()
                await menu.solver_task
                self.assertIn("Вариант Б", fake_api.send.await_args.args[1])
            finally:
                await menu.close()
