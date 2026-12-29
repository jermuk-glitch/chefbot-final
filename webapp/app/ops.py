"""Лічильники, журнал збоїв і технічний стан ChefBot.

Правило: у журнал і в публічний стан не потрапляє нічого особистого — ні текст людини, ні логін, ні ключі.
Збій самого журналу ніколи не ламає роботу застосунку.
"""
import hashlib
import os
import traceback
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as lite_insert

from .db import ChatMessage, Counter, ErrorLog, ResetLink, SessionLocal, SupportTicket, User, engine, now_utc

_insert = pg_insert if engine.dialect.name == "postgresql" else lite_insert
KEEP_STATS_DAYS = 35


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "") or default))
    except ValueError:
        return default


# Стеля на ВСІХ людей разом за добу: витрати на спільний ключ ніколи не перевищать відомої суми. 0 — без стелі.
SHARED_TOTAL = _int_env("CHEFBOT_SHARED_TOTAL", 500)
SHARED_FRAMES_TOTAL = _int_env("CHEFBOT_SHARED_FRAMES_TOTAL", 400)   # кадри й фото холодильника


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def bump(key: str, by: int = 1, ttl: timedelta = timedelta(days=2)) -> int:
    """Додає до лічильника однією атомарною дією (кілька запитів одночасно не загублять рахунок)."""
    q = _insert(Counter).values(key=key[:120], value=by, expires_at=now_utc() + ttl)
    q = q.on_conflict_do_update(index_elements=[Counter.key], set_={"value": Counter.value + by}).returning(Counter.value)
    with SessionLocal.begin() as s:
        return s.execute(q).scalar_one()


def peek(key: str) -> int:
    with SessionLocal() as s:
        return s.scalar(select(Counter.value).where(Counter.key == key[:120])) or 0


def take(key: str, limit: int, **kw) -> bool:
    """Бере одну одиницю з ліміту. False — ліміт вичерпано (одиницю повернуто)."""
    if bump(key, **kw) <= limit:
        return True
    bump(key, -1, **kw)
    return False


def give_back(key: str) -> None:
    with SessionLocal.begin() as s:
        s.execute(update(Counter).where(Counter.key == key[:120], Counter.value > 0).values(value=Counter.value - 1))


# ── Спроби входу ─────────────────────────────────────────────────────────────
WINDOW_S = 15 * 60


def _slot() -> int:
    return int(datetime.now(timezone.utc).timestamp()) // WINDOW_S


def _try_key(what: str, who: str) -> str:
    return f"try:{what}:{hashlib.sha256(who.encode()).hexdigest()[:24]}:{_slot()}"


def too_many(what: str, who: str, limit: int) -> bool:
    return peek(_try_key(what, who)) >= limit


def failed(what: str, who: str) -> None:
    bump(_try_key(what, who), ttl=timedelta(hours=1))


# ── Статистика за день ───────────────────────────────────────────────────────
STATS = {"chat_ai": "відповіді нейромережі", "chat_code": "відповіді без нейромережі", "ai_fail": "збої нейромережі",
         "scan_ok": "сканування холодильника", "scan_fail": "збої сканування", "scan_limit": "сканування: вичерпано ліміт людини",
         "cam_fail": "камера не ввімкнулась", "http_5xx": "помилки сервера",
         "visitors": "людей заходило", "visits": "відвідувань", "minutes": "хвилин у застосунку", "login": "входів з паролем",
         "js_error": "збої в браузері", "net_fail": "обриви зв'язку", "register": "нові кабінети", "recovered": "відновлені паролі", "support": "звернення в підтримку", "support_auto": "з них відповів ChefBot", "support_more": "автовідповідь не допомогла",
         "shared_out": "вичерпано денний ліміт людини", "shared_total_out": "вичерпано спільну стелю"}


def stat(name: str) -> None:
    try:
        bump(f"stat:{today()}:{name}", ttl=timedelta(days=KEEP_STATS_DAYS))
    except Exception as e:  # журнал не має права зламати відповідь людині
        print(f"[ChefBot] статистика недоступна: {type(e).__name__}", flush=True)


def stats(day: str) -> dict:
    prefix = f"stat:{day}:"
    with SessionLocal() as s:
        rows = s.execute(select(Counter.key, Counter.value).where(Counter.key.like(prefix + "%"))).all()
    got = {k[len(prefix):]: v for k, v in rows}
    return {k: got.get(k, 0) for k in STATS}


def beat(user_id: int) -> None:
    """Сигнал «сторінка відкрита» раз на хвилину. Рахуємо лише загальні суми за день: хто саме і що робив — не зберігаємо.
    Позначка «вже був сьогодні» — знеособлений хеш, що зникає за дві доби."""
    who = hashlib.sha256(f"{user_id}:{today()}".encode()).hexdigest()[:24]
    minute = int(datetime.now(timezone.utc).timestamp()) // 60
    if bump(f"m:{who}:{minute}", ttl=timedelta(minutes=5)) > 1:      # дві вкладки — одна хвилина
        return
    if bump(f"seen:{who}") == 1:
        stat("visitors")
    last = peek(f"last:{who}")
    if minute - last > 30:                                            # пауза понад пів години — нове відвідування
        stat("visits")
    with SessionLocal.begin() as s:
        s.execute(_insert(Counter).values(key=f"last:{who}", value=minute, expires_at=now_utc() + timedelta(days=2))
                  .on_conflict_do_update(index_elements=[Counter.key], set_={"value": minute}))
    stat("minutes")
    if minute % 60 == 0:
        cleanup()


