import base64
import json
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from mesh_bot.ai import SolverError
from mesh_bot.core import Homework, Snapshot, Store
from mesh_bot.digital import DigitalMaterial, cdz_link_identity, material_links, pasted_assignment_hint
from mesh_bot.fill import parse_answers
from mesh_bot.menu import ChatMenu, MonitorStatus, digital_homework
from mesh_bot.native_cdz import (
    NativeTest, attempt_questions, challenge_from, launcher_challenge, material_id, trusted_launcher,
)

TEST_MATERIAL = "123e4567-e89b-12d3-a456-426614174000"
TEST_URL = f"https://uchebnik.mos.ru/cms/materials/{TEST_MATERIAL}/launch"
TEST_SCOPE = "123:456:789"
ATTEMPT = {
    "challenge_attempt_id": 88,
    "assignment_context_id": 9,
    "challenge_test_groups": [{
        "challenge_tasks": [
            {
                "id": 13,
                "question_elements": [{"type": "content/text", "text": "Сколько будет 2 + 2?"}],
                "answer": {
                    "answer.type": "answer/single", "correct_answer": "b",
                    "options": [{"id": "a", "text": "3"}, {"id": "b", "text": "4"}],
                },
            },
            {
                "id": 14,
                "question_elements": [{"type": "content/text", "text": "Запиши число 5"}],
                "answer": {"answer.type": "answer/number"},
            },
        ],
    }],
}


def pasted_test_link(material=TEST_MATERIAL, entry=24):
    claims = base64.urlsafe_b64encode(
        json.dumps({"mi": material, "wti": entry}).encode()
    ).decode().rstrip("=")
    return "https://uchebnik.mos.ru/exam/challenge/42?" + urlencode({
        "context": f"header.{claims}.signature",
        "registration": "test-reg",
        "actor": '{"objectType":"Agent"}',
        "fetch": "https://uchebnik.mos.ru/lrs-dhw/token/fetch/test-only-value",
    })


