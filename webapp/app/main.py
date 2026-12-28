"""Веб-застосунок ChefBot (FastAPI).

Кожен користувач має власний кабінет: свій Gemini-ключ, родину з алергіями, обране,
власні рецепти, список покупок і історію чату. Усі запити до БД фільтруються за user_id із сесії.
"""
import base64
import os
import re
import secrets
import time
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

os.environ.setdefault("AGNO_TELEMETRY", "false")

from starlette.concurrency import run_in_threadpool
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from starlette.middleware.sessions import SessionMiddleware

from . import agent as cb_agent
from . import assist, faq, ops
from . import fridge_scan, geo, ua_places, i18n, importer, prices, kitchen, share, shops
from .db import (USER_TABLES, ChatMessage, Favorite, FamilyMember, Household, HouseholdMember, OwnRecipe, RecipeNote,
                 SessionLocal, ShoppingItem, User, household_of, note_of, notes_of, shop_users,
                 family_of, favorites_of, get_or_create_profile, init_db, menu_of, own_recipes_of, prefs_of, profile_of, save_menu,
                 update_prefs,
                 shopping_of, split_list)
from .security import (APP_SECRET, HAS_ENCRYPTION_KEY, IS_DEV_SECRET, blind_index, decrypt_key, encrypt_key,
                       hash_password, mask_key, verify_password)

BASE_DIR = Path(__file__).parent
MAX_MESSAGE_CHARS = 2000
# Спільний ключ ChefBot: людина без власного ключа може одразу спробувати чат — з денним лімітом.
def _clean_key(raw: str) -> str:
    """Ключ зі змінної середовища: прибирає пробіли, лапки, «НАЗВА=» і зайвий текст навколо самого ключа."""
    raw = (raw or "").strip()
    m = re.search(r"AIza[0-9A-Za-z_\-]{30,}|AQ\.[0-9A-Za-z_.\-]{10,}", raw)
    return m.group(0) if m else raw.strip("\"' ")


SHARED_KEY = _clean_key(os.getenv("CHEFBOT_SHARED_KEY", ""))
SHARED_DAILY = max(1, int(os.getenv("CHEFBOT_SHARED_DAILY", "30") or 30))


def _quota_key(user_id: int) -> str:
    return f"quota:{user_id}:{ops.today()}"


def shared_used_today(user_id: int) -> int:
    """Скільки запитів до спільної нейромережі людина вже зробила сьогодні (UTC).
    Окремий лічильник: очищення історії чату ліміт не обнуляє."""
    return ops.peek(_quota_key(user_id))


def take_shared(user_id: int) -> str:
    """Бере один запит зі спільного ключа. Повертає "" — можна, інакше причину відмови."""
    if not ops.take(_quota_key(user_id), SHARED_DAILY):
        return "shared_out"
    if ops.SHARED_TOTAL and not ops.take(f"shared:{ops.today()}", ops.SHARED_TOTAL):
        ops.give_back(_quota_key(user_id))
        return "shared_total_out"
    if not ops.SHARED_TOTAL:
        ops.bump(f"shared:{ops.today()}")
    return ""


def give_back_shared(user_id: int) -> None:
    ops.give_back(_quota_key(user_id))
    ops.give_back(f"shared:{ops.today()}")


def chat_key(user: User) -> tuple[str | None, bool]:
    """(ключ, чи це спільний ключ). Власний ключ має пріоритет і не має лімітів."""
    own = decrypt_key(user.api_key_enc)
    if own:
        return own, False
    return (SHARED_KEY or None), bool(SHARED_KEY)
AISTUDIO_KEYS_URL = "https://aistudio.google.com/api-keys"


@asynccontextmanager
async def lifespan(_app):
    # діагностика без розкриття ключа: лише чи задано, формат і довжина (видно в логах Render)
    if SHARED_KEY:
        shape = "AIza…" if SHARED_KEY.startswith("AIza") else "AQ.…" if SHARED_KEY.startswith("AQ.") else "невідомий формат"
        print(f"[ChefBot] Спільний ключ: задано, {shape}, {len(SHARED_KEY)} симв.; ліміт {SHARED_DAILY}/день", flush=True)
    else:
        print("[ChefBot] Спільний ключ не задано: чат лише з власним ключем користувача", flush=True)
    if os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RENDER"):  # на хостингу без секретів не стартуємо
        if IS_DEV_SECRET:
            raise RuntimeError("Задайте змінну APP_SECRET на хостингу: без неї сесії не захищені.")
        if not HAS_ENCRYPTION_KEY:
            raise RuntimeError("Задайте змінну ENCRYPTION_KEY на хостингу: нею шифруються всі дані користувачів.")
    init_db()
    ops.cleanup()
    yield


# Сесія: «Запам'ятати мене» — кабінет відкритий пів року (термін продовжується з кожним візитом);
# без позначки — 12 годин, для чужого комп'ютера.
SESSION_DAYS = 180
SHORT_SESSION = 12 * 3600
# Сторінки, на які повертаємо людину після повторного входу.
RESUME_PATHS = ("/fridge", "/household", "/chat", "/recipes", "/my-recipes", "/menu", "/favorites", "/cabinet", "/family", "/shopping",
                "/guide", "/settings", "/help", "/prices", "/support")

app = FastAPI(title="ChefBot", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=APP_SECRET, session_cookie="chefbot_session",
                   max_age=SESSION_DAYS * 24 * 3600, same_site="lax",
                   https_only=os.getenv("COOKIE_SECURE", "false").lower() == "true")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


# ── Застосунок на телефоні (PWA): service worker має жити в корені сайту ──
@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(BASE_DIR / "static" / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/version", include_in_schema=False)
def version():
    return JSONResponse({"v": BUILD}, headers={"Cache-Control": "no-store"})


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return FileResponse(BASE_DIR / "static" / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/offline", response_class=HTMLResponse, include_in_schema=False)
def offline(request: Request):
    return render(request, "offline.html")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


# Версія стилів і скриптів: змінюється з кожним оновленням файлів, тож браузер і застосунок на телефоні
# одразу беруть нові, а не старі з кешу (посилання виду /static/style.css?v=3f2a9c1b).
def _asset_version() -> str:
    import hashlib
    h = hashlib.sha1()
    for name in ("style.css", "home.js", "chat.js", "quick.js"):
        try:
            h.update((BASE_DIR / "static" / name).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:10]


templates.env.globals["v"] = _asset_version()


# Версія всього сайту: на Render — коміт, з якого зібрано сервер; локально — відбиток файлів.
# Відкриті вкладки й застосунок на телефоні питають /version і, коли вона змінилася, підтягують оновлення.
def _build_version() -> str:
    commit = os.getenv("RENDER_GIT_COMMIT", "")
    if commit:
        return commit[:12]
    import hashlib
    h = hashlib.sha1()
    for f in sorted(BASE_DIR.rglob("*")):
        if f.is_file() and f.suffix in {".py", ".html", ".css", ".js", ".json"} and "__pycache__" not in f.parts:
            h.update(f.read_bytes())
    return h.hexdigest()[:12]


BUILD = _build_version()
templates.env.globals["build"] = BUILD


# ── Допоміжне ────────────────────────────────────────────────────────────────
def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, token: str | None):
    if not token or not secrets.compare_digest(token.encode(), request.session.get("csrf", "").encode()):
        raise HTTPException(status_code=400, detail="Сесія застаріла. Оновіть сторінку і спробуйте ще раз.")


def current_user(request: Request) -> User | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    exp = request.session.get("exp")
    if exp and time.time() > exp:  # короткий сеанс без «Запам'ятати мене» закінчився
        request.session.clear()
        return None
    with SessionLocal() as s:
        user = s.get(User, user_id)
    if user is None:
        return None
    pv = request.session.get("pv")
    if pv is None:                                   # сеанс, відкритий до цього оновлення, — лишається чинним
        request.session["pv"] = password_mark(user)
    elif pv != password_mark(user):                  # пароль змінено — старі сеанси на інших пристроях закриваються
        request.session.clear()
        return None
    return user


def password_mark(user: User) -> str:
    return blind_index("session:" + user.password_hash)[:16]


def safe_next(value: str | None) -> str:
    """Лише внутрішня адреса сайту: «/menu», а не «//чужий-сайт» чи «https://…»."""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or value.startswith("/login") \
            or value.startswith("/register") or value.startswith("/logout"):
        return ""
    return value[:300]


def require_user(request: Request) -> User:
    user = current_user(request)
    if user is None:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        nxt = safe_next(target) if request.method == "GET" else ""
        raise HTTPException(status_code=303, headers={"Location": "/login" + (f"?next={quote(nxt)}" if nxt else "")})
    return user


def wants_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("accept") or "")


def safe_back(back: str, default: str) -> str:
    return back if back.startswith("/") and not back.startswith("//") else default


def start_session(request: Request, user_id: int, remember: bool = True):
    """Позначка «Запам'ятати мене» є у формі (remember_box); клієнт без неї отримує звичайний довгий сеанс."""
    request.session.clear()
    request.session["user_id"] = user_id
    with SessionLocal() as s:
        request.session["pv"] = password_mark(s.get(User, user_id))
    if not remember:
        request.session["exp"] = int(time.time()) + SHORT_SESSION


def after_login_url(user_id: int, nxt: str, default: str) -> str:
    """Куди повернути після входу: на сторінку з посилання, інакше туди, де людина була минулого разу."""
    if safe_next(nxt):
        return safe_next(nxt)
    with SessionLocal() as s:
        last = safe_next(prefs_of(s, user_id).get("last_path"))
    return last or default


