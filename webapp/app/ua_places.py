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
