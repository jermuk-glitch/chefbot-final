"""Власний довідник населених пунктів України: міста, смт, селища, села, хутори — понад 28 тисяч.

Дані — відкрита карта OpenStreetMap (© учасники OpenStreetMap, ODbL), зібрані по областях і стиснуті
в app/data/ua_places.tsv.gz. Пошук іде локально, в пам'яті сервера: працює миттєво й без зовнішніх сервісів,
тож село знайдеться, навіть якщо геокодер недоступний. Для інших країн і того, чого тут немає, лишається Photon.

Рядок файла: назва \t тип (city|town|village|hamlet) \t код області (UA-05) \t широта \t довгота \t найближче місто
"""
from __future__ import annotations

import gzip
import math
import pathlib
import re
import threading

FILE = pathlib.Path(__file__).parent / "data" / "ua_places.tsv.gz"
OBLASTS = {
    "UA-05": "Вінницька область", "UA-07": "Волинська область", "UA-09": "Луганська область",
    "UA-12": "Дніпропетровська область", "UA-14": "Донецька область", "UA-18": "Житомирська область",
    "UA-21": "Закарпатська область", "UA-23": "Запорізька область", "UA-26": "Івано-Франківська область",
    "UA-30": "Київ", "UA-32": "Київська область", "UA-35": "Кіровоградська область", "UA-40": "Севастополь",
    "UA-43": "Автономна Республіка Крим", "UA-46": "Львівська область", "UA-48": "Миколаївська область",
    "UA-51": "Одеська область", "UA-53": "Полтавська область", "UA-56": "Рівненська область",
    "UA-59": "Сумська область", "UA-61": "Тернопільська область", "UA-63": "Харківська область",
    "UA-65": "Херсонська область", "UA-68": "Хмельницька область", "UA-71": "Черкаська область",
    "UA-74": "Чернігівська область", "UA-77": "Чернівецька область",
}
KINDS = {"city": "місто", "town": "місто", "village": "село", "hamlet": "селище"}
RANK = {"city": 0, "town": 1, "village": 2, "hamlet": 3}
LIMIT = 8

_rows: list[tuple] | None = None
_lock = threading.Lock()


def norm(s: str) -> str:
    s = (s or "").lower().replace("’", "'").replace("ʼ", "'").replace("`", "'").replace("ё", "е")
    return re.sub(r"[\s\-]+", " ", s).strip()


def _load() -> list[tuple]:
    global _rows
    if _rows is None:
        with _lock:
            if _rows is None:
                rows = []
                if FILE.exists():
                    with gzip.open(FILE, "rt", encoding="utf-8") as f:
                        for line in f:
                            p = line.rstrip("\n").split("\t")
                            if len(p) >= 5:
                                rows.append((norm(p[0]), p[0], p[1], p[2], float(p[3]), float(p[4]),
                                             p[5] if len(p) > 5 else ""))
                _rows = rows
    return _rows


def count() -> int:
    return len(_load())


def _km(a, b, c, d) -> float:
    x = math.radians(d - b) * math.cos(math.radians((a + c) / 2))
    return 6371 * math.hypot(x, math.radians(c - a))


