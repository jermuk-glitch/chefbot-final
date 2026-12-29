"""Турбота про людей: відновлення пароля, підтримка, сторінка адміністратора, технічний стан."""
import hashlib
import hmac
import os
import re
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError as BadForm
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from starlette.exceptions import HTTPException as HTTPError

from . import faq, helper, i18n, manager, ops
from . import main as web
from .db import Recovery, ResetLink, SessionLocal, SupportTicket, User, now_utc
from .main import (BUILD, SHARED_KEY, check_csrf, get_lang, public_base, redirect, render, require_user, start_session,
                   wants_json)
from .security import blind_index, hash_password, verify_password

router = APIRouter()
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"     # без схожих 0/O, 1/I/L
RESET_HOURS = 24
MIN_PASSWORD = 8


# ── Код відновлення ──────────────────────────────────────────────────────────
def new_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(16))
    return "-".join(raw[i:i + 4] for i in range(0, 16, 4))


def _clean(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch in ALPHABET)


def issue_code(session, user_id: int) -> str:
    code = new_code()
    row = session.get(Recovery, user_id)
    if row is None:
        session.add(Recovery(user_id=user_id, code_hash=hash_password(_clean(code))))
    else:
        row.code_hash, row.created_at = hash_password(_clean(code)), now_utc()
    return code


def has_code(user_id: int) -> bool:
    with SessionLocal() as s:
        return s.get(Recovery, user_id) is not None


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _show_code(request: Request, code: str, title: str):
    return _no_store(render(request, "code.html", code=code, title=title))


@router.post("/settings/recovery", response_class=HTMLResponse)
def recovery_create(request: Request, password: str = Form(""), csrf: str = Form(None), user: User = Depends(require_user)):
    """Новий код замінює попередній. Пароль питаємо, щоб чужа людина за відкритим комп'ютером не забрала доступ."""
    check_csrf(request, csrf)
    who = str(user.id)
    if ops.too_many("code", who, 10):
        return redirect("/settings?error=Забагато спроб. Спробуйте за 15 хвилин.#recovery")
    if not verify_password(password, user.password_hash):
        ops.failed("code", who)
        return redirect("/settings?error=Невірний пароль: код не створено#recovery")
    with SessionLocal.begin() as s:
        code = issue_code(s, user.id)
    return _show_code(request, code, "Ваш код відновлення")


@router.get("/recover", response_class=HTMLResponse)
def recover_page(request: Request):
    return render(request, "recover.html", mode="code", error=None, token="")


@router.post("/recover", response_class=HTMLResponse)
def recover(request: Request, username: str = Form(...), code: str = Form(...), password: str = Form(...), csrf: str = Form(None)):
    check_csrf(request, csrf)
    who = blind_index(username)
    error = None
    if len(password) < MIN_PASSWORD:
        error = "Пароль має бути не коротшим за 8 символів."
    elif ops.too_many("recover", who, 5):
        error = "Забагато спроб. Спробуйте за 15 хвилин."
    if not error:
        with SessionLocal.begin() as s:
            user = s.scalar(select(User).where(User.username_hash == who))
            row = s.get(Recovery, user.id) if user else None
            # хеш рахуємо завжди: за часом відповіді не можна дізнатися, чи існує такий логін
            good = verify_password(_clean(code), row.code_hash if row else _DUMMY)
            if row and good:
                user.password_hash = hash_password(password)
                fresh, uid = issue_code(s, user.id), user.id
            else:
                error = "Логін або код не збігаються."
        if error:
            ops.failed("recover", who)
    if error:
        return render(request, "recover.html", mode="code", error=error, token="")
    ops.stat("recovered")
    start_session(request, uid)
    return _show_code(request, fresh, "Пароль змінено. Ось новий код відновлення")


_DUMMY = hash_password(secrets.token_hex(8))


# ── Одноразове посилання від адміністратора ─────────────────────────────────
def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _link(session, token: str) -> ResetLink | None:
    return session.scalar(select(ResetLink).where(ResetLink.token_hash == _token_hash(token), ResetLink.expires_at > now_utc()))


@router.get("/reset/{token}", response_class=HTMLResponse)
def reset_page(request: Request, token: str):
    with SessionLocal() as s:
        ok = _link(s, token) is not None
    return _no_store(render(request, "recover.html", mode="link" if ok else "expired", error=None, token=token if ok else ""))


