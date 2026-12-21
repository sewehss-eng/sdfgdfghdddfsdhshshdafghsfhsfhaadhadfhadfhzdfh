import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit

DIARY_URL = "https://school.mos.ru/"
LIBRARY_HOST = "uchebnik.mos.ru"
LAUNCHER = "/api/launcher/v1/launch"
MATERIAL_ID = r"(?:[0-9]{1,20}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
MATERIAL_PATH = re.compile(rf"/cms/materials/{MATERIAL_ID}/(?:view|launch)/?", re.I)
SAFE_IMAGE_PATH = re.compile(
    r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.(?:png|jpe?g|webp)$",
    re.I,
)


@dataclass(frozen=True)
class DigitalMaterial:
    title: str
    url: str | None = None
    assigned_url: str | None = field(default=None, repr=False)


def cdz_link_identity(value: str) -> tuple[str, str] | None:
    if not value or len(value) > 24000 or any(char.isspace() for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme != "https":
            return None
        if url.netloc.lower() == "school.mos.ru" and url.path in {LAUNCHER, "/api/launcher/v1/url"}:
            targets = parse_qs(url.query, max_num_fields=40).get("activity_url", [])
            if len(targets) != 1:
                return None
            url = urlsplit(targets[0])
        if url.scheme != "https" or url.netloc.lower() != LIBRARY_HOST:
            return None
    except ValueError:
        return None
    if material := re.fullmatch(rf"/cms/materials/({MATERIAL_ID})/(?:view|launch)/?", url.path, re.I):
        return "material", material[1].lower()
    if challenge := re.fullmatch(r"/exam/challenge/([0-9]{1,18})(?:/attempt/[0-9]{1,18})?/?", url.path):
        return "challenge", challenge[1]
    return None


def assigned_launch_url(value: object, *, allow_wrapper: bool = True) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 24000:
        return None
    value = value.strip()
    if value.startswith("/exam/challenge/"):
        value = f"https://{LIBRARY_HOST}{value}"
    elif value.startswith("/api/launcher/"):
        value = f"https://school.mos.ru{value}"
    if any(char.isspace() or not char.isprintable() for char in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.fragment:
            return None
        query = parse_qs(parts.query, max_num_fields=40)
    except ValueError:
        return None
    keys = {"activityId", "actor", "registration", "context"}
    fields = {key: items[0] for key, items in query.items() if key in keys and len(items) == 1}
    if parts.netloc == LIBRARY_HOST and re.fullmatch(r"/exam/challenge/[0-9]{1,18}/?", parts.path):
        if {"registration", "context"} <= fields.keys() or not allow_wrapper:
            return parts._replace(query=urlencode(fields)).geturl()
    if not allow_wrapper or parts.netloc != "school.mos.ru" or parts.path not in {LAUNCHER, "/api/launcher/v1/url"}:
        return None
    target = query.get("activity_url", [])
    if len(target) != 1:
        return None
    activity = assigned_launch_url(target[0], allow_wrapper=False) or official_material_url(target[0], allow_launcher=False)
    if not activity:
        return None
    inner = parse_qs(urlsplit(activity).query)
    keys_present = fields.keys() | inner.keys()
    if not {"registration", "context"} <= keys_present and not query.get("homework_entry_id"):
        return None
    for key in ("homework_entry_id", "material_id"):
        values = query.get(key, [])
        if len(values) == 1 and re.fullmatch(MATERIAL_ID, values[0], re.I):
            fields[key] = values[0]
    return parts._replace(query=urlencode({"activity_url": activity, **fields})).geturl()


def pasted_assignment_hint(value: str) -> tuple[str, str, str | None] | None:
    """Return a first-party test link and its unverified diary lookup hints."""
    url = assigned_launch_url(value, allow_wrapper=False)
    if not url or urlsplit(url).netloc != LIBRARY_HOST:
        return None
    fields = parse_qs(urlsplit(url).query)
    if not fields.get("registration") or not fields.get("context"):
        return None
    token = fields["context"][0]
    parts = token.split(".")
    if len(parts) != 3 or len(parts[1]) > 12000:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
    except (ValueError, binascii.Error, RecursionError):
        return None
    if not isinstance(claims, dict):
        return None
    material = claims.get("mi")
    if type(material) not in {str, int} or not re.fullmatch(MATERIAL_ID, str(material), re.I):
        return None
    entry = claims.get("wti")
    entry_id = str(entry) if type(entry) in {str, int} and re.fullmatch(r"[1-9][0-9]{0,19}", str(entry)) else None
    return url, str(material).lower(), entry_id


def diary_image_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 for char in value):
        return None
    if value.startswith("/") and not value.startswith("//"):
        value = f"https://school.mos.ru{value}"
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (
        parts.scheme != "https" or parts.netloc not in {"school.mos.ru", LIBRARY_HOST}
        or parts.query or parts.fragment or not SAFE_IMAGE_PATH.fullmatch(parts.path)
    ):
        return None
    return value


def homework_images(embedded: list[str], attachments: list) -> list[str]:
    candidates = list(embedded)
    for item in attachments:
        if isinstance(item, str):
            candidates.append(item)
        elif isinstance(item, dict):
            candidates.extend(item.get(key) for key in ("url", "download_url", "file_url", "link"))
    return list(dict.fromkeys(url for value in candidates if (url := diary_image_url(value))))[:4]


def official_material_url(value: object, *, allow_launcher: bool = True) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 for char in value):
        return None
    if value.startswith("/cms/"):
        value = f"https://{LIBRARY_HOST}{value}"
    elif value.startswith("//"):
        value = f"https:{value}"
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.fragment:
        return None
    if parts.netloc.lower() == LIBRARY_HOST and MATERIAL_PATH.fullmatch(parts.path) and not parts.query:
        return f"https://{LIBRARY_HOST}{parts.path}"
    if allow_launcher and parts.netloc.lower() == "school.mos.ru" and parts.path == LAUNCHER:
        try:
            query = parse_qs(parts.query, strict_parsing=True, max_num_fields=1)
        except ValueError:
            return None
        targets = query.get("activity_url", [])
        if len(targets) == 1:
            target = official_material_url(targets[0], allow_launcher=False)
            if target:
                return launcher_url(target)
    return None