class NativePayloadTests(TestCase):
    def test_pasted_context_hints_do_not_carry_fetch_or_allow_foreign_hosts(self):
        url, material, entry = pasted_assignment_hint(pasted_test_link())
        self.assertEqual((material, entry), (TEST_MATERIAL, "24"))
        self.assertNotIn("fetch", url)
        self.assertIsNone(pasted_assignment_hint(pasted_test_link().replace("uchebnik.mos.ru", "fake.invalid")))

    def test_link_identity_uses_only_official_hosts_and_known_cdz_paths(self):
        self.assertEqual(cdz_link_identity(TEST_URL), ("material", TEST_MATERIAL))
        wrapper = "https://school.mos.ru/api/launcher/v1/launch?" + urlencode({"activity_url": TEST_URL})
        self.assertEqual(cdz_link_identity(wrapper), ("material", TEST_MATERIAL))
        self.assertEqual(
            cdz_link_identity("https://uchebnik.mos.ru/exam/challenge/42?sample=unused"),
            ("challenge", "42"),
        )
        self.assertIsNone(cdz_link_identity(TEST_URL.replace("uchebnik.mos.ru", "fake.invalid")))

    def test_preserves_assignment_context_from_diary_without_adding_it_to_telegram(self):
        bound = "https://uchebnik.mos.ru/exam/challenge/42?registration=private-reg&context=private-context"
        materials = material_links([{
            "selected_mode": "execute",
            "uuid": TEST_MATERIAL,
            "urls": [{"url": bound}],
        }], "")
        self.assertEqual(len(materials), 1)
        self.assertEqual(materials[0].assigned_url, bound)
        task = Homework(
            "Алгебра", "2026-12-11", "", entry_id=24, digital_materials=materials,
        )
        message, buttons = digital_homework(Snapshot(homework={"24": task}), date(2026, 12, 11), "", True)
        self.assertIn("probe_hw:24:0", str(buttons))
        self.assertNotIn("private-reg", message + str(buttons))

    def test_strictly_matches_official_assigned_test(self):
        query = "?actor=a&activityId=b&registration=c&context=d"
        self.assertEqual(challenge_from("https://uchebnik.mos.ru/exam/challenge/42" + query)[0], "42")
        self.assertIsNone(challenge_from("https://fake.invalid/exam/challenge/42" + query))
        self.assertIsNone(challenge_from("https://uchebnik.mos.ru/exam/challenge/42"))
        self.assertEqual(material_id(TEST_URL), TEST_MATERIAL)
        self.assertTrue(trusted_launcher(
            "https://school.mos.ru/api/launcher/v1/launch?activity_url=" + TEST_URL
        ))
        self.assertFalse(trusted_launcher(
            "https://school.mos.ru/api/launcher/v1/launch?activity_url=https://fake.invalid/"
        ))

    def test_uses_visible_fields_and_correct_api_encoding(self):
        first, second = attempt_questions(ATTEMPT)
        self.assertNotIn("correct_answer", json.dumps(first.question))
        self.assertEqual(first.encode({"choices": [1]}), {"@answer_type": "answer/single", "id": "b"})
        self.assertEqual(second.encode({"text": "5,5"}), {"@answer_type": "answer/number", "number": [5.5]})

    def test_preserves_latex_and_utf16_positions_in_prompts_and_choices(self):
        [question] = attempt_questions({"challenge_test_groups": [{"challenge_tasks": [{
            "id": 13,
            "question_elements": [
                {"type": "content/text", "text": "📐: решите .", "content": [
                    {"type": "content/math", "position": 11, "content": r"9^{x}\ge\frac{1}{3}"},
                    {"type": "content/math", "position": 11, "content": ""},
                ]},
                {"type": "content/math", "content": r"x\in\mathbb{R}"},
            ],
            "answer": {"type": "answer/single", "options": [
                {"id": "a", "text": "x ≥ ", "content": [
                    {"type": "content/math", "position": 4, "content": r"\frac{1}{14}"},
                ]},
                {"id": "b", "text": "", "content": [
                    {"type": "content/math", "position": 0, "content": r"[6;+\infty)"},
                ]},
            ]},
        }]}]})
        self.assertEqual(question.question["prompt"], "📐: решите " + r"\(9^{x}\ge\frac{1}{3}\)." + "\n" + r"\(x\in\mathbb{R}\)")
        self.assertEqual(question.question["options"], [r"x ≥ \(\frac{1}{14}\)", r"\([6;+\infty)\)"])
        self.assertEqual(question.encode({"choices": [1]}), {"@answer_type": "answer/single", "id": "b"})

    def test_reports_position_and_format_of_unsupported_question(self):
        first, second = ATTEMPT["challenge_test_groups"][0]["challenge_tasks"]
        payload = {"challenge_test_groups": [{"challenge_tasks": [
            first, {**second, "answer": {"type": "answer/order"}},
        ]}]}
        with self.assertRaisesRegex(SolverError, r"№ 2 .*\(answer/order\)"):
            attempt_questions(payload)

    def test_group_matching_reads_visible_options_and_encodes_group_ids(self):
        [question] = attempt_questions(self.matching_payload("answer/groups", "option_type/group", "option_type/default"))
        self.assertEqual(question.question["groups"], ["Эпос", "Лирика"])
        self.assertNotIn("right_answer", question.question)
        answers = parse_answers('[{"id":"q1","matches":[[0,2],[1]]}]', {"q1": question.question})
        self.assertEqual(question.encode(answers[0]), {"@answer_type": "answer/groups", "groups": [
            {"group_id": "epic", "options_ids": ["plot", "narrator"]},
            {"group_id": "lyric", "options_ids": ["feeling"]},
        ]})
        self.assertIn("Эпос → Сюжет, Рассказчик", question.display(answers[0]))
        self.assertEqual(parse_answers('[{"id":"q1","matches":[[0],[3]]}]', {"q1": question.question}), [])

    def test_one_to_one_matching_rejects_reuse_and_encodes_map(self):
        [question] = attempt_questions(self.matching_payload(
            "answer/match", "option_type/match/source", "option_type/match/target",
        ))
        for invalid in ('[[0],[0]]', '[[0,2],[1]]', '[[true],[1]]', '[[0]]'):
            self.assertEqual(parse_answers(f'[{{"id":"q1","matches":{invalid}}}]', {"q1": question.question}), [])
        [answer] = parse_answers('[{"id":"q1","matches":[[0],[1]]}]', {"q1": question.question})
        self.assertEqual(question.encode(answer), {"@answer_type": "answer/match", "match": {
            "epic": ["plot"], "lyric": ["feeling"],
        }})

    def matching_payload(self, kind, source, target):
        options = [
            {"id": "epic", "type": source, "content": [{"type": "content/text", "text": "Эпос"}]},
            {"id": "plot", "type": target, "text": "Сюжет"},
            {"id": "lyric", "type": source, "text": "Лирика"},
            {"id": "feeling", "type": target, "text": "Чувства"},
            {"id": "narrator", "type": target, "text": "Рассказчик"},
        ]
        return {"challenge_test_groups": [{"challenge_tasks": [{
            "id": 13,
            "question_elements": [{"type": "content/text", "text": "Установите соответствие"}],
            "answer": {"type": kind, "options": options, "right_answer": "hidden"},
        }]}]}

    def test_reads_context_wrapped_in_a_school_launcher_link(self):
        wrapper = "https://school.mos.ru/api/launcher/v1/launch?" + urlencode({
            "activity_url": "https://uchebnik.mos.ru/exam/challenge/42?registration=example",
            "context": '{"assignment":7}',
        })
        self.assertEqual(launcher_challenge(wrapper), ("42", {
            "registration": "example", "context": '{"assignment":7}',
        }))
        self.assertIsNone(launcher_challenge(wrapper + "&registration=other"))


