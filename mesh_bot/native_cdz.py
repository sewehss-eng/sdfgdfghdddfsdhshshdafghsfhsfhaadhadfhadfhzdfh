import asyncio
import base64
import json
import math
import re
import secrets
from collections import deque
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import aiohttp

from .ai import Solver, SolverError
from .core import Store
from .digital import MATERIAL_ID, assigned_launch_url, diary_image_url, official_material_url
from .fill import FILL_INSTRUCTIONS, parse_answers, photo_sheet
from .services import homework_text

SCHOOL = "https://school.mos.ru"
LIBRARY = "https://uchebnik.mos.ru"
EXAM = "/webtests/exam/rest/secure"
SUPPORTED = {
    "answer/single": "one",
    "answer/multiple": "many",
    "answer/string": "text",
    "answer/number": "text",
    "answer/free": "text",
    "answer/groups": "match",
    "answer/match": "match",
}
MATCH_SOURCE_TYPES = {"answer/groups": "option_type/group", "answer/match": "option_type/match/source"}
MATCH_INSTRUCTIONS = (
    ' Для match верни {"id":"q1","matches":[[0,2],[1]]}. Внешний массив соответствует '
    'порядку groups, каждый внутренний массив содержит индексы объектов из options, начиная с нуля. '
    'Если multiple_per_group равно false, у каждой строки один объект, без повторного использования. '
    'Если оно равно true, у строки может быть несколько объектов или ни одного. '
    'Учитывай смысл задания при распределении объектов.'
)


def material_id(url: str | None) -> str | None:
    if not (safe := official_material_url(url)):
        return None
    if urlsplit(safe).netloc == "school.mos.ru":
        safe = parse_qs(urlsplit(safe).query)["activity_url"][0]
    match = re.fullmatch(rf"/cms/materials/({MATERIAL_ID})/launch/?", urlsplit(safe).path, re.I)
    return match[1] if match else None


def challenge_from(target: str):
    try:
        parts = urlsplit(target)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != "uchebnik.mos.ru" or parts.fragment:
        return None
    match = re.fullmatch(r"/exam/challenge/([0-9]{1,18})/?", parts.path)
    if not match:
        return None
    try:
        fields = parse_qs(parts.query, max_num_fields=40)
    except ValueError:
        return None
    keys = ("actor", "activityId", "registration", "context")
    if any(len(fields.get(key, [])) != 1 for key in ("registration", "context")):
        return None
    if any(len(fields.get(key, [])) > 1 for key in ("actor", "activityId")):
        return None
    values = {key: fields[key][0] for key in keys if key in fields}
    return match[1], values


def trusted_launcher(url: str) -> bool:
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "school.mos.ru" or parts.path not in {
            "/api/launcher/v1/launch", "/api/launcher/v1/url",
        }:
            return False
        args = parse_qs(parts.query, max_num_fields=24)
        values = args.get("activity_url", [])
        if len(values) != 1:
            return False
        activity = urlsplit(values[0])
    except ValueError:
        return False
    return activity.scheme == "https" and activity.netloc == "uchebnik.mos.ru" and bool(
        re.fullmatch(rf"/(?:exam/challenge/[0-9]{{1,18}}|cms/materials/{MATERIAL_ID}/launch)/?", activity.path, re.I)
    )


def launcher_challenge(url: str):
    if not trusted_launcher(url):
        return None
    outer = parse_qs(urlsplit(url).query)
    inner = urlsplit(outer["activity_url"][0])
    try:
        fields = parse_qs(inner.query, max_num_fields=40)
    except ValueError:
        return None
    for key in ("actor", "activityId", "registration", "context"):
        if key in outer:
            if key in fields and fields[key] != outer[key]:
                return None
            fields[key] = outer[key]
    return challenge_from(inner._replace(query=urlencode(fields, doseq=True)).geturl())


def positive_integer(value: object) -> int | None:
    if type(value) is int and 0 < value < 10**18:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,17}", value):
        return int(value)
    return None


class MetaRedirect(HTMLParser):
    url = ""

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "meta" and (attributes.get("http-equiv") or "").lower() == "refresh":
            match = re.search(r"\burl\s*=\s*(.+)", attributes.get("content") or "", re.I)
            if match:
                self.url = match[1].strip(" \"'")
        if tag == "a" and not self.url:
            if target := assigned_launch_url(attributes.get("href")):
                self.url = target