def launcher_url(target: str) -> str:
    return f"https://school.mos.ru{LAUNCHER}?{urlencode({'activity_url': target})}"


def url_for_id(value: object) -> str | None:
    if isinstance(value, (str, int)) and re.fullmatch(MATERIAL_ID, str(value), re.I):
        return launcher_url(f"https://{LIBRARY_HOST}/cms/materials/{value}/launch")
    return None


def material_links(raw: list[dict], text: str, links: list[str] | None = None) -> list[DigitalMaterial]:
    results: list[DigitalMaterial] = []

    def add(title: str, url: str | None, assigned: str | None = None):
        entry = DigitalMaterial(title, url, assigned)
        if url or assigned:
            if all((item.url, item.assigned_url) != (url, assigned) for item in results):
                results.append(entry)
        elif entry not in results:
            results.append(entry)

    def visit(material: dict, inherited_mode: str = ""):
        mode = str(material.get("selected_mode") or inherited_mode).lower()
        kind = str(material.get("type") or "").casefold()
        type_name = str(material.get("type_name") or "").casefold()
        is_test = bool(re.search(r"(?:^|_)test(?:_|$)", kind) or re.search(r"\bтест\w*\b|\btest\b", type_name))
        title = str(material.get("title") or material.get("name") or "Цифровое задание")[:120]
        children = material.get("materials") or []
        if isinstance(children, list) and children:
            for child in children:
                if isinstance(child, dict):
                    visit(child, mode)
            return
        urls = [
            material.get("launch_url"), material.get("url"),
            material.get("link"), material.get("activity_url"),
        ]
        if isinstance(material.get("urls"), list):
            urls.extend(item.get("url") if isinstance(item, dict) else item for item in material["urls"])
        safe_urls = [url for value in urls if (url := official_material_url(value))]
        assigned = next((url for value in urls if (url := assigned_launch_url(value))), None)
        identity = cdz_link_identity(assigned)
        if not (is_test or (identity and identity[0] == "challenge") or (mode == "execute" and not kind and not type_name)):
            return
        if safe_urls:
            # Prefer the official launcher to a library preview.
            preferred = max(safe_urls, key=lambda url: (LAUNCHER in url, "/launch" in url))
            add(title, preferred, assigned)
            return
        ids = material.get("uuids") if isinstance(material.get("uuids"), list) else []
        ids = ids or [material.get("uuid") or material.get("material_id") or material.get("id")]
        for item in ids:
            add(title, url_for_id(item), assigned)

    for material in raw:
        if isinstance(material, dict):
            visit(material)
    embedded = re.findall(r"https://[^\s<>\"]+", text)
    for value in [*(links or []), *embedded]:
        if assigned := assigned_launch_url(value.rstrip(".,;)]")):
            identity = cdz_link_identity(assigned)
            if identity and identity[0] == "challenge" and all(item.assigned_url != assigned for item in results):
                add("Цифровое задание", None, assigned)
    if not results and re.search(r"\bцдз\b|цифров(?:ое|ые) домашн", text, re.I):
        add("Цифровое задание", None)
    return results