# ── Журнал збоїв ─────────────────────────────────────────────────────────────
def record_error(exc: BaseException | None, route: str, build: str = "", kind: str = "") -> str:
    """Записує клас помилки, маршрут-шаблон і рядок нашого коду. Текст помилки НЕ зберігаємо: у ньому бувають дані людини."""
    kind = (kind or type(exc).__name__)[:80]
    where = ""
    if exc is not None:
        ours = [f for f in traceback.extract_tb(exc.__traceback__) if "/app/" in f.filename.replace("\\", "/")]
        if ours:
            where = f"{ours[-1].filename.replace(chr(92), '/').rsplit('/', 1)[-1]}:{ours[-1].lineno} {ours[-1].name}"
    place = f"{route} · {where}".strip(" ·")[:200]
    fp = hashlib.sha256(f"{kind}|{place}".encode()).hexdigest()[:12]
    try:
        q = _insert(ErrorLog).values(fingerprint=fp, kind=kind, place=place, count=1, build=build[:16],
                                     first_at=now_utc(), last_at=now_utc())
        q = q.on_conflict_do_update(index_elements=[ErrorLog.fingerprint],
                                    set_={"count": ErrorLog.count + 1, "last_at": now_utc(), "build": build[:16]})
        with SessionLocal.begin() as s:
            s.execute(q)
    except Exception as e:
        print(f"[ChefBot] журнал недоступний: {type(e).__name__}; збій {kind} у {place}", flush=True)
    return fp


def errors(hours: int = 24, limit: int = 50) -> list[dict]:
    with SessionLocal() as s:
        rows = s.scalars(select(ErrorLog).where(ErrorLog.last_at >= now_utc() - timedelta(hours=hours))
                         .order_by(ErrorLog.last_at.desc()).limit(limit)).all()
    return [{"id": e.fingerprint, "kind": e.kind, "place": e.place, "count": e.count, "build": e.build,
             "first": e.first_at.isoformat(timespec="minutes"), "last": e.last_at.isoformat(timespec="minutes")} for e in rows]


def cleanup() -> None:
    """Прибирання застарілого: щоб безкоштовна база не переповнювалася службовими рядками."""
    with SessionLocal.begin() as s:
        s.execute(delete(Counter).where(Counter.expires_at < now_utc()))
        s.execute(delete(ResetLink).where(ResetLink.expires_at < now_utc()))
        s.execute(delete(ErrorLog).where(ErrorLog.last_at < now_utc() - timedelta(days=30)))


# ── Технічний стан ───────────────────────────────────────────────────────────
def status(build: str, shared_on: bool) -> dict:
    """Публічний стан для щоденного моніторингу: лише загальні числа, без жодної особистої інформації."""
    day, prev = today(), (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    try:
        checks = bump(f"check:{day}")                    # заодно перевіряємо, що лічильники справді записуються
        now, before = stats(day), stats(prev)
        used = peek(f"shared:{day}")
        errs = errors(24)
        with SessionLocal() as s:
            waiting = s.scalar(select(func.count(SupportTicket.id)).where(SupportTicket.status == "open")) or 0
    except Exception as e:
        return {"ok": False, "db": type(e).__name__, "build": build}
    problems = []
    if not shared_on:
        problems.append("shared_key_missing")
    if SHARED_TOTAL and used >= SHARED_TOTAL * .8:
        problems.append("shared_limit_near")
    if now["ai_fail"] + before["ai_fail"] >= 5:
        problems.append("ai_failing")
    if now["scan_fail"] + before["scan_fail"] + now["cam_fail"] + before["cam_fail"] >= 3:
        problems.append("scan_failing")
    if now["js_error"] + before["js_error"] >= 5:
        problems.append("browser_errors")
    if any(e["kind"] not in ("AIUnavailable", "BrowserError", "ScanError", "CameraIssue") for e in errs):
        problems.append("errors")
    if waiting:
        problems.append("support_waiting")
    ops_names = ("visitors", "visits", "minutes", "login", "register", "chat_ai", "chat_code", "ai_fail", "scan_ok", "scan_fail", "scan_limit", "cam_fail", "http_5xx", "js_error", "net_fail", "shared_out", "shared_total_out", "support", "support_auto", "support_more")
    prefix = f"topic:{prev}:"
    with SessionLocal() as s:
        topics = {k.rsplit(":", 1)[-1]: v for k, v in s.execute(select(Counter.key, Counter.value).where(
            (Counter.key.like(prefix + "%")) | (Counter.key.like(f"topic:{day}:%")))).all()}
    return {"ok": True, "db": "ok", "counting": checks > 0, "support_topics": topics, "build": build, "day": day, "problems": problems,
            "shared_key": shared_on, "shared_used": used, "shared_total": SHARED_TOTAL, "support_waiting": waiting,
            "today": {k: now[k] for k in ops_names}, "yesterday": {k: before[k] for k in ops_names},
            "errors_24h": errs[:20]}


def people() -> dict:
    """Загальні числа для адміністратора."""
    with SessionLocal() as s:
        def active(days):
            return s.scalar(select(func.count(func.distinct(ChatMessage.user_id)))
                            .where(ChatMessage.created_at >= now_utc() - timedelta(days=days))) or 0
        return {"total": s.scalar(select(func.count(User.id))) or 0, "week": active(7), "month": active(30),
                "own_key": s.scalar(select(func.count(User.id)).where(User.api_key_enc.is_not(None))) or 0}