class LaunchResolutionTests(IsolatedAsyncioTestCase):
    async def test_redirect_without_location_can_return_launch_url_in_json(self):
        class FakeResponse:
            status = 302
            headers = {}
            content = None

            async def iter_chunked(self, size):
                yield json.dumps({"data": {"launch_url": pasted_test_link()}}).encode()

        response = FakeResponse()
        response.content = response
        url, kind = await NativeTest.launch_location(response)
        self.assertEqual(kind, "JSON")
        self.assertEqual(challenge_from(url)[0], "42")

    async def test_pasted_link_resolves_when_diary_launch_endpoint_is_unusable(self):
        api = SimpleNamespace(get=AsyncMock())
        client = NativeTest(api, "test token", 789)
        url, _, _ = pasted_assignment_hint(pasted_test_link())
        challenge, context = await client.resolve(TEST_MATERIAL, 24, pasted_url=url)
        self.assertEqual(challenge, "42")
        self.assertIn("registration", context)
        self.assertNotIn(context["registration"], str(client.launch_trace))
        api.get.assert_not_awaited()
    async def test_resolves_documented_test_url_already_returned_by_diary(self):
        api = SimpleNamespace(get=AsyncMock())
        client = NativeTest(api, "test token", 789)
        direct = "https://uchebnik.mos.ru/exam/challenge/42?registration=r&context=c"
        resolved = await client.resolve(None, 24, assigned_url=direct)
        api.get.assert_not_awaited()
        self.assertEqual(resolved, ("42", {"registration": "r", "context": "c"}))
        self.assertNotIn("registration=", str(client.launch_trace))

    async def test_tries_id_of_the_assigned_student_after_unbound_material_response(self):
        events = []

        class FakeResponse:
            status = 200
            headers = {}

            def __init__(self, value):
                self.content = self
                self.value = value

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def iter_chunked(self, size):
                yield json.dumps(self.value).encode()

        def fake_get(url, **settings):
            events.append(settings["params"]["homework_entry_id"])
            if len(events) == 1:
                return FakeResponse({"url": TEST_URL})
            query = "/exam/challenge/42?registration=secret-value&context=c"
            return FakeResponse({"data": {"launch_url": query}})

        client = NativeTest(SimpleNamespace(get=fake_get), "test token", 789)
        self.assertEqual(
            await client.resolve(TEST_MATERIAL, 24, student_entry_id=57),
            ("42", {"registration": "secret-value", "context": "c"}),
        )
        self.assertEqual(events, [24, 57])
        self.assertIn("ID выдачи ученику", str(client.launch_trace))
        self.assertNotIn("secret-value", str(client.launch_trace))

    async def test_resolves_json_from_school_launcher_url_endpoint(self):
        launcher = "https://school.mos.ru/api/launcher/v1/launch?" + urlencode({"activity_url": TEST_URL})
        challenge = "/exam/challenge/42?registration=r&context=c"
        requested = []

        class FakeResponse:
            def __init__(self, status, headers=None, raw=b""):
                self.status, self.headers, self.raw = status, headers or {}, raw
                self.content = self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def iter_chunked(self, size):
                yield self.raw[:8]
                yield self.raw[8:]

        outcomes = iter([
            FakeResponse(302, {"Location": launcher}),
            FakeResponse(200, raw=b"<html>Launch page</html>"),
            FakeResponse(200, raw=json.dumps({"url": challenge}).encode()),
        ])

        def fake_get(url, **settings):
            requested.append(url)
            self.assertFalse(settings["allow_redirects"])
            return next(outcomes)

        client = NativeTest(SimpleNamespace(get=fake_get), "test token", 789)
        self.assertEqual(await client.resolve(TEST_MATERIAL, 24), ("42", {"registration": "r", "context": "c"}))
        self.assertTrue(requested[-1].startswith("https://school.mos.ru/api/launcher/v1/url?"))