def launch_target_type(url: str) -> str:
    if not url:
        return "ссылки нет"
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "некорректная ссылка"
    host = parsed.netloc.lower()
    if host in {"school.mos.ru", "uchebnik.mos.ru", "login.mos.ru", "mos.ru", "www.mos.ru"}:
        if trusted_launcher(url):
            return f"запуск МЭШ, {'с контекстом' if launcher_challenge(url) else 'без готового контекста'}"
        if host == "uchebnik.mos.ru" and parsed.path.startswith("/exam/challenge/"):
            return f"тест Библиотеки, {'контекст есть' if challenge_from(url) else 'контекст неполный'}"
        if parsed.path.startswith("/cms/materials/"):
            return "карточка материала Библиотеки"
        if host == "login.mos.ru" or any(word in parsed.path.lower() for word in ("authorize", "authenticate", "login")):
            return "страница входа"
        return "другая страница МЭШ"
    return "страница стороннего сервиса"


def session_claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return data if isinstance(data, dict) else {}
    except (ValueError, IndexError):
        return {}


@dataclass(frozen=True)
class NativeQuestion:
    task_id: int
    answer_type: str
    question: dict
    option_ids: list[str]
    images: list[str]
    group_ids: tuple[str, ...] = ()

    def display(self, answer: dict) -> str:
        if self.question["kind"] == "text":
            return answer["text"]
        if self.question["kind"] == "match":
            return "; ".join(
                f"{label} → " + ", ".join(self.question["options"][index] for index in indexes)
                for label, indexes in zip(self.question["groups"], answer["matches"], strict=True) if indexes
            )
        return "; ".join(
            f"вариант {index + 1} — {self.question['options'][index]}"
            for index in answer["choices"]
        )

    def encode(self, answer: dict) -> dict:
        value = {"@answer_type": self.answer_type}
        if self.answer_type == "answer/single":
            return {**value, "id": self.option_ids[answer["choices"][0]]}
        if self.answer_type == "answer/multiple":
            return {**value, "ids": [self.option_ids[index] for index in answer["choices"]]}
        if self.question["kind"] == "match":
            matches = {
                group_id: [self.option_ids[index] for index in indexes]
                for group_id, indexes in zip(self.group_ids, answer["matches"], strict=True) if indexes
            }
            if self.answer_type == "answer/groups":
                return {**value, "groups": [
                    {"group_id": group_id, "options_ids": identifiers} for group_id, identifiers in matches.items()
                ]}
            return {**value, "match": matches}
        text = answer["text"]
        if self.answer_type == "answer/number":
            try:
                number = float(text.replace(",", "."))
                if not math.isfinite(number):
                    raise ValueError
            except ValueError:
                raise SolverError("ИИ не вернул число для числового вопроса.") from None
            return {**value, "number": [int(number) if number.is_integer() else number]}
        if self.answer_type == "answer/string":
            return {**value, "string": [text], "caseSensitive": False}
        return {**value, "string": text, "files": []}


def formula_text(value) -> str:
    if not isinstance(value, str):
        raise SolverError("МЭШ вернула формулу без исходного текста.")
    value = value.strip()
    return rf"\({value}\)" if value else ""


def positioned_exam_text(item: dict) -> str | None:
    text = item.get("text")
    content = item.get("content")
    if not isinstance(text, str) or not isinstance(content, list) or not any(
        isinstance(block, dict) and block.get("type") == "content/math" and "position" in block
        for block in content
    ):
        return None

    # The Library uses JavaScript string offsets, measured in UTF-16 code units.
    offsets = {0: 0}
    position = 0
    for index, character in enumerate(text, 1):
        position += 2 if ord(character) > 0xFFFF else 1
        offsets[position] = index

    parts = []
    for block in content:
        index = block.get("position") if isinstance(block, dict) else None
        if type(index) is not int or index not in offsets:
            raise SolverError("МЭШ вернула неверную позицию формулы в тексте.")
        value = block.get("content")
        if block.get("type") == "content/math":
            value = formula_text(value)
        elif block.get("type") != "content/link" or not isinstance(value, str):
            raise SolverError("МЭШ вернула незнакомый блок внутри текста с формулой.")
        parts.append((offsets[index], value))

    result = []
    previous = 0
    for index, value in sorted(parts, key=lambda part: part[0]):
        result.extend((text[previous:index], value))
        previous = index
    result.append(text[previous:])
    return "".join(result).strip()


