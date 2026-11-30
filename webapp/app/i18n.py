"""Мови інтерфейсу: українська (основна), англійська, французька, італійська, німецька.

Як це працює. Сторінки й дані пишуться українською. Перед відправкою готова сторінка проходить через
словник обраної мови: кожен текстовий фрагмент (текст між тегами, підказки, placeholder, рядки у вбудованих
JSON-даних і в скриптах) замінюється перекладом, якщо він є у словнику. Числа не входять у ключ:
«{0} хв» перекладається один раз для будь-якого числа. Усе, чого немає в словнику (ім'я людини, її власні
рецепти, відповідь моделі), лишається як є.

Логіка (алергени, калорії, пошук продуктів) і далі працює з українськими даними — переклад лише для показу.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

LANGS = {"uk": "Українська", "en": "English", "fr": "Français", "it": "Italiano", "de": "Deutsch"}
SHORT = {"uk": "УКР", "en": "EN", "fr": "FR", "it": "IT", "de": "DE"}
DEFAULT = "uk"
COOKIE = "cb_lang"
DIR = Path(__file__).parent / "i18n"

CYR = re.compile(r"[А-Яа-яІіЇїЄєҐґ]")
SPLIT = re.compile(r"( — | · |; |: |, | \(|\)|⚠ )")
NUM = re.compile(r"(?<!\{)\d+(?:[.,]\d+)?(?!\})|[½¼¾⅓⅔]")


def norm(text: str) -> tuple[str, list[str]]:
    """Ключ словника: пробіли зведені, числа замінені на {0}, {1}…"""
    t = re.sub(r"\s+", " ", text.replace(" ", " ")).strip()
    nums: list[str] = []

    def sub(m):
        nums.append(m.group(0))
        return "{%d}" % (len(nums) - 1)
    return NUM.sub(sub, t), nums


@lru_cache(maxsize=None)
def table(lang: str) -> dict:
    if lang == DEFAULT:
        return {}
    try:
        return json.loads((DIR / f"{lang}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def pick(lang: str | None) -> str:
    return lang if lang in LANGS else DEFAULT


# Одиниці мір: рядки з самих чисел і одиниць («200 г», «2 шт (120 г)», «1 год 30 хв») перекладаються правилом.
UNITS = {
    "en": {"ст. л.": "tbsp", "ч. л.": "tsp", "кг": "kg", "мл": "ml", "г": "g", "л": "l", "шт": "pcs", "зубчик": "clove", "зубчики": "cloves",
           "зубчиків": "cloves", "склянка": "cup", "склянки": "cups", "склянок": "cups", "пучок": "bunch", "пучка": "bunches", "пучки": "bunches",
           "банка": "jar", "банки": "jars", "хв": "min", "год": "h", "км": "km", "порц.": "serv.", "дрібка": "pinch", "щіпка": "pinch"},
    "fr": {"ст. л.": "c. à s.", "ч. л.": "c. à c.", "кг": "kg", "мл": "ml", "г": "g", "л": "l", "шт": "pcs", "зубчик": "gousse", "зубчики": "gousses",
           "зубчиків": "gousses", "склянка": "verre", "склянки": "verres", "склянок": "verres", "пучок": "botte", "пучка": "bottes", "пучки": "bottes",
           "банка": "bocal", "банки": "bocaux", "хв": "min", "год": "h", "км": "km", "порц.": "port.", "дрібка": "pincée", "щіпка": "pincée"},
    "it": {"ст. л.": "cucchiai", "ч. л.": "cucchiaini", "кг": "kg", "мл": "ml", "г": "g", "л": "l", "шт": "pz", "зубчик": "spicchio", "зубчики": "spicchi",
           "зубчиків": "spicchi", "склянка": "tazza", "склянки": "tazze", "склянок": "tazze", "пучок": "mazzetto", "пучка": "mazzetti", "пучки": "mazzetti",
           "банка": "barattolo", "банки": "barattoli", "хв": "min", "год": "h", "км": "km", "порц.": "porz.", "дрібка": "pizzico", "щіпка": "pizzico"},
    "de": {"ст. л.": "EL", "ч. л.": "TL", "кг": "kg", "мл": "ml", "г": "g", "л": "l", "шт": "Stk.", "зубчик": "Zehe", "зубчики": "Zehen",
           "зубчиків": "Zehen", "склянка": "Tasse", "склянки": "Tassen", "склянок": "Tassen", "пучок": "Bund", "пучка": "Bund", "пучки": "Bund",
           "банка": "Glas", "банки": "Gläser", "хв": "Min.", "год": "Std.", "км": "km", "порц.": "Port.", "дрібка": "Prise", "щіпка": "Prise"},
}
_UNIT_RE = re.compile(r"(?<![А-Яа-яІіЇїЄєҐґ])(ст\. л\.|ч\. л\.|зубчиків|зубчики|зубчик|склянок|склянки|склянка|пучка|пучки|пучок|банки|банка|"
                      r"дрібка|щіпка|порц\.|кг|мл|км|хв|год|шт|г|л)(?![А-Яа-яІіЇїЄєҐґ])")


def tr_units(text: str, lang: str) -> str | None:
    """«2 шт (120 г)» → «2 pcs (120 g)», якщо в рядку лише числа, одиниці й розділові знаки; інакше None."""
    if lang not in UNITS:
        return None
    rest = _UNIT_RE.sub("", text)
    if CYR.search(rest):
        return None
    return _UNIT_RE.sub(lambda m: UNITS[lang][m.group(1)], text)


def tr(text: str, lang: str) -> str:
    """Переклад одного фрагмента; без перекладу — оригінал. Пробіли по краях зберігаються."""
    if lang == DEFAULT or not text or not CYR.search(text):
        return text
    key, nums = norm(text)
    out = table(lang).get(key)
    if out is None:
        u = tr_units(text, lang)
        if u is not None:
            return u
        # складений рядок («⚠ Не підходить: Надія — дієта: веганська; …», «Борщ · ChefBot»):
        # перекладаємо відомі частини, решту (імена, власні назви) лишаємо як є
        parts = SPLIT.split(text)
        if len(parts) > 1:
            done = [p if i % 2 else tr(p, lang) for i, p in enumerate(parts)]
            return "".join(done)
        return text
    for i, n in enumerate(nums):
        if lang in ("fr", "it", "de") and "," not in n and "." in n:
            n = n.replace(".", ",")
        out = out.replace("{%d}" % i, n)
    lead = text[:len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    return lead + out + trail


def tr_obj(obj, lang: str):
    """Переклад рядків у JSON-подібних даних (списки, словники) — для вбудованих даних і JSON-відповідей."""
    if lang == DEFAULT:
        return obj
    if isinstance(obj, str):
        return tr(obj, lang)
    if isinstance(obj, list):
        return [tr_obj(x, lang) for x in obj]
    if isinstance(obj, dict):
        return {k: tr_obj(v, lang) for k, v in obj.items()}
    return obj


TAG = re.compile(r"(<!--.*?-->|<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<[^>]+>)", re.S | re.I)
ATTR = re.compile(r'(\s(?:placeholder|title|aria-label|alt|data-confirm|data-store|data-cat|data-v|data-q|content)=")([^"]*)(")', re.I)
VALUE_ATTR = re.compile(r'(\svalue=")([^"]*)(")', re.I)
# У JS перекладаються лише рядки, явно позначені T("…") — решта рядків у коді (ключі даних, одиниці для розрахунків) недоторкані.
JS_STR = re.compile(r"""\bT\(\s*(?:(['"])((?:\\.|(?!\1)[^\\\n])*)\1|`((?:\\.|[^`\\])*)`)""")


def _attr_unescape(s: str) -> str:
    return s.replace("&#39;", "'").replace("&quot;", '"').replace("&amp;", "&")


def _attr_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def _tr_attr(m, lang):
    raw = _attr_unescape(m.group(2))
    out = tr(raw, lang)
    return m.group(1) + (_attr_escape(out) if out != raw else m.group(2)) + m.group(3)


def tr_js(src: str, lang: str) -> str:
    """Рядкові літерали в JS: '…', "…" і `…` (у шаблонних — частини між ${…})."""
    if lang == DEFAULT:
        return src

    def one(m):
        if m.group(3) is not None:  # `template ${x} literal`
            body = m.group(3)
            parts = re.split(r"(\$\{[^}]*\})", body)
            return "T(`" + "".join(p if p.startswith("${") else _tr_js_text(p, lang) for p in parts) + "`"
        q, body = m.group(1), m.group(2)
        out = _tr_js_text(body, lang)
        if out == body:
            return m.group(0)
        return "T(" + q + out.replace("\\", "\\\\").replace(q, "\\" + q).replace("\n", "\\n") + q
    return JS_STR.sub(one, src)


def _tr_js_text(body: str, lang: str) -> str:
    if not CYR.search(body):
        return body
    plain = body.replace("\\'", "'").replace('\\"', '"').replace("\\n", "\n")
    out = tr(plain, lang)
    if out != plain:
        return out
    # «<b>Текст</b> ще текст» усередині рядка — перекладаємо як HTML
    if "<" in plain:
        out = tr_html(plain, lang)
        if out != plain:
            return out
    return body


def _tr_json_script(tag_open: str, body: str, lang: str) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        return body
    return json.dumps(tr_obj(data, lang), ensure_ascii=False).replace("</", "<\\/")


def tr_html(html: str, lang: str) -> str:
    if lang == DEFAULT:
        return html
    out = []
    parts = TAG.split(html)
    keep_next = False          # <… data-notr>текст</…> — користувацький текст (нотатка, поле) не перекладаємо
    for idx, part in enumerate(parts):
        if not part:
            continue
        if keep_next and not part.startswith("<"):
            out.append(part)
            keep_next = False
            continue
        if part.startswith("<"):
            keep_next = not part.startswith("</") and "data-notr" in part
        if re.match(r"<option\b", part, re.I) and not re.search(r"\svalue=", part, re.I):
            # без value браузер надсилає текст опції — фіксуємо оригінал, щоб сервер отримав українське значення
            import html as H
            txt = parts[idx + 1] if idx + 1 < len(parts) else ""
            part = part[:-1] + f' value="{_attr_escape(H.unescape(txt).strip())}">'

        if part.startswith("<!--"):
            out.append(part)
        elif part[:7].lower() == "<script":
            m = re.match(r"(<script\b[^>]*>)(.*)(</script>)", part, re.S | re.I)
            if not m:
                out.append(part)
            elif "application/json" in m.group(1).lower() or "application/ld+json" in m.group(1).lower():
                out.append(m.group(1) + _tr_json_script(m.group(1), m.group(2), lang) + m.group(3))
            else:
                out.append(m.group(1) + tr_js(m.group(2), lang) + m.group(3))
        elif part[:6].lower() == "<style":
            out.append(part)
        elif part.startswith("<"):
            t = ATTR.sub(lambda m: _tr_attr(m, lang), part)
            if re.match(r"<(input|button)\b", t, re.I) and re.search(r'type="(submit|button)"', t, re.I):
                t = VALUE_ATTR.sub(lambda m: _tr_attr(m, lang), t)
            if re.match(r"<option\b", t, re.I) and 'value=""' not in t:
                pass
            out.append(t)
        else:
            out.append(_tr_text(part, lang))
    html2 = "".join(out)
    return re.sub(r'<html lang="uk"', f'<html lang="{lang}"', html2, count=1)


def _tr_text(part: str, lang: str) -> str:
    if not CYR.search(part):
        return part
    import html as H
    raw = H.unescape(part)
    out = tr(raw, lang)
    if out == raw:
        return part
    return H.escape(out, quote=False)


# ── збирання ключів (для перекладачів і тестів) ───────────────────────────────
def collect_html(html: str, sink: set):
    for part in TAG.split(html):
        if not part or part.startswith("<!--"):
            continue
        if part[:7].lower() == "<script":
            m = re.match(r"(<script\b[^>]*>)(.*)(</script>)", part, re.S | re.I)
            if not m:
                continue
            if "json" in m.group(1).lower():
                try:
                    collect_obj(json.loads(m.group(2)), sink)
                except ValueError:
                    pass
            else:
                collect_js(m.group(2), sink)
        elif part[:6].lower() == "<style":
            continue
        elif part.startswith("<"):
            for m in ATTR.finditer(part):
                _add(_attr_unescape(m.group(2)), sink)
            if re.match(r"<(input|button)\b", part, re.I):
                for m in VALUE_ATTR.finditer(part):
                    _add(_attr_unescape(m.group(2)), sink)
        else:
            import html as H
            _add(H.unescape(part), sink)


def collect_obj(obj, sink: set):
    if isinstance(obj, str):
        _add(obj, sink)
    elif isinstance(obj, list):
        for x in obj:
            collect_obj(x, sink)
    elif isinstance(obj, dict):
        for v in obj.values():
            collect_obj(v, sink)


def collect_js(src: str, sink: set):
    for m in JS_STR.finditer(src):
        if m.group(3) is not None:
            for p in re.split(r"\$\{[^}]*\}", m.group(3)):
                _add(p, sink)
        else:
            body = m.group(2).replace("\\'", "'").replace('\\"', '"').replace("\\n", "\n")
            if "<" in body and CYR.search(body):
                collect_html(body, sink)
            _add(body, sink)


def _add(text: str, sink: set):
    if text and CYR.search(text):
        k, _ = norm(text)
        if k:
            sink.add(k)
