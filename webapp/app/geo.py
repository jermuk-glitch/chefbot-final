"""Пошук будь-якого населеного пункту: міста, містечка, селища, села — в Україні й за кордоном.

Джерело — відкриті дані OpenStreetMap через геокодер Photon (photon.komoot.io; © учасники OpenStreetMap, ODbL).
Адресу геокодера можна змінити змінною GEOCODER_URL (наприклад, на власний Photon для комерційного запуску).

Приватність: у геокодер іде лише текст, який людина ввела в пошук («Броди», «Garmisch»). Її координати,
логін і список покупок туди не передаються. Відповіді кешуються в пам'яті на добу.
"""
from __future__ import annotations

import os
import threading
import time

import httpx

API = os.getenv("GEOCODER_URL", "https://photon.komoot.io/api/")
UA = "ChefBot/1.0 (+https://chefbot-web.onrender.com/help)"
TIMEOUT = 5
TTL = 24 * 3600
LIMIT = 8
# Що вважаємо населеним пунктом (теги place=* в OpenStreetMap).
PLACES = {"city": "місто", "town": "місто", "village": "село", "hamlet": "селище", "suburb": "район",
          "municipality": "громада", "borough": "район", "locality": "місцевість", "quarter": "район"}
PHOTON_LANGS = {"en", "de", "fr", "it"}   # українською Photon віддає місцеву назву — для України це і є українська

_cache: dict[tuple, tuple[float, list]] = {}
_lock = threading.Lock()


def _label(p: dict) -> str:
    parts = [p.get("name")]
    for k in ("county", "state", "country"):
        v = p.get(k)
        if v and v not in parts:
            parts.append(v)
    return ", ".join(x for x in parts if x)


def _parse(data: dict) -> list[dict]:
    out, seen = [], set()
    for f in data.get("features") or []:
        p = f.get("properties") or {}
        coords = (f.get("geometry") or {}).get("coordinates") or []
        if p.get("osm_key") != "place" or p.get("osm_value") not in PLACES or len(coords) != 2 or not p.get("name"):
            continue
        lng, lat = float(coords[0]), float(coords[1])
        label = _label(p)
        key = (label, round(lat, 2), round(lng, 2))
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": p["name"], "label": label, "country": p.get("country", ""),
                    "cc": (p.get("countrycode") or "").upper(), "kind": PLACES[p["osm_value"]],
                    "lat": round(lat, 4), "lng": round(lng, 4)})
    return out


def search(query: str, lang: str = "uk", near: tuple[float, float] | None = None) -> list[dict]:
    """Населені пункти за назвою (будь-яка країна). Порожній список — нічого не знайдено."""
    q = " ".join((query or "").split())[:80]
    if len(q) < 2:
        return []
    key = (q.lower(), lang, near and (round(near[0], 1), round(near[1], 1)))
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]
    params = [("q", q), ("limit", "20"), ("osm_tag", "place")]
    if lang in PHOTON_LANGS:
        params.append(("lang", lang))
    if near:   # підказки ближче до вже вибраного місця йдуть першими
        params += [("lat", f"{near[0]:.2f}"), ("lon", f"{near[1]:.2f}")]
    r = httpx.get(API, params=params, headers={"User-Agent": UA}, timeout=TIMEOUT)
    r.raise_for_status()
    rows = _parse(r.json())[:LIMIT]
    with _lock:
        if len(_cache) > 2000:
            _cache.clear()
        _cache[key] = (now, rows)
    return rows
