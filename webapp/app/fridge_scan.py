"""Розумний холодильник: фото холодильника → список продуктів → чого бракує з базового набору.

Межа між моделлю і системою:
  • модель (Gemini, зір) лише ДИВИТЬСЯ на фото й називає продукти, які видно;
  • система стискає фото, прибирає з нього метадані, зводить назви до словника продуктів ChefBot,
    зберігає вміст холодильника, рахує, чого бракує з базового набору, і додає це в покупки.

Приватність: фото не зберігаються ні на сервері, ні в базі — вони живуть лише під час запиту.
Перед відправкою фото зменшуємо до 1280 px і перекодовуємо (EXIF з геоміткою телефона зникає).
"""
from __future__ import annotations

import base64
import io
import json
import re

import httpx

from . import kitchen

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
TIMEOUT = 45
MAX_PHOTOS = 3
MAX_BYTES = 8 * 1024 * 1024
MAX_SIDE = 1280
MAX_ITEMS = 60
SHARED_DAILY_SCANS = 10
SHARED_DAILY_FRAMES = 120        # живе сканування: кадр раз на ~2.5 с
LIVE_SIDE = 768                  # кадри з камери менші — відповідь швидша

# Що зазвичай хочуть мати вдома — людина змінює цей набір під себе.
DEFAULT_BASICS = ["яйця", "молоко", "вершкове масло", "твердий сир", "сметана", "хліб", "картопля", "цибуля",
                  "морква", "часник", "помідори", "огірок", "яблука", "лимон", "куряче філе"]

PROMPT = (
    "Ти дивишся на фото відкритого холодильника (або полиць, кошика з продуктами). Перелічи ВСІ харчові продукти, "
    "які справді видно. Назви — українською, коротко, в загальній формі, як у списку покупок: «молоко», «яйця», "
    "«твердий сир», «помідори», «куряче філе», «йогурт», «вершкове масло». Без брендів і без прикметників на кшталт "
    "«свіжий». Якщо видно кількість — коротко вкажи її (\"6 шт\", \"пів пляшки\"). Нічого не вигадуй: якщо продукт "
    "не впізнати — пропусти. Не перелічуй посуд, контейнери без видимого вмісту, ліки й косметику."
)
LIVE_PROMPT = PROMPT + (
    " Для кожного продукту дай рамку box_2d = [ymin, xmin, ymax, xmax] у координатах 0–1000 відносно ВСЬОГО кадру "
    "(0,0 — лівий верхній кут). Рамка має щільно облягати саме цей продукт: страву — по тарілці, напій — по пляшці "
    "чи келиху, не захоплюючи сусідні предмети. Однакові продукти, що стоять поруч, позначай однією рамкою."
)
LIVE_SCHEMA = {
    "type": "OBJECT",
    "properties": {"items": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {"name": {"type": "STRING"}, "amount": {"type": "STRING"},
                       "box_2d": {"type": "ARRAY", "items": {"type": "INTEGER"}}},
        "required": ["name"]}}},
    "required": ["items"],
}
SCHEMA = {
    "type": "OBJECT",
    "properties": {"items": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {"name": {"type": "STRING"}, "amount": {"type": "STRING"}},
        "required": ["name"]}}},
    "required": ["items"],
}


class ScanError(Exception):
    """Помилка, яку можна чесно показати людині (текст українською). code — причина для журналу, без даних людини."""

    def __init__(self, text: str, code: str = "фото"):
        super().__init__(text)
        self.code = code


def prepare(raw: bytes, side: int = MAX_SIDE) -> bytes:
    """Фото → JPEG до 1280 px без метаданих. Не картинка — ScanError."""
    from PIL import Image, ImageOps
    if not raw:
        raise ScanError("Фото порожнє.")
    if len(raw) > MAX_BYTES:
        raise ScanError("Фото завелике (понад 8 МБ). Зробіть знімок ще раз або оберіть менший.")
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()      # знімки HEIC з iPhone і Samsung
    except ImportError:
        pass
    try:
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im).convert("RGB")
    except Exception:
        raise ScanError("Це не схоже на фото. Підійдуть JPG, PNG, HEIC з камери телефона.")
    im.thumbnail((side, side))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=82)          # без exif=… — геомітка й дані телефона не передаються
    return out.getvalue()


