import asyncio
import base64
import importlib
import json
import os
import re
import shutil
import socket
import ssl
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import aiohttp
from PIL import Image, ImageOps

from .services import SetupError

INSTRUCTIONS = (
    "Помоги решить школьное задание на русском. Для теста сначала дай номер "
    "или букву варианта и сам ответ, затем коротко объясни решение. Для нескольких "
    "вопросов пронумеруй ответы. Если данных не хватает или фото не читается, "
    "скажи, чего не хватает. Не додумывай условие и варианты."
)
MODELHUB_ENDPOINT = "https://modelhub.my/v1/chat/completions"
HTTP_MARKER = b"\n__PROVIDER_HTTP__ "


def provider_ssl_context():
    if sys.platform == "win32":
        try:
            import truststore
        except ImportError:
            return True
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return True


class SolverError(Exception):
    pass


def modelhub_windows_curl(url: str) -> str | None:
    if sys.platform != "win32" or url != MODELHUB_ENDPOINT:
        return None
    system_curl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    return str(system_curl) if system_curl.is_file() else shutil.which("curl.exe")


async def curl_chat(path: str, url: str, headers: dict, body: dict, timeout: int):
    settings = [
        ("url", url),
        *(("header", f"{name}: {value}") for name, value in headers.items()),
        ("header", "Content-Type: application/json"),
        ("header", "Accept: application/json"),
        ("data-binary", json.dumps(body, ensure_ascii=True)),
        ("write-out", "\n__PROVIDER_HTTP__ %{http_code}\n"),
    ]
    config = "\n".join(f"{name} = {json.dumps(value, ensure_ascii=False)}" for name, value in settings) + "\n"
    try:
        process = await asyncio.create_subprocess_exec(
            path, "--disable", "--config", "-", "--silent", "--show-error",
            "--connect-timeout", str(min(timeout, 15)), "--max-time", str(timeout),
            "--max-filesize", str(2 * 1024 * 1024),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise SolverError("Не удалось запустить системный curl.exe для ModelHub.") from None
    try:
        output, _ = await process.communicate(config.encode("utf-8"))
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        raise
    if process.returncode == 28:
        raise TimeoutError
    if process.returncode:
        raise SolverError(f"Сетевой запрос к ModelHub через curl.exe завершился с кодом {process.returncode}.")
    raw, separator, metadata = output.rpartition(HTTP_MARKER)
    if not separator or not re.fullmatch(rb"[1-5][0-9]{2}", metadata.strip()):
        raise SolverError("Системный curl.exe не вернул код HTTP от ModelHub.")
    if len(raw) > 2 * 1024 * 1024:
        raise SolverError("Ответ ModelHub слишком большой.")
    status = int(metadata.strip())
    if not 200 <= status < 300:
        raise SolverError(provider_error(status, raw[:32 * 1024], headers.get("Authorization", "").removeprefix("Bearer ")))
    return json.loads(raw)


def normalize_photo(data: bytes) -> bytes:
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as original:
            if original.width * original.height > 20_000_000:
                raise SolverError("Фото слишком большое. Пришли обрезанный скриншот.")
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.thumbnail((1800, 1800))
            output = BytesIO()
            image.save(output, "JPEG", quality=86)
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise SolverError("Фото не удалось прочитать. Пришли чёткий скриншот.") from None


def render_template(value, fields):
    if isinstance(value, dict):
        return {key: render_template(item, fields) for key, item in value.items()}
    if isinstance(value, list):
        return [render_template(item, fields) for item in value]
    if isinstance(value, str):
        return re.sub(
            r"\{(model|prompt|system|image_base64|image_data_url|api_key)\}",
            lambda match: fields[match[1]], value,
        )
    return value


def path_value(data, path: str):
    for key in path.split("."):
        data = data[int(key)] if isinstance(data, list) else data[key]
    return data


@dataclass
class Solver:
    session: aiohttp.ClientSession
    provider: str
    model: str
    url: str
    key: str
    vision: bool
    timeout: int
    max_tokens: int
    token_field: str
    custom: dict
    adapter: Callable[..., Awaitable[str]] | None = None
    ssl_context: ssl.SSLContext | bool = True
    curl_path: str | None = None

    @classmethod
    def from_settings(cls, session: aiohttp.ClientSession, settings: dict):
        provider = settings.get("AI_PROVIDER", "").strip().lower()
        if provider in {"", "off"}:
            return None
        modelhub = provider == "modelhub"
        if provider in {"openai-compatible", "modelhub"}:
            provider = "openai"
        if provider not in {"openai", "anthropic", "gemini", "custom", "python"}:
            raise SetupError("AI_PROVIDER должен быть openai, modelhub, anthropic, gemini, custom или python")
        model = settings.get("AI_MODEL", "").strip()
        if not model and provider != "python":
            raise SetupError("Укажи название модели в AI_MODEL")
        if provider == "gemini" and not re.fullmatch(r"[A-Za-z0-9._-]+", model):
            raise SetupError("Укажи идентификатор Gemini в AI_MODEL без префикса models/")
        defaults = {
            "openai": "https://api.openai.com/v1/chat/completions",
            "anthropic": "https://api.anthropic.com/v1/messages",
            "gemini": f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='')}:generateContent",
        }
        url = settings.get("AI_URL", "").strip() or (
            MODELHUB_ENDPOINT if modelhub else defaults.get(provider, "")
        )
        key = settings.get("AI_API_KEY", "").strip()
        if provider == "openai":
            validate_endpoint(url, key)
            url = chat_endpoint(url)
        vision_flag = settings.get("AI_VISION", "0").lower()
        if vision_flag not in {"0", "1", "false", "true"}:
            raise SetupError("AI_VISION должен быть 0 или 1")
        try:
            timeout = int(settings.get("AI_TIMEOUT_SECONDS", "45"))
            max_tokens = int(settings.get("AI_MAX_TOKENS", "1000"))
        except ValueError:
            raise SetupError("Введи числа в AI_TIMEOUT_SECONDS и AI_MAX_TOKENS") from None
        if not 5 <= timeout <= 180 or not 1 <= max_tokens <= 32768:
            raise SetupError("Допустимый таймаут — 5–180 секунд, лимит ответа — 1–32768 токенов")

        default_token_field = {
            defaults["openai"]: "max_completion_tokens",
            MODELHUB_ENDPOINT: "none",
        }.get(url, "max_tokens")
        token_field = settings.get("AI_TOKEN_FIELD", "").strip() or default_token_field
        if token_field not in {"max_tokens", "max_completion_tokens", "none"}:
            raise SetupError("AI_TOKEN_FIELD должен быть max_tokens, max_completion_tokens или none")

        custom = {}
        adapter = None
        if provider != "python":
            validate_endpoint(url, key)
            if provider in {"anthropic", "gemini"} or url in {defaults["openai"], MODELHUB_ENDPOINT}:
                if not key:
                    raise SetupError("Укажи API-ключ в AI_API_KEY")
        if provider == "custom":
            try:
                raw = Path(settings.get("AI_CUSTOM_CONFIG", "ai-custom.json")).read_text(encoding="utf-8")
                custom = json.loads(raw)
                if not all((
                    isinstance(custom.get("headers", {}), dict),
                    isinstance(custom["body"], dict),
                    isinstance(custom["response_path"], str),
                    bool(custom["response_path"]),
                )):
                    raise ValueError
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                raise SetupError("Проверь JSON-шаблон AI_CUSTOM_CONFIG. Пример есть в ai-custom.example.json") from None
        if provider == "python":
            try:
                module = importlib.import_module(settings.get("AI_ADAPTER_MODULE", ""))
                adapter = module.solve
                if not callable(adapter):
                    raise AttributeError
            except (ImportError, ValueError, AttributeError):
                raise SetupError("Укажи локальный модуль AI_ADAPTER_MODULE с функцией solve") from None

        return cls(
            session, provider, model, url, key, vision_flag in {"1", "true"},
            timeout, max_tokens, token_field, custom, adapter, provider_ssl_context(),
            modelhub_windows_curl(url) if provider == "openai" else None,
        )

    def request(self, question: str, image: str, instructions: str = INSTRUCTIONS):
        bearer = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        if self.provider == "openai":
            content = question
            if image:
                content = [
                    {"type": "text", "text": question},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
                ]
            body = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": content},
                ],
            }
            if self.token_field != "none":
                body[self.token_field] = self.max_tokens
            return bearer, body
        if self.provider == "anthropic":
            parts = [{"type": "text", "text": question}]
            if image:
                parts.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image}})
            return {"x-api-key": self.key, "anthropic-version": "2023-06-01"}, {
                "model": self.model, "system": instructions, "max_tokens": self.max_tokens,
                "messages": [{"role": "user", "content": parts}],
            }
        if self.provider == "gemini":
            parts = [{"text": question}]
            if image:
                parts.append({"inlineData": {"mimeType": "image/jpeg", "data": image}})
            return {"x-goog-api-key": self.key}, {
                "systemInstruction": {"parts": [{"text": instructions}]},
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"maxOutputTokens": self.max_tokens},
            }

        fields = {
            "model": self.model, "prompt": question, "system": instructions, "api_key": self.key,
            "image_base64": image, "image_data_url": f"data:image/jpeg;base64,{image}" if image else "",
        }
        custom_headers = render_template(self.custom.get("headers", {}), fields)
        headers = custom_headers or bearer
        return headers, render_template(self.custom["body"], fields)

    def answer_text(self, data) -> str:
        if self.provider == "openai":
            message = data["choices"][0]["message"]
            return message.get("content") or message.get("refusal") or ""
        if self.provider == "anthropic":
            return "\n".join(part["text"] for part in data["content"] if part["type"] == "text")
        if self.provider == "gemini":
            parts = data["candidates"][0]["content"]["parts"]
            return "\n".join(part["text"] for part in parts if "text" in part and not part.get("thought"))
        return path_value(data, self.custom["response_path"])

    async def solve(
        self, question: str, photo: bytes | None = None, *, instructions: str = INSTRUCTIONS
    ) -> str:
        if photo and not self.vision:
            raise SolverError("У этой модели выключено распознавание фото. Вставь текст задания.")
        question = question or "Реши вопросы на фото."
        clean_photo = await asyncio.to_thread(normalize_photo, photo) if photo else None
        try:
            async with asyncio.timeout(self.timeout):
                if self.provider == "python":
                    answer = await self.adapter(
                        session=self.session, model=self.model, url=self.url, api_key=self.key,
                        system=instructions, question=question, photo=clean_photo,
                    )
                else:
                    encoded = base64.b64encode(clean_photo).decode("ascii") if clean_photo else ""
                    headers, body = self.request(question, encoded, instructions)
                    if self.curl_path:
                        data = await curl_chat(self.curl_path, self.url, headers, body, self.timeout)
                    else:
                        async with self.session.post(
                            self.url, json=body, headers=headers, allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=self.timeout), ssl=self.ssl_context,
                        ) as response:
                            if not 200 <= response.status < 300:
                                error_body = await response.content.read(32 * 1024)
                                raise SolverError(provider_error(response.status, error_body, self.key))
                            data = await response.json(content_type=None)
                    answer = self.answer_text(data)
        except SolverError:
            raise
        except TimeoutError:
            raise SolverError("Провайдер ИИ не успел ответить. Попробуй ещё раз.") from None
        except aiohttp.ClientError as error:
            raise SolverError(connection_error(error, urlsplit(self.url).hostname)) from None
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise SolverError("Не удалось разобрать ответ провайдера ИИ. Проверь модель и настройки.") from None
        if not isinstance(answer, str) or not answer.strip():
            raise SolverError("Провайдер не вернул текст ответа.")
        answer = answer.strip()
        return answer if len(answer) <= 12000 else answer[:12000] + "\n\nОтвет сокращён."