def blocks_content(blocks) -> tuple[str, list[str]]:
    if not isinstance(blocks, list):
        raise SolverError("МЭШ вернула незнакомый формат условия.")
    texts = []
    photos = []
    for item in blocks:
        if not isinstance(item, dict):
            raise SolverError("МЭШ вернула незнакомый блок в условии.")
        if item.get("type") == "content/math":
            texts.append(formula_text(item.get("content")))
            continue
        media = f"{item.get('type', '')} {item.get('atomic_type', '')}".lower()
        link = item.get("relative_url") or item.get("preview_url") or item.get("url")
        if "image" in media or "picture" in media:
            safe = diary_image_url(urljoin(LIBRARY, link)) if isinstance(link, str) else None
            if not safe or urlsplit(safe).netloc != "uchebnik.mos.ru":
                raise SolverError("Изображение из вопроса недоступно через Библиотеку МЭШ.")
            photos.append(safe)
        elif any(kind in media for kind in ("video", "audio", "iframe", "table", "canvas")):
            raise SolverError("Этот тест содержит интерактивный или мультимедийный вопрос.")
        else:
            if (plain := positioned_exam_text(item)) is not None:
                texts.append(plain)
                continue
            text = item.get("text") or item.get("content")
            if not isinstance(text, str) or not text.strip():
                raise SolverError("МЭШ вернула блок вопроса, который бот не может прочитать.")
            embedded: list[str] = []
            plain, _ = homework_text(text, embedded)
            if embedded:
                raise SolverError("В условии есть встроенное изображение неподдерживаемого формата.")
            if plain:
                texts.append(plain)
    return "\n".join(texts), photos


def attempt_questions(payload: dict) -> list[NativeQuestion]:
    groups = payload.get("challenge_test_groups")
    if not isinstance(groups, list) or not groups:
        raise SolverError("МЭШ не вернула вопросы попытки.")
    tasks = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("challenge_tasks"), list):
            raise SolverError("МЭШ вернула незнакомый формат теста.")
        tasks.extend(group["challenge_tasks"])
    if not 1 <= len(tasks) <= 24:
        raise SolverError("Этот тест выходит за поддерживаемый размер — от 1 до 24 вопросов.")
    result = []
    seen = set()
    for task in tasks:
        task_id = positive_integer(task.get("id")) if isinstance(task, dict) else None
        if task_id is None or task_id in seen:
            raise SolverError("МЭШ вернула неполный список вопросов.")
        seen.add(task_id)
        previous = task.get("user_answer")
        if isinstance(previous, dict) and any(
            value for key, value in previous.items() if key not in {"@answer_type", "type", "caseSensitive"}
        ):
            raise SolverError("В попытке уже есть введённые ответы. Продолжи её в МЭШ.")
        answer = task.get("answer") or {}
        kind = (answer.get("answer.type") or answer.get("type") or answer.get("@answer_type")) if isinstance(answer, dict) else None
        if not isinstance(kind, str) or kind not in SUPPORTED:
            code = f" ({kind})" if isinstance(kind, str) and re.fullmatch(r"answer/[a-z_/]{1,60}", kind) else ""
            number = len(result) + 1
            raise SolverError(f"Вопрос № {number} использует неподдерживаемый формат{code}. Продолжи попытку в МЭШ.")
        prompt, images = blocks_content(task.get("question_elements"))
        option_ids = []
        options = []
        group_ids = []
        group_labels = []
        if SUPPORTED[kind] != "text":
            raw_options = answer.get("options")
            maximum = 30 if kind in MATCH_SOURCE_TYPES else 15
            if not isinstance(raw_options, list) or not 2 <= len(raw_options) <= maximum:
                raise SolverError("МЭШ не вернула варианты ответа.")
            for option in raw_options:
                if not isinstance(option, dict) or type(option.get("id")) not in (str, int):
                    raise SolverError("МЭШ вернула вариант ответа без идентификатора.")
                label = positioned_exam_text(option)
                pictures = []
                if label is None:
                    content, pictures = blocks_content(option.get("content") or [])
                    label = str(option.get("text") or content)
                if len(label) > 500 and r"\(" in label:
                    raise SolverError("Формула в варианте ответа слишком длинная.")
                label = label[:500]
                if pictures:
                    label += " [рисунки " + ", ".join(str(i) for i in range(len(images) + 1, len(images) + len(pictures) + 1)) + "]"
                    images.extend(pictures)
                if not label.strip():
                    raise SolverError("Один из вариантов ответа не загрузился.")
                option_type = option.get("type") or option.get("option.type")
                if kind in MATCH_SOURCE_TYPES and option_type == MATCH_SOURCE_TYPES[kind]:
                    group_ids.append(str(option["id"]))
                    group_labels.append(label)
                else:
                    option_ids.append(str(option["id"]))
                    options.append(label)
            if len(set(option_ids + group_ids)) != len(raw_options):
                raise SolverError("Идентификаторы вариантов ответа повторяются.")
            if kind in MATCH_SOURCE_TYPES and not (group_ids and option_ids):
                raise SolverError("МЭШ не вернула обе колонки задания на соответствие.")
        if not (prompt or images) or len(prompt) > 5000 or len(images) > 4:
            raise SolverError("Условие этого вопроса не удалось прочитать полностью.")
        question = {"id": f"q{len(result) + 1}", "kind": SUPPORTED[kind], "prompt": prompt, "options": options}
        if kind in MATCH_SOURCE_TYPES:
            question.update(groups=group_labels, multiple_per_group=kind == "answer/groups")
        result.append(NativeQuestion(task_id, kind, question, option_ids, images, tuple(group_ids)))
    return result