def _call(model: str, api_key: str, payload: dict) -> httpx.Response:
    return httpx.post(API.format(model=model), json=payload, timeout=TIMEOUT,
                      headers={"x-goog-api-key": api_key, "Content-Type": "application/json"})


def recognize(photos: list[bytes], api_key: str, models: list[str], boxes: bool = False) -> list[dict]:
    """Готові JPEG → [{"name", "amount"(, "box")}] від моделі. Пробуємо моделі по черзі, як у чаті.
    boxes=True — живе сканування: модель ще й показує, де на кадрі кожен продукт."""
    parts = [{"text": LIVE_PROMPT if boxes else PROMPT}] + [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(p).decode()}}
                                  for p in photos[:MAX_PHOTOS]]
    payload = {"contents": [{"role": "user", "parts": parts}],
               "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json",
                                    "responseSchema": LIVE_SCHEMA if boxes else SCHEMA}}
    last, code = "Модель зараз недоступна. Спробуйте за хвилину.", "модель"
    for model in models:
        try:
            r = _call(model, api_key, payload)
        except httpx.HTTPError:
            last, code = "Немає зв'язку з Gemini. Спробуйте ще раз.", "зв'язок"
            continue
        if r.status_code in (401, 403):
            raise ScanError("Ключ Gemini не підходить. Перевірте його в Налаштуваннях.", str(r.status_code))
        if r.status_code == 429:
            last = "Ліміт запитів Gemini на сьогодні вичерпано. Спробуйте пізніше або додайте власний ключ."
            code = "429"
            continue
        if r.status_code != 200:                     # модель не існує / перевантажена — наступна
            code = str(r.status_code)
            continue
        try:
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            items = json.loads(text).get("items") or []
        except (KeyError, IndexError, ValueError, TypeError, AttributeError):
            continue
        out = []
        for i in items:
            if not isinstance(i, dict) or not str(i.get("name", "")).strip():
                continue
            row = {"name": str(i.get("name", ""))[:60], "amount": str(i.get("amount", "") or "")[:30]}
            b = i.get("box_2d")
            if boxes and isinstance(b, list) and len(b) == 4 and all(isinstance(x, (int, float)) for x in b):
                y0, x0, y1, x1 = [max(0, min(1000, int(x))) for x in b]
                if y1 > y0 and x1 > x0:
                    row["box"] = [y0, x0, y1, x1]
            out.append(row)
        return out[:MAX_ITEMS]
    raise ScanError(last, code)


def vocabulary() -> list[str]:
    from .main import FRIDGE          # словник продуктів ChefBot — той самий, що й кнопки на сторінці
    return [x for items in FRIDGE.values() for x in items]


def _key(name: str) -> str:
    return " ".join(kitchen.stem(w) for w in kitchen._norm(name).split())


def canonical(name: str, vocab: list[str] | None = None) -> str:
    """Назву від моделі зводимо до словника ChefBot («Помідори черрі» → «помідори»), інакше — охайна назва."""
    clean = re.sub(r"\s+", " ", re.sub(r"[^\w\s'’-]", " ", name.lower())).strip()
    if not clean:
        return ""
    vocab = vocab if vocab is not None else vocabulary()
    k = _key(clean)
    best = ""
    for v in vocab:
        kv = _key(v)
        if k == kv:
            return v
        if kv and (f" {kv} " in f" {k} ") and len(v) > len(best):   # «помідори черрі» містить «помідори»
            best = v
    return best or clean


def merge(inventory: list[dict], found: list[dict], replace: bool, now: str) -> tuple[list[dict], list[str]]:
    """Зливає знайдене з тим, що вже записано. Повертає (новий вміст, що додалося)."""
    vocab = vocabulary()
    base = [] if replace else list(inventory)
    have = {_key(i["name"]) for i in base}
    added = []
    for f in found:
        name = canonical(f["name"], vocab)
        if not name or _key(name) in have:
            continue
        have.add(_key(name))
        base.append({"name": name, "amount": f.get("amount", ""), "at": now, "src": "фото"})
        added.append(name)
    return base[:MAX_ITEMS * 2], added


def missing(basics: list[str], inventory: list[dict]) -> list[str]:
    have = {_key(i["name"]) for i in inventory}
    return [b for b in basics if _key(b) not in have]