def validate_endpoint(url: str, key: str):
    try:
        parsed = urlsplit(url)
        port = parsed.port
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError
        if port == 0:
            raise ValueError
        if parsed.scheme == "http" and key and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise SetupError("Для отправки AI_API_KEY на удалённый сервер укажи HTTPS в AI_URL")
    except ValueError:
        raise SetupError("Укажи полный URL API в AI_URL") from None


def chat_endpoint(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if parts.netloc.lower() in {"modelhub.my", "www.modelhub.my"} and path in {"", "/v1", "/v1/chat/completions"}:
        return urlunsplit((parts.scheme, "modelhub.my", "/v1/chat/completions", parts.query, ""))
    if path.endswith("/v1"):
        return urlunsplit(parts._replace(path=f"{path}/chat/completions"))
    return url


def connection_error(error: aiohttp.ClientError, host: str | None) -> str:
    name = host or "провайдера"
    if isinstance(error, aiohttp.ClientConnectorCertificateError):
        reason = getattr(error.certificate_error, "verify_message", None)
        details = f" ({reason})" if reason else ""
        hint = " Установи зависимости из requirements.txt в окружение бота." if sys.platform == "win32" else ""
        return f"Не удалось подтвердить HTTPS-сертификат {name}{details}.{hint}"
    if isinstance(error, aiohttp.ClientSSLError):
        return f"Не удалось подтвердить HTTPS-сертификат {name}. Проверь дату на компьютере и настройки сети."
    if isinstance(error, aiohttp.ClientConnectorError):
        if isinstance(error.os_error, socket.gaierror):
            return f"Компьютер не смог найти адрес {name} через DNS. Проверь домен и подключение к сети."
        if isinstance(error.os_error, ConnectionRefusedError):
            return f"{name} отклонил сетевое соединение. Проверь адрес и доступность API с компьютера, где запущен бот."
    return f"Нет сетевого соединения с {name}. Проверь доступ к API с компьютера, где запущен бот."


def provider_error(status: int, raw: bytes = b"", key: str = "") -> str:
    if 300 <= status < 400:
        return "Адрес ИИ перенаправляет запрос. Укажи конечный адрес API в AI_URL."
    try:
        data = json.loads(raw)
        details = data.get("error", data) if isinstance(data, dict) else {}
        text = details.get("message") if isinstance(details, dict) else details
    except (ValueError, RecursionError):
        text = None
    if isinstance(text, str) and text.strip():
        if key:
            text = text.replace(key, "[ключ скрыт]")
        text = " ".join("".join(char if char.isprintable() else " " for char in text).split())[:300]
        return f"ИИ · HTTP {status}. {text}"
    if status in {401, 403}:
        return "Провайдер отклонил запрос. Проверь ключ API и доступ к модели."
    if status == 429:
        return "Провайдер ограничил запросы. Проверь квоту или попробуй позже."
    if status in {400, 404, 422}:
        return f"Провайдер вернул HTTP {status}. Проверь AI_URL, модель и поддержку фото."
    return f"Провайдер ИИ вернул HTTP {status}. Попробуй позже."