@router.post("/reset/{token}", response_class=HTMLResponse)
def reset_save(request: Request, token: str, password: str = Form(...), csrf: str = Form(None)):
    check_csrf(request, csrf)
    if len(password) < MIN_PASSWORD:
        return _no_store(render(request, "recover.html", mode="link", error="Пароль має бути не коротшим за 8 символів.", token=token))
    with SessionLocal.begin() as s:
        row = _link(s, token)
        # видаляємо й перевіряємо, що видалили саме ми: два одночасні запити не використають посилання двічі
        if row is None or s.execute(delete(ResetLink).where(ResetLink.id == row.id)).rowcount != 1:
            uid = None
        else:
            uid = row.user_id
            s.get(User, uid).password_hash = hash_password(password)
            s.execute(delete(ResetLink).where(ResetLink.user_id == uid))
            code = issue_code(s, uid)
    if uid is None:
        return render(request, "recover.html", mode="expired", error=None, token="")
    ops.stat("recovered")
    start_session(request, uid)
    return _show_code(request, code, "Пароль змінено. Ось новий код відновлення")


# ── Підтримка ────────────────────────────────────────────────────────────────
@router.get("/support", response_class=HTMLResponse)
def support_page(request: Request, user: User = Depends(require_user), sent: int = 0):
    with SessionLocal() as s:
        rows = s.scalars(select(SupportTicket).where(SupportTicket.user_id == user.id).order_by(SupportTicket.id.desc()).limit(20)).all()
    tickets = [{"id": t.id, "text": t.text, "reply": t.reply, "status": t.status, "at": t.created_at.strftime("%d.%m.%Y")} for t in rows]
    return render(request, "support.html", to_telegram=manager.connected(), tickets=tickets, faq=faq.public(), sent=sent,
                  error="Сьогодні ви вже надіслали багато звернень. Ми їх прочитаємо." if sent == 2 else None)


@router.post("/support")
def support_send(request: Request, text: str = Form(...), csrf: str = Form(None), user: User = Depends(require_user)):
    check_csrf(request, csrf)
    text = text.strip()[:2000]
    if len(text) < 3:
        return redirect("/support")
    if not ops.take(f"support:{user.id}:{ops.today()}", 10):
        return redirect("/support?sent=2")
    with SessionLocal.begin() as s:                 # спершу зберігаємо: навіть якщо відповідь не вдасться, звернення не загубиться
        row = SupportTicket(user_id=user.id, text=text)
        s.add(row)
        s.flush()
        tid = row.id
    ops.stat("support")

    def may_use_ai() -> bool:
        return not ops.SHARED_TOTAL or ops.take(f"shared:{ops.today()}", ops.SHARED_TOTAL)
    res = helper.handle(text, web.SHARED_KEY or None, may_use_ai)
    ops.bump(f"topic:{ops.today()}:{res['topic']}", ttl=timedelta(days=ops.KEEP_STATS_DAYS))
    if res["reply"]:
        with SessionLocal.begin() as s:
            t = s.get(SupportTicket, tid)
            t.reply, t.status, t.replied_at = res["reply"], "auto", now_utc()
        ops.stat("support_auto")
    else:
        manager.in_background(manager.ticket_waits, tid)
    return redirect("/support?sent=1")


@router.post("/support/{tid}/more")
def support_more(request: Request, tid: int, csrf: str = Form(None), user: User = Depends(require_user)):
    """«Не допомогло»: автоматичну відповідь відхилено, звернення переходить до власниці."""
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        t = s.get(SupportTicket, tid)
        if t is None or t.user_id != user.id:
            raise HTTPException(status_code=404)
        again = t.status == "auto"
        if again:
            t.status = "open"
    if again:
        ops.stat("support_more")
        manager.in_background(manager.ticket_waits, tid)
    return redirect("/support")


# ── Адміністратор ────────────────────────────────────────────────────────────
def is_admin(user: User | None) -> bool:
    name = (os.getenv("CHEFBOT_ADMIN") or "").strip()
    return bool(user and name and hmac.compare_digest(user.username_hash, blind_index(name)))


def require_admin(user: User = Depends(require_user)) -> User:
    if not is_admin(user):
        raise HTTPException(status_code=404)      # не показуємо, що така сторінка існує
    return user