def search(query: str, near: tuple[float, float] | None = None) -> list[dict]:
    """«Вапнярка», «вапн», «Вапнярка Вінницька», «Буки Житомирська» → населені пункти України."""
    q = norm(query)
    if len(q) < 2:
        return []
    rows = _load()
    words = q.split()
    found = []
    # назва може складатися з кількох слів («Нова Ушиця»); решта слів — уточнення (область, найближче місто)
    for k in range(len(words), 0, -1):
        name, rest = " ".join(words[:k]), words[k:]
        hits = [r for r in rows if r[0].startswith(name)]
        if rest:
            hits = [r for r in hits if all(any(w2.startswith(w) for w2 in norm(OBLASTS.get(r[3], "") + " " + r[6]).split())
                                           for w in rest)]
        if hits:
            found = hits
            break

    def key(r):
        exact = 0 if r[0] == " ".join(words[:max(1, len(words))]) or r[0] == words[0] else 1
        dist = _km(near[0], near[1], r[4], r[5]) if near else 0
        return (exact, RANK.get(r[2], 4), dist, r[1])
    found.sort(key=key)
    names = {}
    for r in found[:200]:
        names[(r[1], r[3])] = names.get((r[1], r[3]), 0) + 1
    out = []
    for r in found[:LIMIT]:
        region = OBLASTS.get(r[3], "")
        parts = [r[1]]
        if names.get((r[1], r[3]), 0) > 1 and r[6] and r[6] != r[1] and r[2] in ("village", "hamlet"):
            parts.append(f"поруч: {r[6]}")       # однакові назви в одній області — розрізняємо найближчим містом
        if region and region != r[1]:
            parts.append(region)
        parts.append("Україна")
        out.append({"name": r[1], "label": ", ".join(parts), "country": "Україна", "cc": "UA",
                    "kind": KINDS.get(r[2], "населений пункт"), "lat": round(r[4], 4), "lng": round(r[5], 4)})
    return out


# ── Поповнення бази: нові населені пункти, яких не було в довіднику ───────────
# Коли людина шукає село чи місто, якого тут немає, сайт знаходить його на відкритій карті (Photon / Nominatim)
# і записує в таблицю learned_places. Далі пункт знаходиться миттєво для всіх — навіть без зовнішніх сервісів.
MAX_LEARN_PER_QUERY = 5
_learned: list[dict] | None = None
_learn_lock = threading.Lock()


def _db():
    from .db import LearnedPlace, SessionLocal
    return LearnedPlace, SessionLocal


def _learned_rows() -> list[dict]:
    global _learned
    if _learned is None:
        with _learn_lock:
            if _learned is None:
                LearnedPlace, SessionLocal = _db()
                try:
                    with SessionLocal() as s:
                        _learned = [_row(lp) for lp in s.query(LearnedPlace).all()]
                except Exception as e:          # таблиці ще немає (перший запуск) — почнемо з порожньої
                    print(f"[ChefBot] learned places: {type(e).__name__}: {e}")
                    _learned = []
    return _learned


def _names(raw) -> dict:
    import json
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _row(lp) -> dict:
    return {"id": lp.id, "norm": lp.norm, "name": lp.name, "label": lp.label, "kind": lp.kind, "country": lp.country,
            "cc": lp.cc, "lat": lp.lat, "lng": lp.lng, "verified": lp.verified, "added_by": lp.added_by,
            "names": _names(getattr(lp, "names", None))}


def known(name: str, lat: float, lng: float, user_id: int | None = None) -> bool:
    """Чи вже є цей пункт (та сама назва в межах ~3 км) у довіднику або серед доданих."""
    n = norm(name)
    for r in _load():
        if r[0] == n and abs(r[4] - lat) < 0.03 and abs(r[5] - lng) < 0.045:
            return True
    for r in _learned_rows():
        if r["norm"] == n and abs(r["lat"] - lat) < 0.03 and abs(r["lng"] - lng) < 0.045 and \
                (r["verified"] or r["added_by"] == user_id):
            return True
    return False


def _valid(p: dict) -> bool:
    try:
        lat, lng = float(p["lat"]), float(p["lng"])
    except (KeyError, TypeError, ValueError):
        return False
    name = str(p.get("name") or "").strip()
    return (-90 <= lat <= 90 and -180 <= lng <= 180 and 1 < len(name) <= 80 and not re.search(r"[<>{}\\|\t\n]", name)
            and len(str(p.get("label") or "")) <= 200)


