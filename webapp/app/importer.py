"""Імпорт рецепта за посиланням.

Більшість кулінарних сайтів (і українських, і англомовних) кладуть рецепт у розмітку schema.org/Recipe
(JSON-LD) для Google. Ми читаємо саме її: назву, інгредієнти, кроки, час і кількість порцій.
Модель тут не потрібна, тож нічого не вигадується. Що на сторінці є, те й переноситься.

Безпека: лише http/https, лише публічні адреси (без localhost і внутрішніх мереж, щоб сервер
не можна було змусити звертатися до себе), до 3 переадресацій, до 3 МБ і 12 секунд.
"""
from __future__ import annotations

import html as html_lib
import ipaddress
import json
import re
import socket
from urllib.parse import urljoin, urlparse

import httpx

MAX_BYTES = 3 * 1024 * 1024
UA = "Mozilla/5.0 (compatible; ChefBot recipe importer; +https://chefbot-web.onrender.com/help)"


class ImportError_(Exception):
    """Помилка імпорту з поясненням для людини."""


def _public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified):
            return False
    return True


def fetch_html(url: str) -> str:
    url = (url or "").strip()
    for _ in range(4):
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise ImportError_("Потрібне посилання, що починається з http:// або https://.")
        if not _public_host(p.hostname):
            raise ImportError_("Цю адресу відкрити не можна: підтримуються лише публічні сайти.")
        try:
            with httpx.stream("GET", url, headers={"User-Agent": UA, "Accept": "text/html"}, timeout=12,
                              follow_redirects=False) as r:
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                if r.status_code >= 400:
                    raise ImportError_(f"Сайт відповів помилкою {r.status_code}. Перевірте посилання.")
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise ImportError_("Сторінка завелика для імпорту.")
                return body.decode(r.encoding or "utf-8", errors="replace")
        except httpx.HTTPError:
            raise ImportError_("Не вдалося відкрити сторінку. Перевірте посилання або спробуйте пізніше.")
    raise ImportError_("Забагато переадресацій.")


def _iter_nodes(data):
    if isinstance(data, list):
        for x in data:
            yield from _iter_nodes(x)
    elif isinstance(data, dict):
        yield data
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in data:
                yield from _iter_nodes(data[key])


def _is_recipe(node: dict) -> bool:
    t = node.get("@type")
    types = t if isinstance(t, list) else [t]
    return any(str(x).lower() == "recipe" for x in types)


def _text(x) -> str:
    if isinstance(x, str):
        s = x
    elif isinstance(x, dict):
        s = x.get("text") or x.get("name") or ""
    else:
        s = ""
    s = re.sub(r"<[^>]+>", " ", html_lib.unescape(str(s)))
    return re.sub(r"\s+", " ", s).strip()


def _steps(instr) -> list[str]:
    out: list[str] = []
    if isinstance(instr, str):
        parts = re.split(r"\n+|(?<=[.!?])\s+(?=\d+[.)]\s)", html_lib.unescape(instr))
        out = [_text(p) for p in parts]
    elif isinstance(instr, list):
        for it in instr:
            if isinstance(it, dict) and it.get("itemListElement"):
                out += _steps(it["itemListElement"])
            else:
                out.append(_text(it))
    elif isinstance(instr, dict):
        out = _steps(instr.get("itemListElement") or instr.get("text") or "")
    return [re.sub(r"^\d+[.)]\s*", "", s) for s in out if s][:30]


def _minutes(iso) -> str:
    m = re.match(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?", str(iso or ""))
    if not m or not (m.group(1) or m.group(2)):
        return ""
    h, mi = int(m.group(1) or 0), int(m.group(2) or 0)
    return (f"{h} год " if h else "") + (f"{mi} хв" if mi else "").strip() or ""


def _servings(y) -> int:
    if isinstance(y, list):
        y = next((v for v in y if re.search(r"\d", str(v))), y[0] if y else "")
    m = re.search(r"\d+", str(y or ""))
    return max(1, min(int(m.group(0)), 40)) if m else 4


_QTY = re.compile(r"^\s*((?:\d+[\d.,/\s½¼¾⅓⅔-]*|[½¼¾⅓⅔])\s*(?:кг|г|гр|мл|л|ст\.?\s*л\.?|ч\.?\s*л\.?|склянк\w*|шт\.?|"
                  r"зубч\w*|пучок|пучка|щіпк\w*|cups?|tbsp|tsp|tablespoons?|teaspoons?|g|kg|ml|l|oz|lb|pcs?)?\.?)\s+(.+)$", re.I)


def split_ingredient(line: str) -> list[str]:
    """«Борошно — 200 г» → ["Борошно", "200 г"]; «200 г борошна» → ["борошна", "200 г"]; інакше [рядок, ""]."""
    line = _text(line)
    m = re.match(r"(.+?)\s*[—–:-]\s*(\d.*)$", line)
    if m and re.search(r"[^\W\d_]", m.group(1)):
        return [m.group(1).strip(), m.group(2).strip()]
    m = _QTY.match(line)
    if m:
        name = m.group(2).strip(" ,")
        return [name[:1].upper() + name[1:], m.group(1).strip()]
    return [line, ""]


def parse_recipe(page: str) -> dict:
    """Рецепт із JSON-LD розмітки сторінки у форматі власних рецептів ChefBot."""
    blocks = re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', page, re.S | re.I)
    for raw in blocks:
        try:
            data = json.loads(raw.strip())
        except json.JSONDecodeError:
            try:
                data = json.loads(re.sub(r"[\x00-\x1f]", " ", raw.strip()))
            except json.JSONDecodeError:
                continue
        for node in _iter_nodes(data):
            if not _is_recipe(node):
                continue
            ingredients = [_text(x) for x in (node.get("recipeIngredient") or node.get("ingredients") or []) if _text(x)]
            steps = _steps(node.get("recipeInstructions"))
            name = _text(node.get("name"))
            if not name or not ingredients:
                continue
            amounts = [split_ingredient(x) for x in ingredients][:60]
            return {"name": name[:120], "description": _text(node.get("description"))[:300],
                    "time": _minutes(node.get("totalTime") or node.get("cookTime") or node.get("prepTime")),
                    "servings": _servings(node.get("recipeYield")), "amounts": amounts, "steps": steps}
    raise ImportError_("На цій сторінці не знайшлося розмітки рецепта (schema.org/Recipe). "
                       "Скопіюйте інгредієнти й кроки вручну у форму нижче.")


def import_from_url(url: str) -> dict:
    return parse_recipe(fetch_html(url))