def _admin(request: Request, **ctx):
    days = [(now_utc().date() - timedelta(days=i)).isoformat() for i in range(7)]
    with SessionLocal() as s:
        rows = s.scalars(select(SupportTicket).where(SupportTicket.status == "open").order_by(SupportTicket.id).limit(50)).all()
    tickets = [{"id": t.id, "text": t.text, "tried": t.reply, "at": t.created_at.strftime("%d.%m.%Y %H:%M"), "hint": faq.find(t.text)} for t in rows]
    return _no_store(render(request, "admin.html", days=days, table={d: ops.stats(d) for d in days}, names=ops.STATS,
                            people=ops.people(), errors=ops.errors(24 * 7), tickets=tickets, st=ops.status(BUILD, bool(SHARED_KEY)),
                            tg={"token": bool(manager.token()), "on": manager.connected()}, **{"tg_url": None, "link": None, "link_for": "", "error": None, **ctx}))


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, _: User = Depends(require_admin)):
    return _admin(request)


@router.post("/admin/reset", response_class=HTMLResponse)
def admin_reset(request: Request, username: str = Form(...), csrf: str = Form(None), _: User = Depends(require_admin)):
    check_csrf(request, csrf)
    token = secrets.token_urlsafe(32)
    with SessionLocal.begin() as s:
        u = s.scalar(select(User).where(User.username_hash == blind_index(username)))
        if u:
            s.execute(delete(ResetLink).where(ResetLink.user_id == u.id))
            s.add(ResetLink(user_id=u.id, token_hash=_token_hash(token), expires_at=now_utc() + timedelta(hours=RESET_HOURS)))
    if not u:
        return _admin(request, error="Кабінету з таким логіном немає.")
    return _admin(request, link=f"{public_base(request)}/reset/{token}", link_for=username.strip().lower())


@router.post("/admin/telegram", response_class=HTMLResponse)
def admin_telegram(request: Request, action: str = Form("link"), csrf: str = Form(None), _: User = Depends(require_admin)):
    check_csrf(request, csrf)
    if action == "off":
        manager.call("deleteWebhook")
        manager.put("tg_owner", None)
        return _admin(request)
    if not manager.token():
        return _admin(request, error="Спершу додайте TELEGRAM_BOT_TOKEN на Render.")
    res = manager.start_link(public_base(request))
    return _admin(request, error=res.get("error"), tg_url=res.get("url"))


@router.post("/telegram/hook", include_in_schema=False)
def telegram_hook(request: Request, update: dict):
    """Приймає лише запити з підписом, який знають тільки наш сервер і Telegram."""
    given = request.headers.get("x-telegram-bot-api-secret-token") or ""
    if not manager.token() or not hmac.compare_digest(given.encode(), manager.hook_secret().encode()):
        raise HTTPException(status_code=404)
    try:
        manager.handle(update)
    except Exception as e:              # інакше Telegram надсилатиме той самий запит знову й знову
        ops.record_error(e, "POST /telegram/hook", BUILD)
    return {"ok": True}


@router.post("/admin/support/{tid}")
def admin_reply(request: Request, tid: int, reply: str = Form(""), action: str = Form("reply"), csrf: str = Form(None),
                _: User = Depends(require_admin)):
    check_csrf(request, csrf)
    with SessionLocal.begin() as s:
        t = s.get(SupportTicket, tid)
        if t is None:
            raise HTTPException(status_code=404)
        if action == "close":
            t.status = "closed"
        elif reply.strip():
            t.reply, t.status, t.replied_at = reply.strip()[:4000], "answered", now_utc()
    return redirect("/admin#support")


# ── Технічний стан ───────────────────────────────────────────────────────────
@router.get("/status.json", include_in_schema=False)
def status_json():
    st = ops.status(BUILD, bool(SHARED_KEY))
    return JSONResponse(st, status_code=200 if st["ok"] else 503, headers={"Cache-Control": "no-store"})


# ── Сигнали зі сторінки: час у застосунку і збої в браузері ────────────────
@router.post("/api/beat", include_in_schema=False)
def beat(request: Request, user: User = Depends(require_user)):
    check_csrf(request, request.headers.get("x-csrf-token"))
    ops.beat(user.id)
    return {"ok": True}


class Oops(BaseModel):
    kind: str = Field(max_length=12)
    page: str = Field(default="", max_length=200)
    src: str = Field(default="", max_length=200)
    line: int = 0