class NativeTest:
    def __init__(
        self, http: aiohttp.ClientSession, diary_token: str, profile: int, *, student_account_id: int | None = None,
    ):
        self.http = http
        self.diary_token = diary_token
        self.profile = profile
        self.student_account_id = student_account_id
        self.library_profile = profile
        self.library_token = ""
        self.user_id = ""
        self.referer = f"{LIBRARY}/exam/"
        self.launch_trace: list[str] = []

    def school_headers(self):
        return {
            "Authorization": f"Bearer {self.diary_token}", "Profile-Id": str(self.profile),
            "Auth-Token": self.diary_token, "Client-Type": "diary-mobile",
            "X-Mes-Subsystem": "familymp", "X-Mes-Role": "student",
        }

    def library_headers(self):
        headers = {
            "Profile-Id": str(self.library_profile),
            "Profile": json.dumps({"id": self.library_profile, "type": "student"}),
            "X-Mes-Subsystem": "testw", "Origin": LIBRARY, "Referer": self.referer,
        }
        if self.library_token:
            headers["Authorization"] = f"Bearer {self.library_token}"
        if self.user_id:
            headers["User-Id"] = self.user_id
        return headers

    async def resolve(
        self, material: str | None, entry_id: int, *,
        student_entry_id: int | None = None, assigned_url: str | None = None, pasted_url: str | None = None,
    ):
        self.launch_trace.clear()
        visited: set[str] = set()
        if original := assigned_launch_url(pasted_url, allow_wrapper=False):
            self.launch_trace.append(f"Ссылка из чата · {launch_target_type(original)}")
            if result := challenge_from(original):
                return result
        if original := assigned_launch_url(assigned_url):
            self.launch_trace.append(f"Ссылка из дневника · {launch_target_type(original)}")
            result = await self.follow_launch(original, visited)
            if result:
                return result
        if material:
            ids = [("ID задания", entry_id)]
            if student_entry_id and student_entry_id != entry_id:
                ids.append(("ID выдачи ученику", student_entry_id))
            for label, assignment_id in ids:
                async with self.http.get(
                    f"{SCHOOL}/api/ej/partners/v1/homeworks/launch", allow_redirects=False,
                    headers=self.school_headers(), cookies={"aupd_token": self.diary_token},
                    params={"material_id": material, "homework_entry_id": assignment_id},
                ) as response:
                    initial, kind = await self.launch_location(response)
                    location = self.absolute_launch(initial)
                    self.launch_trace.append(
                        f"{label} · HTTP {response.status} · {kind} · {launch_target_type(location)}"
                    )
                if result := await self.follow_launch(location, visited):
                    return result
        if not self.launch_trace:
            self.launch_trace.append("Дневник не передал данные запуска этого материала.")
        details = "\n".join(self.launch_trace)
        raise SolverError(f"У назначенного теста нет подтверждённой ссылки запуска. Попытка не запускалась.\n\n{details}")

    async def follow_launch(self, initial: str, visited: set[str]):
        candidates = deque([initial])
        while candidates and len(visited) < 10:
            location = candidates.popleft()
            if not location or location in visited:
                continue
            visited.add(location)
            if ready := challenge_from(location) or launcher_challenge(location):
                return ready
            if not trusted_launcher(location):
                continue
            async with self.http.get(
                location, headers=self.school_headers(), cookies={"aupd_token": self.diary_token},
                allow_redirects=False,
            ) as response:
                target, kind = await self.launch_location(response)
                next_location = self.absolute_launch(target, location)
                stage = "Запуск" if urlsplit(location).path.endswith("/launch") else "Адрес запуска"
                self.launch_trace.append(f"{stage} · HTTP {response.status} · {kind} · {launch_target_type(next_location)}")
            if next_location:
                candidates.appendleft(next_location)
            parsed = urlsplit(location)
            if parsed.path == "/api/launcher/v1/launch":
                candidates.append(parsed._replace(path="/api/launcher/v1/url").geturl())
        return None

    @staticmethod
    def absolute_launch(value: str, base: str = SCHOOL) -> str:
        if not value:
            return ""
        try:
            return urljoin(LIBRARY if value.startswith("/exam/challenge/") else base, value)
        except ValueError:
            return ""

    @staticmethod
    async def launch_location(response) -> tuple[str, str]:
        if 200 <= response.status < 400 and response.headers.get("Location"):
            return response.headers["Location"].strip(), "заголовок Location"
        if response.status != 200 and not 300 <= response.status < 400:
            return "", "ответ без ссылки"
        data = bytearray()
        async for part in response.content.iter_chunked(16 * 1024):
            data.extend(part)
            if len(data) > 256 * 1024:
                return "", "ответ слишком большой"
        raw = data.decode("utf-8", errors="replace").strip()
        if raw.startswith("<"):
            reader = MetaRedirect()
            reader.feed(raw)
            return reader.url, "HTML"
        try:
            body = json.loads(raw)
            kind = "JSON"
        except ValueError:
            body = raw
            kind = "текст" if raw else ("перенаправление без Location" if response.status >= 300 else "пустой ответ")
        if isinstance(body, dict):
            direct = body.get("url") or body.get("link") or body.get("redirect_url") or body.get("launch_url")
            nested = body.get("data") or body.get("result")
            if not direct and isinstance(nested, dict):
                direct = nested.get("url") or nested.get("link") or nested.get("redirect_url") or nested.get("launch_url")
            body = direct or (nested if isinstance(nested, str) else "")
        # A plain response is a link only when it looks like one.
        return (body.strip() if isinstance(body, str) and body.strip().startswith(("https://", "/")) else ""), kind

    async def authenticate(self):
        state = secrets.token_hex(16)
        query = urlencode({
            "client_id": "library", "scope": "email phone profile oic_given_name oic_family_name oic_middle_name oic_birthdate",
            "response_type": "code", "response_mode": "query", "state": state,
            "redirect_uri": f"{LIBRARY}/authenticate?backurl=%2Fexam%2F&role=student&rgn=77",
        })
        url = f"{SCHOOL}/v1/oauth/sudir/authorize?{query}"
        code = ""
        for _ in range(8):
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.netloc not in {"school.mos.ru", "uchebnik.mos.ru"}:
                break
            if parts.netloc == "uchebnik.mos.ru" and parts.path == "/authenticate":
                query_values = parse_qs(parts.query)
                if query_values.get("state") == [state]:
                    code = query_values.get("code", [""])[0]
                break
            headers = self.school_headers() if parts.netloc == "school.mos.ru" else {}
            cookies = {"aupd_token": self.diary_token} if headers else {}
            async with self.http.get(url, headers=headers, cookies=cookies, allow_redirects=False) as response:
                if not 200 <= response.status < 400:
                    break
                next_url = response.headers.get("Location")
                if not next_url and response.content_type == "text/html":
                    reader = MetaRedirect()
                    reader.feed((await response.content.read(256 * 1024)).decode("utf-8", errors="replace"))
                    next_url = reader.url
            if not next_url:
                break
            url = urljoin(url, next_url)
        if not code:
            raise SolverError("Mos ID не подтвердила вход в Библиотеку МЭШ из текущей сессии.")
        async with self.http.get(
            f"{LIBRARY}/acl/api/session/v2/callback", allow_redirects=False,
            params={"state": state, "code": code, "rgn": "77", "aupd_current_role": "student"},
            headers=self.library_headers(),
        ) as response:
            if not 200 <= response.status < 300:
                raise SolverError("Библиотека МЭШ не подтвердила сессию ученика.")
            raw = (await response.text()).strip()
        token, profile = self.read_library_token(raw)
        claims = session_claims(token)
        library_profile, profile_error = self.confirm_library_profile(profile, claims)
        if library_profile is None:
            async with self.http.post(
                f"{LIBRARY}/acl/api/session/v2/refresh", data="null", allow_redirects=False,
                headers={**self.library_headers(), "Content-Type": "application/json"},
            ) as response:
                if 200 <= response.status < 300:
                    refreshed_token, refreshed_profile = self.read_library_token(await response.text())
                    if refreshed_token:
                        token = refreshed_token
                        claims = session_claims(token)
                        library_profile, profile_error = self.confirm_library_profile(refreshed_profile, claims)
        if not token:
            raise SolverError("Библиотека МЭШ не предоставила доступ к тестам.")
        if library_profile is None:
            raise SolverError(profile_error)
        self.library_profile = library_profile
        self.library_token = token
        user = str(claims.get("usr") or claims.get("sub") or "")
        self.user_id = user if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", user) else ""

    def confirm_library_profile(self, profile, claims: dict) -> tuple[int | None, str]:
        profiles = claims.get("prf")
        student_ids = set()
        if isinstance(profiles, list):
            student_ids = {
                str(item["id"]) for item in profiles
                if isinstance(item, dict) and item.get("type") == "student" and item.get("id") is not None
            }
        if profile is not None and profile != "":
            if str(profile) == str(self.profile):
                return self.profile, ""
            library_profile = positive_integer(profile)
            # The Diary and the Library use different profile IDs for the same student account.
            if (library_profile is not None and str(profile) in student_ids and self.student_account_id is not None
                    and str(claims.get("usr")) == str(self.student_account_id)):
                return library_profile, ""
            return None, "Библиотека МЭШ вернула другой профиль ученика."
        if str(self.profile) in student_ids:
            return self.profile, ""
        if student_ids:
            return None, "Библиотека МЭШ вернула другой профиль ученика."
        return None, "Библиотека МЭШ не подтвердила профиль выбранного ученика."

    @staticmethod
    def read_library_token(raw: str):
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw.strip()
        token = value.get("accessTokenEom") if isinstance(value, dict) else value
        profile = value.get("profileId") if isinstance(value, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
            return "", None
        return token, profile

    async def exam(self, method: str, path: str, description: str, read: bool = True, **kwargs):
        async with self.http.request(
            method, LIBRARY + EXAM + path, headers=self.library_headers(),
            allow_redirects=False, **kwargs,
        ) as response:
            if not 200 <= response.status < 300:
                raise SolverError(f"{description} (HTTP {response.status}).")
            if not read:
                return None
            try:
                data = await response.json(content_type=None)
            except ValueError:
                raise SolverError("Библиотека МЭШ вернула неожиданный ответ.") from None
            if not isinstance(data, dict):
                raise SolverError("Библиотека МЭШ вернула неожиданный формат.")
            return data

    async def read_photo(self, url: str) -> bytes:
        async with self.http.get(
            url, headers=self.library_headers(), allow_redirects=False,
        ) as response:
            maximum = 3 * 1024 * 1024
            if response.status != 200 or (response.content_length or 0) > maximum:
                raise SolverError("Не удалось скачать изображение вопроса.")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > maximum:
                    raise SolverError("Изображение вопроса слишком большое.")
            return bytes(data)

    async def solve_questions(self, questions: list[NativeQuestion], solver: Solver):
        answers = {}
        # Text questions share one call per eight. Illustrated questions get a separate call.
        text_questions = [item for item in questions if not item.images]
        groups = [text_questions[index:index + 8] for index in range(0, len(text_questions), 8)]
        groups.extend([[item] for item in questions if item.images])
        if not solver.vision and any(item.images for item in questions):
            raise SolverError("В тесте есть изображения. Для решения нужна модель с поддержкой фото и AI_VISION=1.")
        semaphore = asyncio.Semaphore(3)

        async def solve_group(group):
            async with semaphore:
                data = {}
                photos = []
                for item in group:
                    question = dict(item.question)
                    if item.images:
                        pictures = await asyncio.gather(*(self.read_photo(url) for url in item.images))
                        tags = [f"{question['id']} image {index + 1}" for index in range(len(pictures))]
                        question["image_labels"] = tags
                        photos.extend(zip(tags, pictures))
                    data[question["id"]] = question
                sheet = await asyncio.to_thread(photo_sheet, photos)
                instructions = FILL_INSTRUCTIONS
                if any(question["kind"] == "match" for question in data.values()):
                    instructions += MATCH_INSTRUCTIONS
                result = await solver.solve(
                    json.dumps(list(data.values()), ensure_ascii=False), sheet, instructions=instructions,
                )
                return parse_answers(result, data)

        jobs = await asyncio.gather(*(solve_group(group) for group in groups), return_exceptions=True)
        for job in jobs:
            if isinstance(job, BaseException):
                raise job
            answers.update((answer["id"], answer) for answer in job)
        if len(answers) != len(questions):
            raise SolverError("ИИ не ответил на все вопросы. Бот оставил попытку незавершённой.")
        return [
            (item.task_id, item.encode(answers[item.question["id"]]), item.display(answers[item.question["id"]]))
            for item in questions
        ]

    async def run(
        self, material: str | None, entry_id: int, solver: Solver, store: Store, scope: str, *,
        student_entry_id: int | None = None, assigned_url: str | None = None,
        draft_only: bool = False, pasted_url: str | None = None,
    ) -> str:
        if material:
            key = f"{entry_id}:{material}"
        else:
            original = assigned_launch_url(assigned_url)
            choice = (challenge_from(original) or launcher_challenge(original)) if original else None
            if choice is None:
                raise SolverError("МЭШ не передала идентификатор назначенного теста.")
            key = f"{entry_id}:challenge-{choice[0]}"
        previous = store.get_cdz(scope, key)
        draft = store.get_cdz_draft(scope, key) if previous and (draft_only or previous[0] == "drafted") else None
        if draft_only and draft:
            return draft["message"]
        if previous:
            state, attempt = previous
            if state == "submitted":
                return f"МЭШ уже приняла завершение попытки № {attempt}."
            if attempt is None:
                raise SolverError("Бот уже запрашивал запуск. МЭШ не вернула номер попытки.")
        if previous and previous[0] == "drafted" and draft:
            # Sending a saved draft only needs the challenge and active attempt, not its launch URL.
            challenge, context = draft["challenge"], {}
        else:
            options = {"pasted_url": pasted_url} if pasted_url else {}
            challenge, context = await self.resolve(
                material, entry_id, student_entry_id=student_entry_id, assigned_url=assigned_url, **options,
            )
        self.referer = f"{LIBRARY}/exam/challenge/{challenge}"
        await self.authenticate()
        path = f"/challenge/{challenge}"
        resume_attempt = None
        if previous and previous[0] != "drafted":
            state, attempt = previous
            if state == "started":
                info = await self.exam("GET", f"{path}/info", "Не удалось проверить открытую попытку")
                if positive_integer(info.get("last_attempt_id")) == attempt:
                    resume_attempt = attempt
            if resume_attempt is None:
                result = await self.exam("GET", f"{path}/attempt/{attempt}/result", "Не удалось проверить прошлую попытку")
                summary = result.get("attempt_info")
                if isinstance(summary, dict) and summary.get("complete_attempt"):
                    store.update_cdz(scope, key, "submitted", attempt)
                    return f"✅ МЭШ подтвердила, что попытка № {attempt} завершена."
                return f"МЭШ пока не подтвердила завершение попытки № {attempt}."
        assigned = await self.exam("GET", f"{path}/assignments/my", "Не удалось проверить назначение")
        assignment = assigned.get("assignment")
        context_id = positive_integer(assignment.get("assignment_context_id")) if isinstance(assignment, dict) else None
        if context_id is None:
            raise SolverError("Библиотека МЭШ не подтвердила назначение на этот профиль.")
        if pasted_url:
            actual_entry = positive_integer(assignment.get("homework_entry_id"))
            actual_student = positive_integer(assignment.get("homework_entry_student_id"))
            expected = {entry_id, student_entry_id}
            if any(value is not None and value not in expected for value in (actual_entry, actual_student)):
                raise SolverError("Ссылка относится к другой выдаче задания. Попытка не запускалась.")
        attempt_id = None
        try:
            if previous and resume_attempt is None:
                attempt_id = previous[1]
                if not draft or draft["challenge"] != challenge or draft["context_id"] != context_id:
                    raise SolverError("Сохранённое решение относится к другому назначению.")
                active = await self.exam("GET", f"{path}/info", "Не удалось проверить сохранённую попытку")
                if positive_integer(active.get("last_attempt_id")) != attempt_id:
                    raise SolverError("МЭШ не подтвердила активную попытку для сохранённого решения.")
                answers = draft["answers"]
            else:
                actor = context.get("actor")
                if not actor:
                    if not self.user_id.isascii() or not self.user_id.isdecimal():
                        raise SolverError("Библиотека МЭШ не подтвердила участника попытки. Попытка не запускалась.")
                    actor = json.dumps({"objectType": "Agent", "account": {"name": f"77:{self.user_id}"}})
                if resume_attempt is None and not store.claim_cdz(scope, key):
                    raise SolverError("По этому заданию уже есть запуск.")
                start = {
                    "actorParam": actor, "registrationParam": context["registration"],
                    "activityIdParam": context.get("activityId") or self.referer, "context": context["context"],
                    "contextCorrupted": False,
                    "resultOverviewUrl": f"{LIBRARY}/exam/challenge/{challenge}/attempt/{{attemptId}}",
                    "resultManagementUrl": f"{LIBRARY}/exam/challenge/{challenge}/context/{{assignmentContextId}}/attempt/{{attemptId}}",
                }
                attempt = await self.exam("POST", f"{path}/start-attempt", "Не удалось начать попытку", json=start)
                returned_attempt = positive_integer(attempt.get("challenge_attempt_id"))
                if resume_attempt is not None and returned_attempt != resume_attempt:
                    raise SolverError(f"МЭШ не вернула открытую попытку № {resume_attempt}. Ответы не записаны.")
                attempt_id = returned_attempt
                if attempt_id is None:
                    raise SolverError("МЭШ не вернула идентификатор попытки.")
                store.update_cdz(scope, key, "started", attempt_id)
                attempt_context = positive_integer(attempt.get("assignment_context_id"))
                if attempt_context is not None and attempt_context != context_id:
                    raise SolverError("Назначение попытки изменилось.")
                answers = await self.solve_questions(attempt_questions(attempt), solver)
            if draft_only:
                lines = [f"📝 Ответы ИИ · попытка № {attempt_id}"]
                lines.extend(f"{index}. {display}" for index, (_, _, display) in enumerate(answers, 1))
                lines.extend(["", "Ответы в МЭШ ещё не отправлены. Проверь их перед сдачей."])
                message = "\n".join(lines)
                store.save_cdz_draft(scope, key, {
                    "challenge": challenge, "context_id": context_id, "answers": answers, "message": message,
                })
                return message
            if resume_attempt is not None:
                active = await self.exam("GET", f"{path}/info", "Не удалось сверить попытку перед записью ответов")
                if positive_integer(active.get("last_attempt_id")) != resume_attempt:
                    raise SolverError("Активная попытка изменилась во время решения. Ответы не записаны.")
            store.update_cdz(scope, key, "sending", attempt_id)
            for task_id, answer, _ in answers:
                form = aiohttp.FormData()
                form.add_field("request", json.dumps({
                    "challenge_task_id": task_id, "challenge_attempt_id": attempt_id, "answer": answer,
                }, ensure_ascii=False), filename="blob", content_type="application/json")
                await self.exam("POST", "/challenge/task/answer", "Не удалось сохранить ответ", read=False, data=form)
            info = await self.exam("GET", f"{path}/info", "Не удалось проверить активную попытку")
            if positive_integer(info.get("last_attempt_id")) != attempt_id:
                raise SolverError("МЭШ не подтвердила, что эта попытка активна. Бот сохранил ответы и остановился.")
            store.update_cdz(scope, key, "finishing", attempt_id)
            await self.exam(
                "POST", f"{path}/complete_attempt", "МЭШ не подтвердила завершение попытки",
                read=False, json={"challenge_id": int(challenge)},
            )
        except (aiohttp.ClientError, TimeoutError):
            raise SolverError("Связь с МЭШ оборвалась во время попытки. Проверь её состояние в дневнике.") from None
        except SolverError as error:
            if attempt_id:
                raise SolverError(f"Попытка № {attempt_id}. {error}") from None
            raise
        store.update_cdz(scope, key, "submitted", attempt_id)
        try:
            result = await self.exam("GET", f"{path}/attempt/{attempt_id}/result", "Баллы пока недоступны")
            summary = result.get("attempt_info", {})
            score, maximum = summary.get("got_score"), summary.get("max_score")
            if type(score) in (int, float) and type(maximum) in (int, float) and score >= 0 and maximum > 0:
                return f"✅ МЭШ приняла попытку № {attempt_id}. Баллы: {score:g} из {maximum:g}."
        except (SolverError, aiohttp.ClientError, TimeoutError, AttributeError):
            pass
        return f"✅ МЭШ приняла завершение попытки № {attempt_id}. Баллы пока недоступны."