def render(request: Request, name: str, **ctx):
    user = ctx.setdefault("user", current_user(request))
    ctx["csrf"] = csrf_token(request)
    ctx.setdefault("theme", None)
    if user is not None:
        with SessionLocal() as s:
            prefs = prefs_of(s, user.id)
        ctx["theme"] = prefs.get("theme")
        ctx.setdefault("saved_dish", prefs.get("dish"))
        path = request.url.path
        if request.method == "GET" and path.startswith(RESUME_PATHS):
            target = path + (f"?{request.url.query}" if request.url.query and path != "/chat" else "")
            if prefs.get("last_path") != target:
                with SessionLocal.begin() as s:
                    update_prefs(s, user.id, last_path=target)
    lang = ctx["lang"] = get_lang(request)
    ctx["langs"], ctx["lang_short"] = i18n.LANGS, i18n.SHORT
    ctx["tr_runtime"] = runtime_dict(lang)
    html = templates.get_template(name).render({"request": request, **ctx})
    return HTMLResponse(i18n.tr_html(html, lang))


def get_lang(request: Request) -> str:
    return i18n.pick(request.cookies.get(i18n.COOKIE))


def jresp(request: Request, data, status_code: int = 200) -> JSONResponse:
    """JSON-відповідь мовою інтерфейсу (помилки, підтвердження)."""
    return JSONResponse(i18n.tr_obj(data, get_lang(request)), status_code=status_code)


# Рядки, що JS перекладає під час роботи (одиниці мір і продукти в перерахунку): невеликий словник у сторінці.
def runtime_dict(lang: str) -> dict:
    if lang == i18n.DEFAULT:
        return {}
    keys = ["склянка", "склянки", "склянок", "ст. л.", "ч. л.", "мл", "л", "г", "кг", "— продукт —"] + list(kitchen.DENSITY)
    return {k: i18n.tr(k, lang) for k in keys if i18n.tr(k, lang) != k}


@app.get("/lang/{code}", include_in_schema=False)
def set_lang(request: Request, code: str, next: str = "/"):
    code = i18n.pick(code)
    nxt = (next or "").strip()
    if re.fullmatch(r"/(login|register)(\?[^\\]{0,250})?", nxt):   # сторінки входу — лишаємось на них
        target = nxt
    else:
        target = safe_next(nxt) or "/"
    resp = redirect(target)
    resp.set_cookie(i18n.COOKIE, code, max_age=SESSION_DAYS * 24 * 3600, samesite="lax", secure=os.getenv("COOKIE_SECURE", "false").lower() == "true")
    user = current_user(request)
    if user:
        with SessionLocal.begin() as s:
            update_prefs(s, user.id, lang=code)
    return resp


@app.get("/js/{lang}/{name}", include_in_schema=False)
def js_file(lang: str, name: str):
    """Скрипти з перекладеними підписами T("…") для обраної мови."""
    if name not in ("home.js", "chat.js", "quick.js"):
        raise HTTPException(404)
    src = (BASE_DIR / "static" / name).read_text(encoding="utf-8")
    return Response(i18n.tr_js(src, i18n.pick(lang)), media_type="application/javascript",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


def redirect(url: str):
    return RedirectResponse(url, status_code=303)


def user_pool(user_id: int) -> tuple[list[dict], list[dict], set[str], dict]:
    with SessionLocal() as s:
        return (kitchen.all_recipes(own_recipes_of(s, user_id)), family_of(s, user_id), favorites_of(s, user_id),
                profile_of(s, user_id))


def card(r: dict, family: list[dict], favs: set[str], profile: dict | None = None, notes: dict | None = None) -> dict:
    return {**r, "my_rating": ((notes or {}).get(r["key"]) or {}).get("rating"), "conflicts": kitchen.conflicts(r, family, profile), "fav": r["key"] in favs,
            "allergens": kitchen.recipe_allergens(r), "diets_ok": kitchen.fits_diets(r)}


# ── Вхід ─────────────────────────────────────────────────────────────────────
@app.get("/", include_in_schema=False)
def index(request: Request):
    return redirect("/chat" if current_user(request) else "/login")


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, next: str = ""):
    user = current_user(request)
    if user:
        return redirect(after_login_url(user.id, next, "/chat"))
    return render(request, "auth.html", mode="register", error=None, next=safe_next(next))


@app.post("/register")
def register(request: Request, username: str = Form(...), password: str = Form(...), csrf: str = Form(None),
             remember: str = Form(None), remember_box: str = Form(None), next: str = Form("")):
    check_csrf(request, csrf)
    username = username.strip().lower()
    error = None
    if not (3 <= len(username) <= 40) or not username.replace("_", "").replace("-", "").replace(".", "").isalnum():
        error = "Логін: 3–40 символів, літери, цифри, «_», «-», «.»."
    elif len(password) < 8:
        error = "Пароль має бути не коротшим за 8 символів."
    with SessionLocal.begin() as s:
        if not error and s.scalar(select(User).where(User.username_hash == blind_index(username))):
            error = "Такий логін уже зайнятий."
        if error:
            return render(request, "auth.html", mode="register", error=error, next=safe_next(next))
        user = User(username=username, username_hash=blind_index(username), password_hash=hash_password(password))
        s.add(user)
        s.flush()
        user_id = user.id
    ops.stat("register")
    start_session(request, user_id, remember=bool(remember) or not remember_box)
    if get_lang(request) != i18n.DEFAULT:
        with SessionLocal.begin() as s:
            update_prefs(s, user_id, lang=get_lang(request))
    return redirect(safe_next(next) or ("/chat" if SHARED_KEY else "/settings?welcome=1"))


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = ""):
    user = current_user(request)
    if user:  # сеанс ще живий — одразу в кабінет, без повторного введення пароля
        return redirect(after_login_url(user.id, next, "/chat"))
    return render(request, "auth.html", mode="login", error=None, next=safe_next(next))


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), csrf: str = Form(None),
          remember: str = Form(None), remember_box: str = Form(None), next: str = Form("")):
    check_csrf(request, csrf)
    who = blind_index(username)
    if ops.too_many("login", who, 10):
        return render(request, "auth.html", mode="login", error="Забагато спроб. Спробуйте за 15 хвилин.", next=safe_next(next))
    with SessionLocal() as s:
        user = s.scalar(select(User).where(User.username_hash == who))
    if not user or not verify_password(password, user.password_hash):
        ops.failed("login", who)
        return render(request, "auth.html", mode="login", error="Невірний логін або пароль.", next=safe_next(next))
    ops.stat("login")
    start_session(request, user.id, remember=bool(remember) or not remember_box)
    resp = redirect(after_login_url(user.id, next, "/chat" if user.api_key_enc or SHARED_KEY else "/settings"))
    with SessionLocal() as s:
        saved_lang = prefs_of(s, user.id).get("lang")
    if saved_lang in i18n.LANGS and saved_lang != request.cookies.get(i18n.COOKIE):
        resp.set_cookie(i18n.COOKIE, saved_lang, max_age=SESSION_DAYS * 24 * 3600, samesite="lax",
                        secure=os.getenv("COOKIE_SECURE", "false").lower() == "true")
    return resp


class PrefsIn(BaseModel):
    theme: str | None = None
    dish: str | None = None


@app.post("/prefs")
def save_prefs(request: Request, data: PrefsIn, user: User = Depends(require_user)):
    """Тема й обрана страва на головній: зберігаються в кабінеті, тож однакові на всіх пристроях."""
    check_csrf(request, request.headers.get("x-csrf-token"))
    changes = {}
    if data.theme in ("light", "dark"):
        changes["theme"] = data.theme
    if data.dish and re.fullmatch(r"[ru]\d{1,6}", data.dish):
        changes["dish"] = data.dish
    if changes:
        with SessionLocal.begin() as s:
            update_prefs(s, user.id, **changes)
    return {"ok": True}


@app.post("/logout")
def logout(request: Request, csrf: str = Form(None)):
    check_csrf(request, csrf)
    request.session.clear()
    return redirect("/login")


# ── Чат ──────────────────────────────────────────────────────────────────────
def side_data(user_id: int) -> dict:
    with SessionLocal() as s:
        family = family_of(s, user_id)
        profile = profile_of(s, user_id)
        favs = len(favorites_of(s, user_id))
        shop = [{"name": i.name, "qty": i.qty} for i in shopping_of(s, user_id) if not i.done]
    return {"family": family, "profile": profile, "favorites": favs, "shopping": shop[:12], "shopping_total": len(shop)}


@app.get("/chat", response_class=HTMLResponse)
def chat_page(request: Request, user: User = Depends(require_user), ready: int = 0, added: int = 0):
    with SessionLocal() as s:
        rows = s.scalars(select(ChatMessage).where(ChatMessage.user_id == user.id).order_by(ChatMessage.id)).all()
    history = [{"role": m.role, "content": m.content, "tools": split_list(m.tools)} for m in rows]
    own = bool(user.api_key_enc)
    quota = None if own or not SHARED_KEY else max(0, SHARED_DAILY - shared_used_today(user.id))
    return render(request, "chat.html", history=history, no_code=len(rows) >= 2 and not care.has_code(user.id), has_key=own or bool(SHARED_KEY), own_key=own, quota=quota,
                  quota_total=SHARED_DAILY, side=side_data(user.id),
                  ready=ready, added=added, **chat_mood(user))


FEATURED_KEY = "r09"  # страва на головній за замовчуванням — паста з креветками у вершковому соусі