CAM = {"denied": "доступ заборонено", "nocam": "камери немає", "busy": "камеру зайняла інша програма", "noframes": "камера не дає зображення",
       "unsupported": "браузер не підтримує камеру", "rejected": "сервер відхилив знімок", "expired": "сеанс закінчився"}
IN_APP = re.compile(r"FBAN|FBAV|Instagram|Telegram|Viber|; wv\)|\bLine/", re.I)


@router.post("/api/oops", include_in_schema=False)
def oops(request: Request, body: Oops, user: User = Depends(require_user)):
    """Збій у браузері: лише сторінка, наш файл і рядок. Текст помилки не приймаємо — у ньому може бути введене людиною."""
    check_csrf(request, request.headers.get("x-csrf-token"))
    if body.kind not in ("js", "net", "cam") or not ops.take(f"oops:{user.id}:{ops.today()}", 40):
        return {"ok": False}
    if body.kind == "net":
        ops.stat("net_fail")
        return {"ok": True}
    if body.kind == "cam":
        ops.stat("cam_fail")
        inapp = " · вбудований браузер" if IN_APP.search(request.headers.get("user-agent") or "") else ""
        ops.record_error(None, f"холодильник · {CAM.get(body.src, 'інше')}{inapp}", BUILD, kind="CameraIssue")
        return {"ok": True}
    page = re.sub(r"/[ru]\d+", "/{key}", body.page.split("?")[0])
    page = page if re.fullmatch(r"/[a-z\-/{}]{0,60}", page) else "/?"
    src = body.src.split("?")[0].rsplit("/", 1)[-1]
    src = src if re.fullmatch(r"[a-z\-]{1,20}\.js", src) else "сторінка"
    ops.stat("js_error")
    ops.record_error(None, f"{page} · {src}:{max(0, min(body.line, 99999))}", BUILD, kind="BrowserError")
    return {"ok": True}


SAY = {400: "Сторінка була відкрита надто довго, тому дія не виконалася. Відкрийте її знову й повторіть.",
       404: "Такої сторінки або рецепта немає. Можливо, посилання застаріло.",
       413: "Файл завеликий. Спробуйте менше фото.",
       422: "Не всі поля заповнено правильно. Поверніться й перевірте їх."}


async def on_http_error(request: Request, exc):
    """Замість технічного {"detail": …} — людська сторінка: що сталося і що робити далі."""
    form_error = isinstance(exc, BadForm)
    code = 422 if form_error else exc.status_code
    if code < 400 or request.url.path.startswith("/api/") or "text/html" not in (request.headers.get("accept") or ""):
        return await (request_validation_exception_handler if form_error else http_exception_handler)(request, exc)
    return _plain_page(request, SAY.get(code, "Не вдалося виконати дію. Спробуйте ще раз."), code)


def _plain_page(request: Request, msg: str, code: int, retry: bool = False) -> HTMLResponse:
    back = request.url.path if request.method == "GET" and code >= 500 else "/"
    # адреса — з нашого ж запиту, але в HTML вставляємо лише екрановану
    import html as H
    page = ('<!doctype html><html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>ChefBot</title><link rel="stylesheet" href="/static/style.css"></head><body><main class="page narrow"><section class="card">'
            f'<h1>ChefBot</h1><p>{msg}</p><div class="actions">'
            + (f'<a class="btn" href="{H.escape(back, quote=True)}">Спробувати ще раз</a>' if retry else "")
            + '<a class="btn ghost" href="/">На головну</a><a class="btn ghost" href="/support">Написати в підтримку</a></div></section></main></body></html>')
    return HTMLResponse(i18n.tr_html(page, get_lang(request)), status_code=code)


async def on_crash(request: Request, exc: Exception):
    """Несподівана помилка: записати в журнал (без даних людини) і показати зрозумілу сторінку замість «Internal Server Error»."""
    route = getattr(request.scope.get("route"), "path", "невідомий маршрут")   # шаблон /recipes/{key}, а не сама адреса
    fp = ops.record_error(exc, f"{request.method} {route}", BUILD)
    ops.stat("http_5xx")
    manager.in_background(manager.crashed, fp)
    msg = "Щось пішло не так. Ми вже записали цю помилку. Спробуйте ще раз за хвилину."
    if wants_json(request) or route.startswith(("/api/", "/fridge/live")):
        return JSONResponse({"error": i18n.tr(msg, get_lang(request))}, status_code=500)
    return _plain_page(request, msg, 500, retry=True)