class LibraryProfileTests(IsolatedAsyncioTestCase):
    def library_session(self, callback, refreshed):
        class FakeResponse:
            status = 200

            def __init__(self, value=None, location=None):
                self.value = value
                self.headers = {"Location": location} if location else {}
                if location:
                    self.status = 302

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def text(self):
                return json.dumps(self.value)

        def fake_get(url, **settings):
            if urlsplit(url).path.endswith("/authorize"):
                state = parse_qs(urlsplit(url).query)["state"][0]
                return FakeResponse(location=f"https://uchebnik.mos.ru/authenticate?state={state}&code=example")
            self.assertEqual(settings["headers"]["Profile-Id"], "789")
            return FakeResponse(callback)

        def fake_post(url, **settings):
            headers = settings["headers"]
            self.assertEqual(headers["Profile-Id"], "789")
            self.assertEqual(json.loads(headers["Profile"]), {"id": 789, "type": "student"})
            self.assertNotIn("Authorization", headers)
            return FakeResponse(refreshed)

        return SimpleNamespace(get=fake_get, post=Mock(side_effect=fake_post))

    def token(self, claims):
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"header.{body}.signature"

    async def test_refreshes_callback_session_for_selected_student(self):
        wrong = {"accessTokenEom": self.token({}), "profileId": 123}
        selected = self.token({"prf": [{"id": "789", "type": "student"}]})
        session = self.library_session(wrong, selected)
        client = NativeTest(session, "diary token", 789)
        await client.authenticate()
        session.post.assert_called_once()
        self.assertEqual(client.library_token, selected)

    async def test_keeps_callback_session_when_profile_matches(self):
        selected = self.token({})
        session = self.library_session({"accessTokenEom": selected, "profileId": 789}, None)
        client = NativeTest(session, "diary token", 789)
        await client.authenticate()
        session.post.assert_not_called()
        self.assertEqual(client.library_token, selected)

    async def test_uses_library_profile_for_same_student_account(self):
        token = self.token({"usr": "456", "prf": [{"id": 123, "type": "student"}]})
        session = self.library_session({"accessTokenEom": token, "profileId": "123"}, None)
        client = NativeTest(session, "diary token", 789, student_account_id=456)
        await client.authenticate()
        session.post.assert_not_called()
        self.assertEqual(client.school_headers()["Profile-Id"], "789")
        self.assertEqual(client.library_headers()["Profile-Id"], "123")
        self.assertEqual(json.loads(client.library_headers()["Profile"]), {"id": 123, "type": "student"})

    async def test_different_library_profile_requires_same_account_and_explicit_student_role(self):
        for account, role in (("900", "student"), ("456", "agent")):
            with self.subTest(account=account, role=role):
                token = self.token({"usr": account, "prf": [{"id": 123, "type": role}]})
                response = {"accessTokenEom": token, "profileId": "123"}
                client = NativeTest(self.library_session(response, response), "diary token", 789, student_account_id=456)
                with self.assertRaisesRegex(SolverError, "другой профиль"):
                    await client.authenticate()
                self.assertEqual(client.library_token, "")

    async def test_rejects_other_and_unconfirmed_profiles_after_refresh(self):
        for profile in (123, None):
            with self.subTest(profile=profile):
                response = {"accessTokenEom": self.token({}), "profileId": profile}
                client = NativeTest(self.library_session(response, response), "diary token", 789)
                message = "другой профиль" if profile else "не подтвердила профиль"
                with self.assertRaisesRegex(SolverError, message):
                    await client.authenticate()
                self.assertEqual(client.library_token, "")


class NativeWorkflowTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "state.db")
        self.addCleanup(self.store.close)
        self.client = NativeTest(None, "test token", 789)
        self.client.resolve = AsyncMock(return_value=("42", {
            "actor": "foo", "activityId": "bar", "registration": "baz", "context": "qux",
        }))
        self.client.authenticate = AsyncMock()
        self.solver = SimpleNamespace(vision=True, solve=AsyncMock(
            return_value='[{"id":"q1","choices":[1]},{"id":"q2","text":"5"}]',
        ))

    async def test_solve_command_saves_all_answers_and_finishes_only_its_active_attempt(self):
        task = Homework("Алгебра", "2026-12-11", "", entry_id=24,
                        digital_materials=[DigitalMaterial("Тест", TEST_URL)])
        self.store.record(TEST_SCOPE, Snapshot(homework={"24": task}))
        telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), call=AsyncMock())
        menu = ChatMenu(telegram, 456, self.store, MonitorStatus(scope=TEST_SCOPE), 15, self.solver)
        menu.diary_access = lambda: "test token"
        self.client.exam = AsyncMock(side_effect=[
            {"assignment": {"assignment_context_id": 9}}, ATTEMPT, None, None,
            {"last_attempt_id": 88}, None, {"attempt_info": {"got_score": 2, "max_score": 2}},
        ])
        with patch("mesh_bot.menu.NativeTest", return_value=self.client):
            await menu.handle(f"/solve {TEST_URL}")
            await menu.solver_task
        self.assertIn("Баллы: 2 из 2", telegram.send.await_args.args[1])
        paths = [call.args[1] for call in self.client.exam.await_args_list]
        self.assertEqual(paths, [
            "/challenge/42/assignments/my", "/challenge/42/start-attempt",
            "/challenge/task/answer", "/challenge/task/answer", "/challenge/42/info",
            "/challenge/42/complete_attempt", "/challenge/42/attempt/88/result",
        ])
        form = self.client.exam.await_args_list[2].kwargs["data"]
        data = json.loads(form._fields[0][2])
        self.assertEqual(data["answer"]["id"], "b")
        self.solver.solve.assert_awaited_once()
        self.assertNotIn("registration", self.solver.solve.await_args.args[0])
        repeated = await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE)
        self.assertIn("уже приняла", repeated)
        self.assertEqual(self.client.exam.await_count, 7)

    async def test_link_drafts_answers_and_subsequent_submit_reuses_attempt(self):
        self.client.exam = AsyncMock(side_effect=[
            {"assignment": {"assignment_context_id": 9}}, ATTEMPT,
        ])
        message = await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE, draft_only=True)
        self.assertIn("1. вариант 2 — 4", message)
        self.assertIn("2. 5", message)
        self.assertEqual(self.client.exam.await_count, 2)
        self.assertEqual(self.store.get_cdz(TEST_SCOPE, f"24:{TEST_MATERIAL}"), ("drafted", 88))
        cached = await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE, draft_only=True)
        self.assertEqual(cached, message)
        self.assertEqual(self.client.exam.await_count, 2)
        self.client.exam = AsyncMock(side_effect=[
            {"assignment": {"assignment_context_id": 9}}, {"last_attempt_id": 88},
            None, None, {"last_attempt_id": 88}, None, {"attempt_info": {"got_score": 2, "max_score": 2}},
        ])
        submitted = await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE)
        self.assertIn("Баллы: 2 из 2", submitted)
        paths = [call.args[1] for call in self.client.exam.await_args_list]
        self.assertNotIn("/challenge/42/start-attempt", paths)
        self.assertIn("/challenge/42/complete_attempt", paths)
        self.solver.solve.assert_awaited_once()

    async def test_cdz_link_must_match_private_diary_and_never_uses_pasted_parameters(self):
        original = "https://uchebnik.mos.ru/exam/challenge/42?registration=diary-reg&context=diary-ctx"
        task = Homework(
            "Алгебра", "2026-12-11", "", entry_id=24,
            digital_materials=[DigitalMaterial("Тест", TEST_URL, original)],
        )
        self.store.record(TEST_SCOPE, Snapshot(homework={"24": task}))
        telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), call=AsyncMock())
        menu = ChatMenu(telegram, 456, self.store, MonitorStatus(scope=TEST_SCOPE), 15, self.solver)
        menu.diary_access = lambda: "test token"
        menu.submit_native = AsyncMock()
        unknown = original.replace("/42?", "/99?")
        await menu.handle(f"/solve {unknown}")
        menu.submit_native.assert_not_awaited()
        self.assertIn("Этой ссылки нет", telegram.send.await_args.args[1])
        pasted = original.replace("diary-reg", "unknown-reg")
        await menu.handle(pasted)
        menu.submit_native.assert_not_awaited()
        self.assertIn("draft_hw:24:0", str(telegram.send.await_args.args[2]))
        await menu.handle(f"/solve {pasted}")
        await menu.solver_task
        menu.submit_native.assert_awaited_once_with(
            TEST_MATERIAL, 24, 789, "test token", TEST_SCOPE, assigned_url=original,
        )

    async def test_link_matches_own_diary_material_by_context_hint(self):
        task = Homework(
            "Алгебра", "2026-12-11", "", entry_id=24,
            digital_materials=[DigitalMaterial("Тест", TEST_URL)],
        )
        self.store.record(TEST_SCOPE, Snapshot(homework={"24": task}))
        telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), call=AsyncMock())
        menu = ChatMenu(telegram, 456, self.store, MonitorStatus(scope=TEST_SCOPE), 15, self.solver)
        menu.diary_access = lambda: "test token"
        menu.submit_native = AsyncMock()
        pasted = pasted_test_link()
        await menu.handle(f"/solve {pasted_test_link(material='99999')}")
        menu.submit_native.assert_not_awaited()
        await menu.handle(pasted)
        markup = telegram.send.await_args.args[2]
        self.assertNotIn("context=", str(markup))
        data = markup["inline_keyboard"][0][0]["callback_data"]
        callback = {
            "data": data, "id": "test-callback", "from": {"id": 456},
            "message": {"chat": {"type": "private", "id": 456}},
        }
        await menu.handle_callback(callback)
        await menu.solver_task
        menu.submit_native.assert_awaited_once_with(
            TEST_MATERIAL, 24, 789, "test token", TEST_SCOPE,
            draft_only=True, pasted_url=pasted_assignment_hint(pasted)[0],
        )

    async def test_solve_command_keeps_submit_mode_when_selecting_an_assignment(self):
        pasted = pasted_test_link()
        tasks = {str(entry): Homework(
            "Алгебра", "2026-12-11", "", entry_id=entry,
            digital_materials=[DigitalMaterial("Тест", TEST_URL, pasted)],
        ) for entry in (24, 25)}
        self.store.record(TEST_SCOPE, Snapshot(homework=tasks))
        telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), call=AsyncMock())
        menu = ChatMenu(telegram, 456, self.store, MonitorStatus(scope=TEST_SCOPE), 15, self.solver)
        menu.diary_access = lambda: "test token"
        menu.submit_native = AsyncMock()
        await menu.handle(f"/solve {pasted}")
        menu.submit_native.assert_not_awaited()
        buttons = telegram.send.await_args.args[2]["inline_keyboard"]
        self.assertEqual(len(buttons), 2)
        button = buttons[0][0]
        self.assertIn("Решить и сдать", button["text"])
        await menu.handle_callback({
            "data": button["callback_data"], "id": "test-callback", "from": {"id": 456},
            "message": {"chat": {"type": "private", "id": 456}},
        })
        await menu.solver_task
        self.assertEqual(menu.submit_native.await_count, 1)
        self.assertFalse(menu.submit_native.await_args.kwargs.get("draft_only", False))

    async def test_pasted_context_from_another_confirmed_assignment_stops_before_start_attempt(self):
        self.client.exam = AsyncMock(return_value={
            "assignment": {"assignment_context_id": 9, "homework_entry_id": 99},
        })
        with self.assertRaisesRegex(SolverError, "другой выдаче"):
            await self.client.run(
                TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE,
                draft_only=True, pasted_url=pasted_assignment_hint(pasted_test_link())[0],
            )
        self.client.exam.assert_awaited_once()
        self.assertIsNone(self.store.get_cdz(TEST_SCOPE, f"24:{TEST_MATERIAL}"))

    async def test_refuses_to_submit_partial_answers(self):
        self.client.exam = AsyncMock(side_effect=[{"assignment": {"assignment_context_id": 9}}, ATTEMPT])
        self.solver.solve.return_value = '[{"id":"q1","choices":[1]}]'
        with self.assertRaisesRegex(SolverError, "не ответил на все"):
            await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE)
        self.assertEqual(self.client.exam.await_count, 2)
        self.assertEqual(self.store.get_cdz(TEST_SCOPE, f"24:{TEST_MATERIAL}"), ("started", 88))

    async def test_does_not_finish_a_different_active_attempt(self):
        self.client.exam = AsyncMock(side_effect=[
            {"assignment": {"assignment_context_id": 9}}, ATTEMPT, None, None, {"last_attempt_id": 99},
        ])
        with self.assertRaisesRegex(SolverError, "не подтвердила"):
            await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE)
        self.assertEqual(self.client.exam.await_count, 5)

    async def test_existing_attempt_is_rechecked_read_only(self):
        key = f"24:{TEST_MATERIAL}"
        self.store.claim_cdz(TEST_SCOPE, key)
        self.store.update_cdz(TEST_SCOPE, key, "finishing", 88)
        self.client.exam = AsyncMock(return_value={"attempt_info": {"complete_attempt": "2026-12-11T12:00:00"}})
        result = await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE)
        self.assertIn("завершена", result)
        self.client.exam.assert_awaited_once()
        self.assertEqual(self.client.exam.await_args.args[:2], ("GET", "/challenge/42/attempt/88/result"))

    async def test_existing_open_attempt_is_resumed_and_submitted(self):
        key = f"24:{TEST_MATERIAL}"
        self.store.claim_cdz(TEST_SCOPE, key)
        self.store.update_cdz(TEST_SCOPE, key, "started", 88)
        active = {"last_attempt_id": 88}
        self.client.exam = AsyncMock(side_effect=[
            active, {"assignment": {"assignment_context_id": 9}}, ATTEMPT, active, None, None,
            active, None, {"attempt_info": {"got_score": 2, "max_score": 2}},
        ])
        result = await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE)
        self.assertIn("№ 88", result)
        self.assertIn("2 из 2", result)
        self.assertEqual(self.store.get_cdz(TEST_SCOPE, key), ("submitted", 88))

    async def test_resume_rejects_different_attempt_before_writing_answers(self):
        key = f"24:{TEST_MATERIAL}"
        self.store.claim_cdz(TEST_SCOPE, key)
        self.store.update_cdz(TEST_SCOPE, key, "started", 88)
        self.client.exam = AsyncMock(side_effect=[
            {"last_attempt_id": 88}, {"assignment": {"assignment_context_id": 9}},
            {**ATTEMPT, "challenge_attempt_id": 99},
        ])
        with self.assertRaisesRegex(SolverError, "Ответы не записаны"):
            await self.client.run(TEST_MATERIAL, 24, self.solver, self.store, TEST_SCOPE)
        self.solver.solve.assert_not_awaited()
        self.assertEqual(self.store.get_cdz(TEST_SCOPE, key), ("started", 88))

    async def test_menu_native_button_stays_in_private_chat(self):
        task = Homework(
            "Алгебра", "2026-12-11", "", entry_id=24,
            digital_materials=[DigitalMaterial("Тест", TEST_URL)],
        )
        self.store.record(TEST_SCOPE, Snapshot(homework={"24": task}))
        preview = digital_homework(self.store.previous(TEST_SCOPE), date(2026, 12, 11), "", True)
        self.assertIn("submit_hw:24:0", str(preview[1]))
        telegram = SimpleNamespace(bot_id="123", send=AsyncMock(), call=AsyncMock())
        menu = ChatMenu(telegram, 456, self.store, MonitorStatus(scope=TEST_SCOPE), 15, self.solver)
        menu.diary_access = lambda: "test token"
        menu.submit_native = AsyncMock()
        callback = {
            "data": "submit_hw:24:0", "id": "cb-1", "message": {"chat": {"type": "private", "id": 456}},
        }
        await menu.handle_callback({**callback, "from": {"id": 789}})
        menu.submit_native.assert_not_awaited()
        await menu.handle_callback({**callback, "from": {"id": 456}})
        await menu.solver_task
        menu.submit_native.assert_awaited_once_with(TEST_MATERIAL, 24, 789, "test token", TEST_SCOPE)
        menu.submit_native.reset_mock()
        await menu.handle_callback({
            **callback, "data": "probe_hw:24:0", "from": {"id": 456},
        })
        await menu.solver_task
        menu.submit_native.assert_awaited_once_with(TEST_MATERIAL, 24, 789, "test token", TEST_SCOPE, probe=True)