def chat_mood(user: User) -> dict:
    """Привітання за часом доби (Київ) і три страви «на зараз» з фото — без конфліктів з дієтами й алергіями."""
    import random
    from datetime import datetime
    from zoneinfo import ZoneInfo
    h = datetime.now(ZoneInfo("Europe/Kyiv")).hour
    pool, family, favs, profile = user_pool(user.id)
    name = (profile or {}).get("name") or user.username
    if 5 <= h < 11:
        hello, moment, cats = "Доброго ранку", "до сніданку", {"Сніданок"}
    elif 11 <= h < 17:
        hello, moment, cats = "Добрий день", "на обід", {"Суп", "Щодня", "Гарнір", "Овочеве", "Легке"}
    elif 17 <= h < 23:
        hello, moment, cats = "Добрий вечір", "на вечерю", {"Вечеря", "Легке", "Родинне", "Святкове"}
    else:
        hello, moment, cats = "Доброї ночі", "на завтра", {"Сніданок", "Десерт"}
    ok = [r for r in pool if r.get("img") and not kitchen.conflicts(r, family, profile)]
    pick = [r for r in ok if r.get("category") in cats] or ok
    rnd = random.Random(f"{user.id}-{datetime.now(ZoneInfo('Europe/Kyiv')).date()}-{h // 3}")
    picks = rnd.sample(pick, min(3, len(pick)))
    book = [recipe_view(r, family, profile, favs) for r in pool]
    with SessionLocal() as s:
        saved_dish = prefs_of(s, user.id).get("dish")  # страва, яку людина відкривала минулого разу
    now = datetime.now(ZoneInfo("Europe/Kyiv"))
    tips = [{"t": t[0], "x": t[1]} for t in (kitchen.TIPS + kitchen.TIPS_MORE)]
    tip_start = now.timetuple().tm_yday % len(tips)
    season = {"month": kitchen.MONTHS_UA[now.month - 1], "list": kitchen.SEASONAL[now.month]}
    oven = kitchen.OVEN[:4]
    return {"hello": hello, "hello_name": name, "moment": moment, "book": book,
            "cats": sorted({b["cat"] for b in book if b["cat"]}), "family_n": len(family),
            "tips": tips, "tip_start": tip_start, "season": season, "oven": oven,
            "conv": {"vol": kitchen.VOLUME_ML, "mass": kitchen.MASS_G, "dens": kitchen.DENSITY},
            "first_key": next((b["key"] for b in book if b["key"] == saved_dish), None)
                         or next((b["key"] for b in book if b["key"] == FEATURED_KEY and not b.get("conflicts")),
                                 picks[0]["key"] if picks else ""),
            "picks": [{"key": r["key"], "name": r["name"], "img": r["img"], "time": r.get("time", ""),
                       "kcal": (kitchen.nutrition(r) or {}).get("kcal")} for r in picks],
            "moods": list(kitchen.COLLECTIONS)}


class ChatIn(BaseModel):
    message: str


@app.post("/api/chat")
def api_chat(request: Request, body: ChatIn, user: User = Depends(require_user)):
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    text = body.message.strip()
    if not text:
        return jresp(request, {"error": "Порожнє повідомлення."}, status_code=400)
    if len(text) > MAX_MESSAGE_CHARS:
        return jresp(request, {"error": f"Повідомлення задовге (максимум {MAX_MESSAGE_CHARS} символів)."}, status_code=400)
    reply, shared = answer_somehow(user, text, get_lang(request))
    api_failed = "помилка API" in reply.tools
    with SessionLocal.begin() as s:
        if not api_failed:  # помилки API в історію не пишемо — «Спитати ще раз» надішле те саме
            s.add(ChatMessage(user_id=user.id, role="user", content=text))
            s.add(ChatMessage(user_id=user.id, role="assistant", content=reply.text,
                              tools=",".join(reply.tools), is_fixed=reply.fixed))
    quota = max(0, SHARED_DAILY - shared_used_today(user.id)) if shared else None
    if CODE_TAG in reply.tools or api_failed:       # відповідь самого коду складається з рядків бази — перекладаємо кожен
        reply.text = assist.translate(reply.text, get_lang(request))
    return jresp(request, {"reply": reply.text, "tools": reply.tools, "corrected": reply.corrected, "side": side_data(user.id), "quota": quota,
            "error": api_failed, "retryable": reply.retryable, "model": reply.model, "debug": reply.debug})


CODE_TAG = "без нейромережі"
WHY = {"shared_out": "Безкоштовні запити до нейромережі на сьогодні використано, завтра будуть нові. Відповідаю з бази рецептів.",
       "shared_total_out": "Нейромережа сьогодні вже допомогла дуже багатьом і відновиться завтра. Відповідаю з бази рецептів."}


def code_reply(user: User, text: str, why: str = "") -> cb_agent.Reply:
    """Відповідь самим кодом. Перевірка безпеки (гостра алергія, мед немовлятам…) діє й тут."""
    ops.stat("chat_code")
    flag = cb_agent.safety_precheck(text)
    if flag:
        return cb_agent.Reply(cb_agent.FIXED_REPLIES[flag], ["pre-check: " + flag], fixed=True)
    pool, family, _, profile = user_pool(user.id)
    return cb_agent.Reply(assist.answer(text, pool, family, profile, WHY.get(why)), [CODE_TAG], fixed=True)


def answer_somehow(user: User, text: str, lang: str) -> tuple[cb_agent.Reply, bool]:
    """Власний ключ → спільний ключ → код. Людина завжди отримує відповідь, навіть коли нейромережа недоступна."""
    own = decrypt_key(user.api_key_enc)
    failed = None
    for key, shared in ((own, False), (SHARED_KEY, True)):
        if not key:
            continue
        if shared and (why := take_shared(user.id)):
            ops.stat(why)
            break
        reply = cb_agent.answer(user.id, key, user.model_id, text, lang=lang)
        if "помилка API" not in reply.tools:
            if shared and reply.fixed:               # спрацював pre-check, модель не викликалась — запит не рахуємо
                give_back_shared(user.id)
            ops.stat("chat_ai" if not reply.fixed else "chat_code")
            return reply, shared
        if shared:
            give_back_shared(user.id)
        codes = sorted(set(re.findall(r"\b[45]\d\d\b", " ".join(str(a.get("error") or "") for a in reply.debug.get("attempts") or []))))
        ops.stat("ai_fail")
        ops.record_error(None, f"чат · {'спільний' if shared else 'власний'} ключ · {', '.join(codes) or 'без коду'}", BUILD, kind="AIUnavailable")
        if reply.debug.get("done"):                  # дію вже записано: інший ключ чи повтор зробили б її вдруге
            return reply, shared
        failed, why = failed or (reply, shared), ""
    else:
        why = ""
    plain = code_reply(user, text, why)
    if not failed:
        return plain, bool(SHARED_KEY) and not own
    first, was_shared = failed
    if CODE_TAG in plain.tools and first.retryable:
        # збій тимчасовий: даємо корисну відповідь одразу й лишаємо кнопку «Спитати ще раз»
        first.text = plain.text if was_shared else first.text + "\n\n" + plain.text
    elif was_shared:                                  # спільний ключ зламано — людина тут ні до чого
        first.text = plain.text
    return first, was_shared