def learn(places: list[dict], source: str, verified: bool = True, user_id: int | None = None,
          query: str = "") -> list[str]:
    """Додає в базу пункти, яких ще немає. Повертає назви доданих. Перевірений пункт, що вже чекав
    підтвердження (прийшов із браузера), стає видимим для всіх."""
    LearnedPlace, SessionLocal = _db()
    rows, added = _learned_rows(), []
    qn = norm(query)
    with _learn_lock, SessionLocal.begin() as s:
        for p in places:
            if len(added) >= MAX_LEARN_PER_QUERY or not _valid(p):
                continue
            n, lat, lng = norm(p["name"]), round(float(p["lat"]), 4), round(float(p["lng"]), 4)
            if any(r[0] == n and abs(r[4] - lat) < 0.03 and abs(r[5] - lng) < 0.045 for r in _load()):
                continue
            same = [r for r in rows if r["norm"] == n and abs(r["lat"] - lat) < 0.03 and abs(r["lng"] - lng) < 0.045]
            if same:
                r = same[0]
                lp = s.get(LearnedPlace, r["id"])
                if lp is None:
                    continue
                lp.uses = (lp.uses or 0) + 1
                if p.get("i18n"):                     # переклади назви іншими мовами — доповнюємо
                    merged = dict(r.get("names") or {})
                    merged.update(p["i18n"])
                    lp.names = __import__("json").dumps(merged, ensure_ascii=False)[:4000]
                    r["names"] = merged
                if verified and not lp.verified:      # браузерний пункт підтвердився картою — тепер для всіх
                    lp.verified, lp.source, lp.label = True, source, str(p.get("label") or lp.label)[:200]
                    r.update(verified=True, label=lp.label)
                continue
            lp = LearnedPlace(name=str(p["name"]).strip()[:80], norm=n[:80], label=str(p.get("label") or p["name"])[:200],
                              kind=str(p.get("kind") or "")[:24], country=str(p.get("country") or "")[:60],
                              cc=str(p.get("cc") or "")[:4].upper(), lat=lat, lng=lng, source=source[:16],
                              verified=verified, added_by=None if verified else user_id,
                              names=__import__("json").dumps(p.get("i18n") or {}, ensure_ascii=False)[:4000])
            s.add(lp)
            s.flush()
            rows.append(_row(lp))
            added.append(lp.name)
    if added:
        print(f"[ChefBot] learned places ({source}, verified={verified}): {', '.join(added)}")
    return added


def search_learned(query: str, user_id: int | None = None, near: tuple[float, float] | None = None,
                   lang: str = "uk") -> list[dict]:
    """Пошук серед доданих пунктів — за місцевою назвою або за перекладом («Munich» знайде «München»).
    Показуємо мовою людини, якщо переклад є, інакше — місцеву назву."""
    q = norm(query)
    if len(q) < 2:
        return []
    words = q.split()
    hits = []
    for r in _learned_rows():
        if not (r["verified"] or (user_id and r["added_by"] == user_id)):
            continue
        variants = [(r["norm"], norm(r["label"]))] + [(norm(v.get("name", "")), norm(v.get("label", "")))
                                                     for v in (r.get("names") or {}).values() if isinstance(v, dict)]
        for nm, lb in variants:
            if nm.startswith(q) or (len(words) > 1 and nm.startswith(words[0]) and all(w in lb for w in words[1:])):
                hits.append((nm != q, r))
                break
    hits.sort(key=lambda h: (h[0], _km(near[0], near[1], h[1]["lat"], h[1]["lng"]) if near else 0, h[1]["name"]))
    out = []
    for _, r in hits[:LIMIT]:
        tr = (r.get("names") or {}).get(lang) if lang != "uk" else None
        out.append({"name": (tr or {}).get("name") or r["name"], "label": (tr or {}).get("label") or r["label"],
                    "country": r["country"], "cc": r["cc"], "kind": r["kind"], "lat": r["lat"], "lng": r["lng"]})
    return out


def reset_learned_cache() -> None:
    global _learned
    _learned = None