@app.post("/chat/clear")
def chat_clear(request: Request, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        s.execute(delete(ChatMessage).where(ChatMessage.user_id == user.id))
    return redirect("/chat")


# ── Рецептурник ──────────────────────────────────────────────────────────────
@app.get("/recipes", response_class=HTMLResponse)
def recipes_page(request: Request, user: User = Depends(require_user), q: str = "", cat: str = "", col: str = "",
                 safe: int = 0, fav: int = 0, diet: str = ""):
    pool, family, favs, profile = user_pool(user.id)
    items = pool
    if q.strip():
        keys = {x["key"] for x in kitchen.search(q, None, pool, [], limit=60)["recipes"]}
        items = [r for r in items if r["key"] in keys]
    if cat:
        items = [r for r in items if r.get("category") == cat]
    if col in kitchen.COLLECTIONS:
        items = [r for r in items if kitchen.COLLECTIONS[col](r)]
    if fav:
        items = [r for r in items if r["key"] in favs]
    if diet in kitchen.DIETS:
        items = [r for r in items if not kitchen.diet_violations(r, [diet])]
    with SessionLocal() as s_:
        notes = notes_of(s_, user.id)
    cards = [card(r, family, favs, profile, notes) for r in items]
    if safe:
        cards = [c for c in cards if not c["conflicts"]]
    return render(request, "recipes.html", cards=cards, q=q, cat=cat, col=col, safe=safe, fav=fav, diet=diet,
                  diets=kitchen.DIETS, back=str(request.url.path) + ("?" + request.url.query if request.url.query else ""),
                  categories=kitchen.CATEGORIES + (["Мої рецепти"] if any(r.get("own") for r in pool) else []),
                  collections=list(kitchen.COLLECTIONS), family=family, total=len(pool))


@app.get("/recipes/{key}", response_class=HTMLResponse)
def recipe_page(request: Request, key: str, user: User = Depends(require_user), servings: int = 0, added: int = 0):
    pool, family, favs, profile = user_pool(user.id)
    r = next((x for x in pool if x["key"] == key), None)
    if not r:
        raise HTTPException(status_code=404, detail="Рецепт не знайдено")
    n = max(1, min(servings or kitchen.base_servings(r), 40))
    data = kitchen.scaled(r, n)
    subs = {a[0]: kitchen.ingredient_subs(a[0]) for a in (data.get("amounts") or [])}
    with SessionLocal() as s:
        n = note_of(s, user.id, r["key"])
    return render(request, "recipe.html", r=card(r, family, favs, profile), data=data, nut=kitchen.nutrition(r), subs=subs, table=kitchen.table_style(r),
                  drinks=kitchen.drinks_for(r), added=added, family=family, note=n.as_dict() if n else None,
                  video=kitchen.video_of(r["key"]), process=kitchen.process_video(r["key"]),
                  step_vids=kitchen.step_videos(r["key"], len(data.get("steps") or [])),
                  shareable=not r.get("own"))


@app.post("/recipes/{key}/favorite")
def recipe_fav(request: Request, key: str, csrf: str = Form(None), back: str = Form("/recipes"),
               user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        ex = s.scalar(select(Favorite).where(Favorite.user_id == user.id, Favorite.recipe_key == key))
        if ex:
            s.delete(ex)
        elif any(r["key"] == key for r in kitchen.all_recipes(own_recipes_of(s, user.id))):
            s.add(Favorite(user_id=user.id, recipe_key=key[:16]))
            s.flush()
        fav = ex is None and s.scalar(select(Favorite.id).where(Favorite.user_id == user.id,
                                                                 Favorite.recipe_key == key)) is not None
        total = len(favorites_of(s, user.id))
    if wants_json(request):  # кнопка на сторінці міняється без перезавантаження
        return jresp(request, {"ok": True, "fav": fav, "total": total})
    return redirect(safe_back(back, "/recipes"))


@app.post("/recipes/{key}/shop")
def recipe_shop(request: Request, key: str, servings: int = Form(0), csrf: str = Form(None), back: str = Form(""),
                user: User = Depends(require_user)):
    check_csrf(request, csrf)
    pool = user_pool(user.id)[0]
    r = next((x for x in pool if x["key"] == key), None)
    if not r:
        raise HTTPException(status_code=404)
    res = cb_agent.add_recipe_to_shopping(user.id, r, servings or None)
    if wants_json(request):
        return jresp(request, {"ok": True, "name": r["name"], "items": res.get("items_added"), "total": res.get("items_in_list")})
    if back.startswith("/") and not back.startswith("//"):
        return redirect(back)
    return redirect(f"/recipes/{key}?servings={servings or ''}&added=1")


@app.get("/my-recipes/new", response_class=HTMLResponse)
def own_new_page(request: Request, user: User = Depends(require_user), error: str = ""):
    return render(request, "own_recipe.html", categories=kitchen.CATEGORIES, error=error, d=None, url="")


@app.post("/my-recipes/import", response_class=HTMLResponse)
def own_import(request: Request, url: str = Form(""), csrf: str = Form(None), user: User = Depends(require_user)):
    """Імпорт за посиланням: чернетка заповнює форму, людина перевіряє й зберігає сама."""
    check_csrf(request, csrf)
    try:
        d = importer.import_from_url(url)
    except importer.ImportError_ as e:
        return render(request, "own_recipe.html", categories=kitchen.CATEGORIES, error=str(e), d=None, url=url)
    _, family, _, profile = user_pool(user.id)
    draft = {**d, "ingredients": [a[0].lower() for a in d["amounts"]]}
    flags = kitchen.guess_flags(draft)
    draft.update(flags)
    return render(request, "own_recipe.html", categories=kitchen.CATEGORIES, error="", url=url,
                  d={**d, **flags, "allergens": kitchen.recipe_allergens(draft),
                     "conflicts": kitchen.conflicts(draft, family, profile),
                     "amounts_text": "\n".join(f"{a} — {q}" if q else a for a, q in d["amounts"]),
                     "steps_text": "\n".join(d["steps"])})


def _lines(text: str) -> list[str]:
    return [x.strip(" -•\t") for x in (text or "").splitlines() if x.strip(" -•\t")]


@app.post("/my-recipes/new")
async def own_new(request: Request, user: User = Depends(require_user)):
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    name = (form.get("name") or "").strip()[:120]
    amounts = []
    for line in _lines(form.get("amounts")):
        m = re.match(r"(.+?)\s*[—–:-]\s*(.+)$", line)
        amounts.append([m.group(1).strip(), m.group(2).strip()] if m else [line, ""])
    steps = _lines(form.get("steps"))
    if not name or not amounts or not steps:
        return redirect("/my-recipes/new?error=Потрібні назва, інгредієнти й кроки")
    try:
        servings = max(1, min(int(form.get("servings") or 4), 40))
    except ValueError:
        servings = 4
    data = {"name": name, "category": "Мої рецепти", "time": (form.get("time") or "").strip()[:30] or "—",
            "servings": servings, "description": (form.get("description") or "").strip()[:300],
            "ingredients": [a[0].lower() for a in amounts], "amounts": amounts, "steps": steps,
            "vegetarian": form.get("vegetarian") == "on", "gluten_free": form.get("gluten_free") == "on",
            "nuts": form.get("nuts") == "on"}
    with SessionLocal.begin() as s:
        rec = OwnRecipe(user_id=user.id, data=data)
        s.add(rec)
        s.flush()
        key = f"u{rec.id}"
    return redirect(f"/recipes/{key}")


@app.post("/my-recipes/{rid}/delete")
def own_delete(request: Request, rid: int, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        s.execute(delete(OwnRecipe).where(OwnRecipe.id == rid, OwnRecipe.user_id == user.id))
        s.execute(delete(Favorite).where(Favorite.user_id == user.id, Favorite.recipe_key == f"u{rid}"))
    return redirect("/recipes?cat=Мої рецепти")


# ── Особистий кабінет ────────────────────────────────────────────────────────
SKILLS = ["початківець", "впевнено", "професійно"]
TIMES = ["20", "40", "60", ""]


@app.get("/cabinet", response_class=HTMLResponse)
def cabinet_page(request: Request, user: User = Depends(require_user), saved: int = 0):
    pool, family, favs, profile = user_pool(user.id)
    with SessionLocal() as s:
        shop = [i for i in shopping_of(s, user.id) if not i.done]
    fav_cards = [card(r, family, favs, profile) for r in pool if r["key"] in favs]
    own = [r for r in pool if r.get("own")]
    suitable = sum(1 for r in pool if not kitchen.conflicts(r, family, profile))
    return render(request, "cabinet.html", is_admin=care.is_admin(user), has_code=care.has_code(user.id), p=profile, family=family, diets=kitchen.DIETS, skills=SKILLS, times=TIMES,
                  favs=fav_cards[:4], fav_total=len(fav_cards), own_total=len(own), shop_total=len(shop),
                  suitable=suitable, total=len(pool), saved=saved, servings=user.default_servings,
                  since=user.created_at)


@app.post("/cabinet/profile")
async def cabinet_save(request: Request, user: User = Depends(require_user)):
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    dislikes = sorted({x.strip().lower()[:30] for x in (form.get("dislikes") or "").split(",") if x.strip()})[:30]
    with SessionLocal.begin() as s:
        p = get_or_create_profile(s, user.id)
        p.display_name = (form.get("display_name") or "").strip()[:40] or None
        p.diets = [d for d in form.getlist("diets") if d in kitchen.DIETS]
        p.dislikes = dislikes
        p.skill = form.get("skill") if form.get("skill") in SKILLS else None
        p.max_minutes = form.get("max_minutes") if form.get("max_minutes") in TIMES and form.get("max_minutes") else None
        p.about = (form.get("about") or "").strip()[:300] or None
        try:
            s.get(User, user.id).default_servings = max(1, min(int(form.get("servings") or 4), 20))
        except ValueError:
            pass
    return redirect("/cabinet?saved=1")


@app.get("/favorites", response_class=HTMLResponse)
def favorites_page(request: Request, user: User = Depends(require_user)):
    pool, family, favs, profile = user_pool(user.id)
    with SessionLocal() as s_:
        notes = notes_of(s_, user.id)
    cards = [card(r, family, favs, profile, notes) for r in pool if r["key"] in favs]
    return render(request, "favorites.html", cards=cards, back="/favorites")


# ── Кабінет: родина ──────────────────────────────────────────────────────────
@app.get("/family", response_class=HTMLResponse)
def family_page(request: Request, user: User = Depends(require_user), saved: int = 0):
    pool, family, _, _ = user_pool(user.id)
    safe = sum(1 for r in pool if not kitchen.conflicts(r, family))
    return render(request, "family.html", family=family, allergens=kitchen.ALLERGEN_NAMES, saved=saved,
                  safe=safe, total=len(pool), servings=user.default_servings)


@app.post("/family/add")
async def family_add(request: Request, user: User = Depends(require_user)):
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    name = (form.get("name") or "").strip()[:40]
    if name:
        with SessionLocal.begin() as s:
            s.add(FamilyMember(user_id=user.id, name=name,
                               allergies=[a for a in form.getlist("allergies") if a in kitchen.ALLERGENS],
                               vegetarian=form.get("vegetarian") == "on"))
    return redirect("/family?saved=1")


@app.post("/family/{mid}/update")
async def family_update(request: Request, mid: int, user: User = Depends(require_user)):
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    with SessionLocal.begin() as s:
        m = s.scalar(select(FamilyMember).where(FamilyMember.id == mid, FamilyMember.user_id == user.id))
        if m:
            m.allergies = [a for a in form.getlist("allergies") if a in kitchen.ALLERGENS]
            m.vegetarian = form.get("vegetarian") == "on"
    return redirect("/family?saved=1")


@app.post("/family/{mid}/delete")
def family_delete(request: Request, mid: int, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        s.execute(delete(FamilyMember).where(FamilyMember.id == mid, FamilyMember.user_id == user.id))
    return redirect("/family")


@app.post("/family/servings")
def family_servings(request: Request, servings: int = Form(4), csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        s.get(User, user.id).default_servings = max(1, min(servings, 20))
    return redirect("/family?saved=1")


# ── Тижневе меню ─────────────────────────────────────────────────────────────
def menu_view(user: User) -> dict:
    pool, family, favs, profile = user_pool(user.id)
    with SessionLocal() as s:
        plan = menu_of(s, user.id)
    by_key = {r["key"]: r for r in pool}
    days = []
    for i, row in enumerate((plan or {}).get("days") or []):
        meals = []
        for meal, label in kitchen.MEALS.items():
            r = by_key.get(row.get(meal) or "")
            meals.append({"meal": meal, "label": label, "r": card(r, family, favs, profile) if r else None})
        days.append({"i": i, "day": row.get("day", ""), "meals": meals})
    return {"plan": plan, "days": days, "family": family, "profile": profile,
            "servings": (plan or {}).get("servings") or user.default_servings}


@app.get("/menu", response_class=HTMLResponse)
def menu_page(request: Request, user: User = Depends(require_user), added: int = 0):
    return render(request, "menu.html", added=added, **menu_view(user))


@app.post("/menu/new")
def menu_new(request: Request, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    pool, family, _, profile = user_pool(user.id)
    days = kitchen.week_menu(pool, family, profile, seed=secrets.randbits(32))
    with SessionLocal.begin() as s:
        save_menu(s, user.id, {"days": days, "servings": user.default_servings})
    return redirect("/menu")


@app.post("/menu/swap")
def menu_swap(request: Request, day: int = Form(...), meal: str = Form(...), csrf: str = Form(None),
              user: User = Depends(require_user)):
    check_csrf(request, csrf)
    if meal not in kitchen.MEALS:
        raise HTTPException(status_code=400)
    pool, family, _, profile = user_pool(user.id)
    with SessionLocal.begin() as s:
        plan = menu_of(s, user.id)
        if plan and 0 <= day < len(plan.get("days") or []):
            days = [dict(x) for x in plan["days"]]
            days[day][meal] = kitchen.swap_dish(pool, family, profile, days, day, meal, seed=secrets.randbits(32))
            save_menu(s, user.id, {**plan, "days": days})
    return redirect(f"/menu#d{day}")


@app.post("/menu/shop")
def menu_shop(request: Request, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    view = menu_view(user)
    for d in view["days"]:
        for m in d["meals"]:
            if m["r"]:
                cb_agent.add_recipe_to_shopping(user.id, m["r"], view["servings"])
    return redirect("/menu?added=1")


@app.post("/menu/clear")
def menu_clear(request: Request, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        from .db import MenuPlan
        s.execute(delete(MenuPlan).where(MenuPlan.user_id == user.id))
    return redirect("/menu")


# ── Покупки ──────────────────────────────────────────────────────────────────
def _price_location(request_lat, request_lng, city, saved: dict, place_lat="", place_lng="", place_label="") -> dict | None:
    """Звідки рахувати відстань: свіжі координати з браузера → населений пункт з пошуку → велике місто → збережене."""
    try:
        lat, lng = float(request_lat), float(request_lng)
        if -90 <= lat <= 90 and -180 <= lng <= 180:
            return {"lat": round(lat, 2), "lng": round(lng, 2), "label": "поруч зі мною"}
    except (TypeError, ValueError):
        pass
    try:   # будь-яке місто чи село (Україна або інша країна), обране в пошуку
        lat, lng = float(place_lat), float(place_lng)
        label = " ".join((place_label or "").split())[:120]
        if label and -90 <= lat <= 90 and -180 <= lng <= 180:
            return {"lat": round(lat, 3), "lng": round(lng, 3), "label": label, "place": True}
    except (TypeError, ValueError):
        pass
    if city in prices.CITIES:
        name, lat, lng = prices.CITIES[city]
        return {"lat": lat, "lng": lng, "label": name, "city": city}
    return saved.get("loc")


_place_hits: dict[int, list[float]] = {}


@app.get("/api/places")
def api_places(request: Request, q: str = "", user: User = Depends(require_user)):
    """Підказки населених пунктів для поля «Місто чи село»: будь-яка країна, від мегаполіса до хутора."""
    now = time.time()
    hits = [t for t in _place_hits.get(user.id, []) if now - t < 60]
    if len(hits) >= 60:                       # не більше 60 запитів на хвилину від однієї людини
        return jresp(request, {"places": [], "error": "Забагато запитів — зачекайте хвилину."}, status_code=429)
    _place_hits[user.id] = hits + [now]
    q = geo.clean(q)
    with SessionLocal() as s:
        saved = (prefs_of(s, user.id).get("loc") or {})
    near = (saved["lat"], saved["lng"]) if saved.get("lat") is not None else None
    lang = get_lang(request)
    # 1) власний довідник: усі міста, смт, селища й села України — миттєво й без зовнішніх сервісів,
    #    плюс пункти будь-якої країни, які сайт уже додав у базу (мовою людини, якщо є переклад)
    found = ua_places.search(q, near)
    for p in ua_places.search_learned(q, user.id, near, lang):
        if not any(m["name"].lower() == p["name"].lower() and abs(m["lat"] - p["lat"]) < 0.02 for m in found):
            found.append(p)
    directory = [dict(p, kind=i18n.tr(p["kind"], lang)) for p in found[:10]]
    local = directory or [
        {"name": c[0], "label": f"{c[0]}, Україна", "country": "Україна", "cc": "UA", "kind": i18n.tr("місто", lang),
         "lat": c[1], "lng": c[2]} for c in prices.CITIES.values() if q and c[0].lower().startswith(q.lower())]
    # 2) відкрита карта (Photon / Nominatim) — те, чого ще немає в базі; знайдене одразу додаємо в базу
    try:
        raw = geo.search(q, lang, near)
    except Exception as e:
        print(f"[ChefBot] places: {type(e).__name__}: {e}")
        return {"places": local, "offline": not directory}   # offline — браузер спробує карту напряму
    online = [dict(p, kind=i18n.tr(p["kind"], lang)) for p in raw]
    _learn_from_map(q, lang, near, raw)
    merged = list(local)
    for p in online:      # той самий пункт — пропускаємо (≈ до 2 км і та сама назва)
        if not any(m["name"].lower() == p["name"].lower() and abs(m["lat"] - p["lat"]) < 0.02
                   and abs(m["lng"] - p["lng"]) < 0.03 for m in merged):
            merged.append(p)
    return {"places": merged[:10]}


def _learn_from_map(q: str, lang: str, near, raw: list[dict]) -> None:
    """Нові пункти з карти — у базу сайту для будь-якої країни. Зберігаємо МІСЦЕВУ назву (як її пишуть там:
    «München, Bayern, Deutschland», «Вапнярка, Вінницька область, Україна»), а назву мовою людини — як переклад.
    Тож бази не змішуються мовами, а пункт знаходиться і за місцевою назвою, і за перекладом."""
    try:
        if lang == "uk":
            native = raw          # без параметра мови карта віддає місцеві назви
        else:
            try:
                native = geo.search(q, "uk", near)
            except Exception:
                return            # місцевої назви не дізналися — краще не додавати, ніж записати переклад як оригінал
            for p in native:      # переклад до місцевої назви підбираємо за координатами (той самий пункт)
                tr = next((t for t in raw if abs(t["lat"] - p["lat"]) < 0.02 and abs(t["lng"] - p["lng"]) < 0.03), None)
                if tr and (tr["name"] != p["name"] or tr["label"] != p["label"]):
                    p["i18n"] = {lang: {"name": tr["name"], "label": tr["label"]}}
        # «Мюнхен» → «München»: те, як людина назвала пункт, зберігаємо як ще один варіант назви (лише для першого)
        if native and not ua_places.norm(native[0]["name"]).startswith(ua_places.norm(q)[:4]) and len(q) >= 3:
            native[0].setdefault("i18n", {})["q:" + ua_places.norm(q)[:40]] = {"name": q[:80], "label": native[0]["label"]}
        fresh = [p for p in native if not ua_places.known(p["name"], p["lat"], p["lng"]) or p.get("i18n")]
        ua_places.learn(fresh, "map", query=q)
    except Exception as e:
        print(f"[ChefBot] learn places: {type(e).__name__}: {e}")


def _learn_chosen_place(label: str, lat: float, lng: float, user_id: int) -> None:
    """Людина обрала пункт, якого немає в базі (наприклад, браузер знайшов його напряму на карті).
    Сервер перевіряє його на карті сам: підтвердився — додаємо для всіх; карта недоступна — зберігаємо
    як «очікує перевірки», видимий лише цій людині; карта відповіла, але такого пункту немає — не додаємо."""
    name = label.split(",")[0].strip()
    try:
        if not name or ua_places.known(name, lat, lng, user_id):
            return
        try:
            hits = geo.search(name, "uk", None)
        except Exception:
            hits = None
        if hits is None:
            ua_places.learn([{"name": name, "label": label, "lat": lat, "lng": lng,
                              "cc": "UA" if "Україна" in label else ""}], "browser", verified=False, user_id=user_id)
            return
        same = [h for h in hits if h["name"].lower() == name.lower() and abs(h["lat"] - lat) < 0.03 and abs(h["lng"] - lng) < 0.045]
        if same:
            ua_places.learn(same[:1], "map")
    except Exception as e:
        print(f"[ChefBot] learn chosen place: {type(e).__name__}: {e}")


@app.get("/prices", response_class=HTMLResponse)
def prices_page(request: Request, user: User = Depends(require_user)):
    with SessionLocal() as s:
        pr = prefs_of(s, user.id)
        n = len([i for i in shopping_of(s, user.id) if not i.done])
    return render(request, "prices.html", loc=pr.get("loc"), result=None, error=None, shops_list=None, price_note=None,
                  checked=pr.get("price_at"), items_count=n, radius=shops.radius_of(pr.get("radius")), radii=shops.RADII)


@app.post("/prices", response_class=HTMLResponse)
def prices_check(request: Request, lat: str = Form(""), lng: str = Form(""), city: str = Form(""),
                 place_lat: str = Form(""), place_lng: str = Form(""), place_label: str = Form(""), radius: str = Form(""),
                 remember: str = Form(None), csrf: str = Form(None), user: User = Depends(require_user)):
    """Магазини в радіусі (за замовчуванням 3 км) від людини чи обраного місця + ціни й наявність продуктів
    зі списку покупок там, де магазин публікує їх онлайн, і що змінилося з минулої перевірки."""
    check_csrf(request, csrf)
    with SessionLocal() as s:
        pr = prefs_of(s, user.id)
        items = [{"name": i.name, "qty": i.qty} for i in shopping_of(s, user.id) if not i.done]
    loc = _price_location(lat, lng, city, pr, place_lat, place_lng, place_label)
    if loc and loc.get("place") and place_label:
        _learn_chosen_place(place_label, loc["lat"], loc["lng"], user.id)
    rad = shops.radius_of(radius or pr.get("radius"))
    ctx = dict(loc=loc, items_count=len(items), checked=pr.get("price_at"), radius=rad, radii=shops.RADII,
               shops_list=None, price_note=None)
    if not loc:
        return render(request, "prices.html", result=None, error="Дозвольте визначити місце або знайдіть своє місто чи село.", **ctx)
    # 1) усі продуктові магазини в радіусі — з відкритої карти (OpenStreetMap)
    shops_error = None
    try:
        ctx["shops_list"] = shops.nearby(loc["lat"], loc["lng"], rad)
    except Exception as e:
        print(f"[ChefBot] shops: {type(e).__name__}: {e}")
        shops_error = "Карта магазинів зараз не відповідає — показуємо лише магазини з онлайн-цінами."
    # 2) ціни там, де магазин їх публікує (zakaz.ua)
    result = None
    if not items:
        ctx["price_note"] = "Список покупок порожній — додайте продукти, щоб порівняти ціни в цих магазинах."
    else:
        try:
            result = prices.compare(items, loc["lat"], loc["lng"], radius_km=rad)
        except Exception as e:  # каталог недоступний — кажемо чесно, нічого не вигадуємо
            print(f"[ChefBot] prices: {type(e).__name__}: {e}")
            ctx["price_note"] = "Каталоги магазинів зараз не відповідають. Спробуйте за кілька хвилин."
        if result is not None and not result["stores"]:
            result = None
            ctx["price_note"] = (f"Поруч (до {prices.FAR_KM} км) немає магазинів, що публікують ціни онлайн. Поки що такі "
                                 "ціни є лише в українських супермаркетах на платформі zakaz.ua — для інших країн додамо, "
                                 "щойно знайдемо відкриті каталоги.")
    if result and ctx["shops_list"]:
        shops.mark_priced(ctx["shops_list"], result["stores"])
    stamp = None
    if result:
        prices.with_changes(result, pr.get("price_snap"))
        stamp = datetime.now(timezone.utc).isoformat(timespec="minutes")
    keep = bool(remember or pr.get("loc"))
    with SessionLocal.begin() as s:
        upd = {"radius": rad}
        if keep:
            upd["loc"] = loc
        if stamp:
            upd.update(price_snap=prices.snapshot(result), price_at=stamp)
        update_prefs(s, user.id, **upd)
    if stamp:
        ctx["checked"] = stamp
    error = shops_error if shops_error and not result else None
    if shops_error and result:
        ctx["price_note"] = shops_error
    return render(request, "prices.html", result=result, error=error, **ctx)


@app.get("/shopping", response_class=HTMLResponse)
def shopping_page(request: Request, user: User = Depends(require_user)):
    with SessionLocal() as s:
        items = shopping_of(s, user.id)
    return render(request, "shopping.html", items=items, shared=household_view(user.id))


@app.post("/shopping/add")
def shopping_add(request: Request, name: str = Form(...), qty: str = Form(""), csrf: str = Form(None),
                 user: User = Depends(require_user)):
    check_csrf(request, csrf)
    if name.strip():
        with SessionLocal.begin() as s:
            s.add(ShoppingItem(user_id=user.id, name=name.strip()[:80], qty=qty.strip()[:40], source="вручну"))
    return redirect("/shopping")


@app.post("/shopping/{iid}/toggle")
def shopping_toggle(request: Request, iid: int, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        it = s.scalar(select(ShoppingItem).where(ShoppingItem.id == iid, ShoppingItem.user_id.in_(shop_users(s, user.id))))
        if it:
            it.done = not it.done
    return redirect("/shopping")


@app.post("/shopping/clear")
def shopping_clear(request: Request, what: str = Form("done"), csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        q = delete(ShoppingItem).where(ShoppingItem.user_id.in_(shop_users(s, user.id)))
        if what == "done":
            q = q.where(ShoppingItem.done.is_(True))
        s.execute(q)
    return redirect("/shopping")


def recipe_view(r: dict, family: list[dict] | None = None, profile: dict | None = None, favs: set | None = None) -> dict:
    """Повні дані страви для інтерактивних сторінок (вітрина, головна): усе пораховано кодом."""
    n = kitchen.nutrition(r)
    am = r.get("amounts") or [[i, ""] for i in r.get("ingredients", [])]
    v = {
        "key": r["key"], "name": r["name"], "img": r.get("img"), "video": kitchen.video_of(r["key"]), "cat": r.get("category", ""),
        "time": r.get("time", ""), "mins": kitchen.minutes(r.get("time")) or 999,
        "servings": r.get("servings") or 4, "desc": r.get("description", ""), "amounts": am,
        "subs": {j: sb for j, a in enumerate(am) if (sb := kitchen.ingredient_subs(a[0]))},
        "allergens": kitchen.recipe_allergens(r), "diets": kitchen.fits_diets(r),
        "kcal": n and {"kcal": n["kcal"], "p": n["protein_g"], "f": n["fat_g"], "c": n["carbs_g"]},
        "steps": r.get("steps", []), "table": kitchen.table_style(r),
        "drinks": [d.get("name") for d in (kitchen.drinks_for(r) or [])[:3] if isinstance(d, dict)],
        "cols": [c for c, f in kitchen.COLLECTIONS.items() if f(r)],
    }
    if family is not None:
        v["conflicts"] = [f"{c['хто']} — {', '.join(c['що'])}" for c in kitchen.conflicts(r, family, profile)]
        v["fav"] = r["key"] in (favs or set())
        v["own"] = r["key"] not in kitchen.RECIPE_KEYS
    return v


# ── Нотатки й оцінка до страви ───────────────────────────────────────────────
@app.post("/recipes/{key}/note")
async def recipe_note(request: Request, key: str, user: User = Depends(require_user)):
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    if not any(r["key"] == key for r in user_pool(user.id)[0]):
        raise HTTPException(status_code=404)
    with SessionLocal.begin() as s:
        n = note_of(s, user.id, key)
        if n is None:
            n = RecipeNote(user_id=user.id, recipe_key=key[:16], cooked=0)
            s.add(n)
        if form.get("action") == "cooked":
            n.cooked = (n.cooked or 0) + 1
        else:
            try:
                rating = int(form.get("rating") or 0)
            except ValueError:
                rating = 0
            n.rating = rating if 1 <= rating <= 5 else None
            n.note = (form.get("note") or "").strip()[:1000] or None
        if not n.rating and not n.note and not n.cooked:
            s.delete(n)
            data = None
        else:
            s.flush()
            data = n.as_dict()
    if wants_json(request):
        return jresp(request, {"ok": True, "note": data})
    return redirect(f"/recipes/{key}#notes")


# ── «Що є в холодильнику»: продукти кнопками → страви, де бракує найменше ────
FRIDGE = {
    "Овочі й зелень": ["картопля", "цибуля", "морква", "часник", "помідори", "огірок", "капуста", "буряк", "кабачок",
                       "баклажан", "перець солодкий", "броколі", "цвітна капуста", "гарбуз", "шпинат", "гриби", "кріп",
                       "петрушка", "зелена цибуля", "авокадо", "селера", "щавель"],
    "М'ясо й риба": ["курка", "куряче філе", "яловичина", "свинина", "фарш", "баранина", "індичка", "куряча печінка",
                     "лосось", "форель", "тріска", "тунець", "скумбрія", "креветки", "ковбаса", "сосиски", "сало"],
    "Молочне й яйця": ["яйця", "молоко", "вершки", "сметана", "кефір", "йогурт", "вершкове масло", "сир",
                       "кисломолочний сир", "твердий сир", "моцарела", "фета", "пармезан"],
    "Крупи, борошно, бобові": ["рис", "гречка", "макарони", "борошно", "вівсяні пластівці", "булгур", "пшоно",
                               "манна крупа", "квасоля", "нут", "сочевиця", "горох", "хліб", "листкове тісто", "локшина"],
    "Фрукти й ягоди": ["яблука", "банан", "лимон", "апельсин", "груша", "вишня", "полуниця", "манго", "гранат",
                       "родзинки", "чорнослив"],
    "Інше": ["мед", "горіхи", "волоські горіхи", "шоколад", "какао", "томатна паста", "соєвий соус", "гірчиця",
             "майонез", "оливки", "зелений горошок", "кукурудза", "дріжджі"],
}
STAPLES = ["сіль", "перець", "олія", "оливкова олія", "вода", "цукор", "сода", "розпушувач", "ваніль", "кориця",
           "паприка", "крохмаль", "лавровий лист", "спеції", "зелень", "приправ"]


STAPLE_SET = {kitchen._nz(x) for x in STAPLES}


def _has(have: list[str], ingredient: str) -> bool:
    ing = kitchen._nz(ingredient)
    return any(kitchen.stem(kitchen._norm(h)) in ing for h in have)


def fridge_match(have: list[str], pool: list[dict], family: list[dict], profile: dict, staples: bool, max_missing: int):
    rows = []
    for r in pool:
        ings = [i for i in (r.get("ingredients") or []) if not (staples and kitchen._nz(i) in STAPLE_SET)]
        if not ings:
            continue
        got = [i for i in ings if _has(have, i)]
        if not got:
            continue
        missing = [i for i in ings if i not in got]
        if len(missing) > max_missing:
            continue
        rows.append((len(missing), -len(got), r, got, missing))
    rows.sort(key=lambda x: (x[0], x[1], x[2]["name"]))
    return rows


@app.get("/fridge", response_class=HTMLResponse)
def fridge_page(request: Request, user: User = Depends(require_user)):
    q = request.query_params
    with SessionLocal() as s:
        pr = prefs_of(s, user.id)
        in_list = {kitchen._nz(i.name) for i in shopping_of(s, user.id) if not i.done}
    inv = pr.get("fridge_inv") or []
    basics = pr.get("fridge_basics") or fridge_scan.DEFAULT_BASICS
    flash = pr.get("fridge_flash")
    if flash:
        with SessionLocal.begin() as s:
            update_prefs(s, user.id, fridge_flash=None)
    have = [h for h in q.getlist("have") if h][:60] + [x.strip() for x in (q.get("extra") or "").split(",") if x.strip()][:10]
    from_inv = False
    if not have and not q.get("manual") and inv:          # є вміст холодильника — одразу страви з нього
        have, from_inv = [i["name"] for i in inv][:60], True
    staples = q.get("staples", "1" if not q or from_inv else "") == "1"
    try:
        max_missing = max(0, min(int(q.get("miss") or 2), 5))
    except ValueError:
        max_missing = 2
    pool, family, favs, profile = user_pool(user.id)
    results = []
    if have:
        for nmiss, _, r, got, missing in fridge_match(have, pool, family, profile, staples, max_missing)[:36]:
            results.append({"r": card(r, family, favs, profile), "got": got, "missing": missing})
    lacking = [{"name": n, "listed": kitchen._nz(n) in in_list} for n in fridge_scan.missing(basics, inv)]
    api_key, shared = chat_key(user)
    vocab = set(fridge_scan.vocabulary())
    return render(request, "fridge.html", groups=FRIDGE, have=have, staples=staples, miss=max_missing,
                  results=results, extra=q.get("extra") or "", inv=inv, inv_at=pr.get("fridge_at"), basics=basics,
                  lacking=lacking, flash=flash, from_inv=from_inv, can_scan=bool(api_key), extra_basics=[b for b in basics if b not in vocab],
                  back=str(request.url.path) + ("?" + request.url.query if request.url.query else ""))


def _fridge_flash(user_id: int, kind: str, text: str, **extra) -> None:
    with SessionLocal.begin() as s:
        update_prefs(s, user_id, fridge_flash={"kind": kind, "text": text, **extra})


FRAMES_OUT = "Сканування на сьогодні вичерпано, завтра буде знову. Продукти можна вибрати кнопками нижче."


def take_frame() -> bool:
    """Кадри холодильника мають окрему спільну стелю, щоб камера не з'їла запити чату."""
    return not ops.SHARED_FRAMES_TOTAL or ops.take(f"frames:{ops.today()}", ops.SHARED_FRAMES_TOTAL)


def see_products(user: User, ready: list[bytes], api_key: str, shared: bool, live: bool = False) -> list[dict]:
    """Власний ключ людини, а якщо він не спрацював — спільний. Кожен збій потрапляє в журнал: лише код причини."""
    models = [user.model_id] + [m for m in cb_agent.MODEL_CHAIN if m != user.model_id]
    keys = [(api_key, shared)] + ([(SHARED_KEY, True)] if SHARED_KEY and not shared else [])
    for n, (key, is_shared) in enumerate(keys):
        try:
            if is_shared and not take_frame():
                raise fridge_scan.ScanError(FRAMES_OUT, "стеля")
            found = fridge_scan.recognize(ready, key, models, True) if live else fridge_scan.recognize(ready, key, models)
            ops.stat("scan_ok")
            return found
        except fridge_scan.ScanError as e:
            scan_failed(e, live)
            if n == len(keys) - 1:
                raise
    return []


def scan_failed(e: fridge_scan.ScanError, live: bool) -> None:
    ops.stat("scan_fail")
    ops.record_error(None, f"холодильник · {'жива камера' if live else 'фото'} · {e.code}", BUILD, kind="ScanError")


@app.post("/fridge/scan")
async def fridge_scan_photos(request: Request, photos: list[UploadFile] = File(default=[]), replace: str = Form(None),
                             csrf: str = Form(None), user: User = Depends(require_user)):
    """Фото холодильника → модель називає продукти → система зводить до словника, зберігає, рахує, чого бракує.
    Фото не зберігаються."""
    check_csrf(request, csrf)
    api_key, shared = chat_key(user)
    if not api_key:
        _fridge_flash(user.id, "err", "Щоб сканувати холодильник, додайте ключ Gemini у Налаштуваннях — це безкоштовно.")
        return redirect("/fridge#smart")
    today = datetime.now(timezone.utc).date().isoformat()
    with SessionLocal() as s:
        pr = prefs_of(s, user.id)
    used = pr.get("scan_n", 0) if pr.get("scan_day") == today else 0
    if shared and used >= fridge_scan.SHARED_DAILY_SCANS:
        ops.stat("scan_limit")
        _fridge_flash(user.id, "err", f"Зі спільним ключем можна сканувати {fridge_scan.SHARED_DAILY_SCANS} разів на день. "
                                      "Додайте власний ключ Gemini у Налаштуваннях — і без обмежень.")
        return redirect("/fridge#smart")
    try:
        ready = []
        for f in [p for p in photos if p and p.filename][:fridge_scan.MAX_PHOTOS]:
            ready.append(fridge_scan.prepare(await f.read(fridge_scan.MAX_BYTES + 1)))
        if not ready:
            raise fridge_scan.ScanError("Додайте хоча б одне фото холодильника.")
    except fridge_scan.ScanError as e:
        scan_failed(e, False)
        _fridge_flash(user.id, "err", str(e))
        return redirect("/fridge#smart")
    try:
        found = await run_in_threadpool(see_products, user, ready, api_key, shared)
    except fridge_scan.ScanError as e:
        _fridge_flash(user.id, "err", str(e))
        return redirect("/fridge#smart")
    now = datetime.now(timezone.utc).isoformat(timespec="minutes")
    inv, added = fridge_scan.merge(pr.get("fridge_inv") or [], found, bool(replace), now)
    with SessionLocal.begin() as s:
        update_prefs(s, user.id, fridge_inv=inv, fridge_at=now, scan_day=today, scan_n=used + 1)
    if not found:
        _fridge_flash(user.id, "err", "На фото не вдалося розпізнати продуктів. Зніміть ближче, при світлі, з відчиненими дверцятами.")
    else:
        _fridge_flash(user.id, "ok", f"Розпізнано продуктів: {len(found)}, нових у списку: {len(added)}.", added=added)
    return redirect("/fridge#smart")


@app.post("/fridge/live")
async def fridge_live_frame(request: Request, user: User = Depends(require_user)):
    """Живе сканування: кадр з камери → продукти з рамками. Кожен розпізнаний продукт одразу фіксується
    у вмісті холодильника, список «чого бракує» рахується заново. Кадр не зберігається."""
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    try:
        body = await request.json()
        raw = base64.b64decode((body.get("image") or "").split(",", 1)[-1], validate=False)
    except Exception:
        return JSONResponse({"error": "Кадр не прочитався."}, status_code=400)
    api_key, shared = chat_key(user)
    if not api_key:
        return JSONResponse({"error": "Щоб сканувати холодильник, додайте ключ Gemini у Налаштуваннях — це безкоштовно."}, status_code=403)
    today = datetime.now(timezone.utc).date().isoformat()
    with SessionLocal() as s:
        pr = prefs_of(s, user.id)
    frames = pr.get("live_n", 0) if pr.get("live_day") == today else 0
    if shared and frames >= fridge_scan.SHARED_DAILY_FRAMES:
        ops.stat("scan_limit")
        return JSONResponse({"error": "Зі спільним ключем ліміт живого сканування на сьогодні вичерпано. "
                                      "Додайте власний ключ Gemini у Налаштуваннях.", "stop": True}, status_code=429)
    try:
        jpg = fridge_scan.prepare(raw, fridge_scan.LIVE_SIDE)
    except fridge_scan.ScanError as e:
        scan_failed(e, True)
        return JSONResponse({"error": i18n.tr(str(e), get_lang(request))}, status_code=400)
    try:
        found = await run_in_threadpool(see_products, user, [jpg], api_key, shared, True)
    except fridge_scan.ScanError as e:
        if e.code == "стеля":
            return JSONResponse({"error": i18n.tr(str(e), get_lang(request)), "stop": True}, status_code=429)
        return JSONResponse({"error": i18n.tr(str(e), get_lang(request))}, status_code=502)
    now = datetime.now(timezone.utc).isoformat(timespec="minutes")
    inv = [] if body.get("replace") else (pr.get("fridge_inv") or [])
    inv, added = fridge_scan.merge(inv, found, False, now)
    for i in inv:
        if i["name"] in added:
            i["src"] = "камера"
    basics = pr.get("fridge_basics") or fridge_scan.DEFAULT_BASICS
    with SessionLocal.begin() as s:
        update_prefs(s, user.id, fridge_inv=inv, fridge_at=now, live_day=today, live_n=frames + 1)
    vocab = fridge_scan.vocabulary()
    lang = get_lang(request)
    items = [{"name": i18n.tr(fridge_scan.canonical(f["name"], vocab), lang), "amount": f.get("amount", ""),
              "box": f.get("box")} for f in found]
    return JSONResponse({"items": items, "added": added, "inv": [i["name"] for i in inv],
                         "lacking": fridge_scan.missing(basics, inv)})


@app.post("/fridge/live/finish")
async def fridge_live_finish(request: Request, user: User = Depends(require_user)):
    """«Готово»: те, чого бракує з базового набору, — одразу в покупки (якщо людина не зняла позначку)."""
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    body = await request.json()
    with SessionLocal() as s:
        pr = prefs_of(s, user.id)
    inv = pr.get("fridge_inv") or []
    n = 0
    if body.get("add_missing"):
        lacking = fridge_scan.missing(pr.get("fridge_basics") or fridge_scan.DEFAULT_BASICS, inv)
        with SessionLocal.begin() as s:
            listed = {kitchen._nz(i.name) for i in shopping_of(s, user.id) if not i.done}
            for nm in lacking:
                if kitchen._nz(nm) not in listed:
                    s.add(ShoppingItem(user_id=user.id, name=nm[:80], qty="", source="холодильник"))
                    n += 1
    more = ""
    if body.get("add_missing"):
        more = f"Додано до покупок: {n}." if n else "Усе, чого бракує, вже в покупках."
    _fridge_flash(user.id, "ok", f"Живе сканування завершено. Продуктів у холодильнику: {len(inv)}.", more=more)
    return JSONResponse({"ok": True, "shopping_added": n})


@app.post("/fridge/inv")
def fridge_inventory(request: Request, action: str = Form(...), name: str = Form(""), csrf: str = Form(None),
                     user: User = Depends(require_user)):
    """Ручне редагування вмісту холодильника: додати, прибрати, очистити."""
    check_csrf(request, csrf)
    with SessionLocal() as s:
        inv = list(prefs_of(s, user.id).get("fridge_inv") or [])
    now = datetime.now(timezone.utc).isoformat(timespec="minutes")
    if action == "add":
        names = [x.strip() for x in name.split(",") if x.strip()][:10]
        inv, _ = fridge_scan.merge(inv, [{"name": n} for n in names], False, now)
        for i in inv:
            if i.get("at") == now and i.get("src") == "фото":
                i["src"] = "вручну"
    elif action == "remove":
        inv = [i for i in inv if i["name"] != name]
    elif action == "clear":
        inv = []
    with SessionLocal.begin() as s:
        update_prefs(s, user.id, fridge_inv=inv, fridge_at=now)
    return redirect("/fridge#smart")


@app.post("/fridge/basics")
async def fridge_basics(request: Request, user: User = Depends(require_user)):
    """Базовий набір — що людина хоче завжди мати вдома."""
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    chosen = [x for x in form.getlist("basic") if x][:60]
    chosen += [x.strip().lower() for x in (form.get("more") or "").split(",") if x.strip()][:15]
    seen, basics = set(), []
    for b in chosen:
        if b not in seen:
            seen.add(b)
            basics.append(b[:40])
    with SessionLocal.begin() as s:
        update_prefs(s, user.id, fridge_basics=basics or None)
    return redirect("/fridge#smart")


@app.post("/fridge/to-shopping")
async def fridge_to_shopping(request: Request, user: User = Depends(require_user)):
    """Продукти, яких бракує в холодильнику, — у список покупок (без дублів з тим, що вже в списку)."""
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    names = [x for x in form.getlist("item") if x.strip()][:40]
    with SessionLocal.begin() as s:
        listed = {kitchen._nz(i.name) for i in shopping_of(s, user.id) if not i.done}
        n = 0
        for nm in names:
            if kitchen._nz(nm) not in listed:
                s.add(ShoppingItem(user_id=user.id, name=nm.strip()[:80], qty="", source="холодильник"))
                listed.add(kitchen._nz(nm))
                n += 1
    _fridge_flash(user.id, "ok", f"Додано до списку покупок: {n}." if n else "Усе це вже є у списку покупок.")
    return redirect("/fridge#smart")


# ── Спільна родина: кілька кабінетів, один список покупок ────────────────────
HOUSEHOLD_MAX = 8


def _new_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(8))
    return raw[:4] + "-" + raw[4:]


def leave_household(s, user_id: int) -> None:
    m = s.get(HouseholdMember, user_id)
    if not m:
        return
    hid = m.household_id
    s.delete(m)
    s.flush()
    rest = s.scalars(select(HouseholdMember).where(HouseholdMember.household_id == hid).order_by(HouseholdMember.joined_at)).all()
    h = s.get(Household, hid)
    if not rest:
        if h:
            s.delete(h)
    elif h and h.owner_id == user_id:
        h.owner_id = rest[0].user_id          # власник пішов — керує той, хто приєднався першим


def household_view(user_id: int) -> dict | None:
    with SessionLocal() as s:
        h = household_of(s, user_id)
        if not h:
            return None
        ms = s.scalars(select(HouseholdMember).where(HouseholdMember.household_id == h.id).order_by(HouseholdMember.joined_at)).all()
        members = []
        for m in ms:
            u = s.get(User, m.user_id)
            p = profile_of(s, m.user_id)
            members.append({"name": p.get("name") or (u.username if u else "—"), "login": u.username if u else "",
                            "me": m.user_id == user_id, "owner": m.user_id == h.owner_id})
        return {"name": h.name, "code": h.code, "members": members, "owner": h.owner_id == user_id}


@app.get("/household", response_class=HTMLResponse)
def household_page(request: Request, user: User = Depends(require_user), code: str = "", error: str = "", ok: str = ""):
    return render(request, "household.html", h=household_view(user.id), code=code[:12], error=error[:200], ok=ok[:200],
                  max_members=HOUSEHOLD_MAX)


@app.post("/household/create")
def household_create(request: Request, name: str = Form(""), csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        if s.get(HouseholdMember, user.id):
            return redirect("/household")
        code = _new_code()
        while s.scalar(select(Household.id).where(Household.code == code)):
            code = _new_code()
        h = Household(code=code, name=(name.strip() or "Наша родина")[:60], owner_id=user.id)
        s.add(h)
        s.flush()
        s.add(HouseholdMember(user_id=user.id, household_id=h.id))
    return redirect("/household?ok=" + quote("Спільну родину створено. Надішліть код рідним."))


@app.post("/household/join")
def household_join(request: Request, code: str = Form(""), csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    code = re.sub(r"[^A-Z0-9]", "", code.upper())
    code = code[:4] + "-" + code[4:8] if len(code) == 8 else code
    with SessionLocal.begin() as s:
        if s.get(HouseholdMember, user.id):
            return redirect("/household?error=" + quote("Ви вже в спільній родині. Щоб приєднатися до іншої, спершу вийдіть."))
        h = s.scalar(select(Household).where(Household.code == code))
        if not h:
            return redirect("/household?error=" + quote("Код не знайдено. Перевірте його в того, хто запросив."))
        count = s.scalar(select(func.count()).select_from(HouseholdMember).where(HouseholdMember.household_id == h.id))
        if count >= HOUSEHOLD_MAX:
            return redirect("/household?error=" + quote(f"У спільній родині вже {HOUSEHOLD_MAX} кабінетів — це максимум."))
        s.add(HouseholdMember(user_id=user.id, household_id=h.id))
    return redirect("/household?ok=" + quote("Ви приєдналися. Список покупок тепер спільний."))


@app.post("/household/leave")
def household_leave(request: Request, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        leave_household(s, user.id)
    return redirect("/household?ok=" + quote("Ви вийшли зі спільної родини. Ваші покупки лишилися у вас."))


@app.post("/household/code")
def household_new_code(request: Request, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        h = household_of(s, user.id)
        if h and h.owner_id == user.id:
            h.code = _new_code()
    return redirect("/household?ok=" + quote("Новий код готовий; старий більше не працює."))


# ── Поділитися: публічна сторінка страви з прев'ю для Telegram/Facebook і картка для Instagram ──
def public_base(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{proto}://{request.headers.get('host') or request.url.netloc}"


def _public_recipe(key: str) -> dict:
    r = next((x for x in kitchen.RECIPES if x["key"] == key), None)   # лише страви бази: власні рецепти приватні
    if not r:
        raise HTTPException(status_code=404, detail="Рецепт не знайдено")
    return r


@app.get("/r/{key}.png", include_in_schema=False)
def share_card(request: Request, key: str, fmt: str = "post", lang: str = ""):
    r = _public_recipe(key)
    lg = i18n.pick(lang or get_lang(request))
    tr = lambda t: i18n.tr(t, lg)
    meta = " · ".join([tr(r.get("category", "")), tr(r.get("time", "")), tr(f"{kitchen.base_servings(r)} порц.")])
    png = share.card_png(tr(r["name"]), r.get("img"), meta, tr("щоденна розкіш домашньої кухні"), fmt if fmt in share.SIZES else "post")
    return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/r/{key}", response_class=HTMLResponse)
def share_page(request: Request, key: str):
    r = _public_recipe(key)
    lang = get_lang(request)
    base = public_base(request)
    return render(request, "share.html", r=r, data=kitchen.scaled(r, None), nut=kitchen.nutrition(r), video=kitchen.video_of(key),
                  og_image=f"{base}/r/{key}.png?fmt=og&lang={lang}", og_url=f"{base}/r/{key}")


# ── Інструкція (доступна й без входу) ───────────────────────────────────────
@app.get("/help", response_class=HTMLResponse)
def help_page(request: Request):
    showcase = [recipe_view(r) for r in kitchen.RECIPES]
    cats = sorted({x["cat"] for x in showcase if x["cat"]})
    return render(request, "help.html", daily=SHARED_DAILY, total=len(kitchen.RECIPES), showcase=showcase, cats=cats)


# ── Довідник ─────────────────────────────────────────────────────────────────
@app.get("/guide", response_class=HTMLResponse)
def guide_page(request: Request, user: User = Depends(require_user)):
    return render(request, "guide.html", sauces=kitchen.SAUCES, groups=kitchen.DRINK_GROUPS, drinks=kitchen.DRINKS,
                  measures=kitchen.MEASURES, oven=kitchen.OVEN, tips=kitchen.TIPS, tables=kitchen.TABLE_STYLES)


# ── Налаштування: ключ і модель ──────────────────────────────────────────────
@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(require_user), welcome: int = 0, saved: int = 0, error: str = ""):
    return render(request, "settings.html", masked=mask_key(decrypt_key(user.api_key_enc)),
                  has_key=bool(user.api_key_enc), shared_on=bool(SHARED_KEY), daily=SHARED_DAILY, has_code=care.has_code(user.id), model_id=user.model_id, models=cb_agent.MODEL_CHAIN,
                  welcome=welcome, saved=saved, error=error, keys_url=AISTUDIO_KEYS_URL)


@app.post("/settings/check-key")
def settings_check_key(request: Request, api_key: str = Form(""), csrf: str = Form(None),
                       user: User = Depends(require_user)):
    check_csrf(request, csrf)
    status, message = cb_agent.verify_key(api_key)
    return jresp(request, {"status": status, "message": message})


@app.post("/settings")
def settings_save(request: Request, api_key: str = Form(""), model_id: str = Form(""), custom_model: str = Form(""),
                  csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    chosen = (custom_model or model_id or "").strip()
    key = api_key.strip()
    if key:
        status, message = cb_agent.verify_key(key)
        if status == "invalid":
            return redirect("/settings?error=" + quote("Ключ не збережено. " + message))
    with SessionLocal.begin() as s:
        u = s.get(User, user.id)
        first_key = key and not u.api_key_enc
        if key:
            u.api_key_enc = encrypt_key(key)
        if chosen and len(chosen) <= 80 and all(c.isalnum() or c in "-._" for c in chosen):
            u.model_id = chosen
    if first_key:
        return redirect("/chat?ready=1")
    return redirect("/settings?saved=1")


@app.post("/settings/delete-key")
def settings_delete_key(request: Request, csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        s.get(User, user.id).api_key_enc = None
    return redirect("/settings?saved=1")


@app.post("/account/delete")
def account_delete(request: Request, password: str = Form(...), csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    if not verify_password(password, user.password_hash):
        return redirect("/settings?error=Невірний пароль: акаунт не видалено")
    with SessionLocal.begin() as s:
        leave_household(s, user.id)
        for model in USER_TABLES:
            s.execute(delete(model).where(model.user_id == user.id))
        s.execute(delete(User).where(User.id == user.id))
    request.session.clear()
    return redirect("/register")


from . import care  # noqa: E402  — наприкінці: care використовує функції цього модуля

app.include_router(care.router)
app.add_exception_handler(Exception, care.on_crash)
app.add_exception_handler(care.HTTPError, care.on_http_error)
app.add_exception_handler(care.BadForm, care.on_http_error)
