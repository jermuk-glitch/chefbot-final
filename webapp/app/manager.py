"""Агент-менеджер: приносить власниці в Telegram лише те, що потребує людини, і виконує її рішення.

  подія (складне звернення, новий збій) → повідомлення з кнопками → рішення власниці → дія коду

Межі записані тут, у коді, а не в проханні до моделі:
  • агент слухає лише один чат — той, що власниця прив'язала одноразовим кодом зі сторінки /admin;
  • перелік дій закритий: показати стан, підготувати відповідь, надіслати її, закрити звернення;
  • людині нічого не йде без кнопки «Надіслати»;
  • паролів, посилань для входу, даних кабінетів і оновлень сайту серед дій немає.
Без змінної TELEGRAM_BOT_TOKEN модуль спить, а звернення, як і раніше, чекають на сторінці /admin.
"""
import hashlib
import hmac
import os
import secrets
import threading
from datetime import timedelta

import httpx
from sqlalchemy import select

from . import faq, helper, ops
from .db import SessionLocal, Setting, SupportTicket, now_utc

API = "https://api.telegram.org/bot{token}/{method}"
LIMIT = 3500            # запас до межі довжини повідомлення
ERRORS_PER_DAY = 10     # більше сповіщень про збої за день — уже шум
HELP = ("Я сповіщаю про звернення, з якими ChefBot не впорався, і про нові збої.\n\n"
        "Щоб відповісти людині, скористайтеся функцією «Відповісти» на моє повідомлення й напишіть текст: я покажу його ще раз, "
        "а надішлю лише після кнопки «Надіслати».\n\n/stan — стан застосунку\n/zvernennya — що чекає на вас")


def token() -> str:
    return (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()


def hook_secret() -> str:
    """Підпис, яким Telegram засвідчує кожен запит. Виводиться з ключів сервера, окремо зберігати не треба."""
    return hmac.new(os.getenv("APP_SECRET", "").encode(), b"telegram:" + token().encode(), hashlib.sha256).hexdigest()


# ── Налаштування в базі (зашифровані) ────────────────────────────────────────
def get(key: str) -> str | None:
    with SessionLocal() as s:
        row = s.get(Setting, key)
        return row.value if row else None


def put(key: str, value: str | None) -> None:
    with SessionLocal.begin() as s:
        row = s.get(Setting, key)
        if value is None:
            if row:
                s.delete(row)
        elif row:
            row.value = value
        else:
            s.add(Setting(key=key, value=value))


def connected() -> bool:
    return bool(token() and get("tg_owner"))


# ── Зв'язок із Telegram ──────────────────────────────────────────────────────
def call(method: str, **data) -> dict:
    try:
        r = httpx.post(API.format(token=token(), method=method), json=data, timeout=8)
        d = r.json()
        return d if isinstance(d, dict) else {"ok": False}
    except Exception as e:      # адресу запиту не друкуємо: у ній ключ бота
        print(f"[ChefBot] Telegram недоступний: {type(e).__name__}", flush=True)
        return {"ok": False}


def say(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> bool:
    chat = get("tg_owner")
    if not (token() and chat):
        return False
    data = {"chat_id": int(chat), "text": text[:LIMIT]}         # без parse_mode: текст людини не стане розміткою
    if buttons:
        data["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": c} for t, c in row] for row in buttons]}
    return bool(call("sendMessage", **data).get("ok"))


def in_background(fn, *args) -> None:
    """Людина не чекає на Telegram, а збій сповіщення не ламає її дію."""
    def run():
        try:
            fn(*args)
        except Exception as e:
            print(f"[ChefBot] агент: {type(e).__name__}", flush=True)
    threading.Thread(target=run, daemon=True).start()


# ── Підключення: одноразовий код зі сторінки /admin ──────────────────────────
def start_link(base: str) -> dict:
    """Вмикає приймання повідомлень і готує посилання, за яким власниця прив'яже свій чат."""
    me = call("getMe")
    if not me.get("ok"):
        return {"error": "Telegram не прийняв ключ бота. Перевірте TELEGRAM_BOT_TOKEN на Render."}
    hook = call("setWebhook", url=f"{base}/telegram/hook", secret_token=hook_secret(), allowed_updates=["message", "callback_query"])
    if not hook.get("ok"):
        return {"error": "Не вдалося ввімкнути приймання повідомлень. Спробуйте ще раз."}
    code = secrets.token_urlsafe(18)
    until = (now_utc() + timedelta(minutes=15)).isoformat()
    put("tg_link", hashlib.sha256(code.encode()).hexdigest() + "|" + until)
    return {"url": f"https://t.me/{me['result']['username']}?start={code}"}


def _try_link(chat: int, code: str) -> bool:
    from datetime import datetime
    saved = get("tg_link")
    if not saved or not code:
        return False
    want, until = saved.split("|", 1)
    if datetime.fromisoformat(until) < now_utc() or not hmac.compare_digest(want, hashlib.sha256(code.encode()).hexdigest()):
        return False
    put("tg_link", None)
    put("tg_owner", str(chat))
    return True


# ── Події, які будять агента ─────────────────────────────────────────────────
def ticket_text(t: SupportTicket) -> str:
    tried = f"\n\nChefBot уже відповідав, але не допомогло:\n{t.reply[:600]}" if t.reply and t.status == "open" else ""
    hint = faq.find(t.text)
    draft = f"\n\nМожлива відповідь:\n{hint['a']}" if hint and not tried and not helper.needs_human(t.text) else ""
    return f"Звернення №{t.id}\n\n{t.text[:1800]}{tried}{draft}\n\nЩоб відповісти, натисніть «Відповісти» на це повідомлення."


def ticket_waits(tid: int) -> None:
    with SessionLocal() as s:
        t = s.get(SupportTicket, tid)
    if t and t.status == "open":
        say(ticket_text(t), [[("Закрити без відповіді", f"close:{tid}")]])


def crashed(fingerprint: str) -> None:
    """Лише про новий збій і не частіше за денну межу: сто однакових помилок — одне сповіщення."""
    e = next((x for x in ops.errors(24) if x["id"] == fingerprint), None)
    if e and e["count"] == 1 and connected() and ops.take(f"tg_err:{ops.today()}", ERRORS_PER_DAY):
        say(f"Новий збій на сайті.\nДе: {e['place']}\nЩо: {e['kind']}\n\nЛюдина побачила пояснення. Помилку записано, причину розберуть під час перевірки.")


# ── Рішення власниці ─────────────────────────────────────────────────────────
def state_text() -> str:
    d = ops.stats(ops.today())
    with SessionLocal() as s:
        wait = len(s.scalars(select(SupportTicket.id).where(SupportTicket.status == "open")).all())
    mins = round(d["minutes"] / d["visitors"]) if d["visitors"] else 0
    return (f"Сьогодні\nЛюдей: {d['visitors']}, відвідувань: {d['visits']}, у середньому {mins} хв\n"
            f"Відповіді: нейромережа {d['chat_ai']}, база рецептів {d['chat_code']}\n"
            f"Холодильник: вдало {d['scan_ok']}, невдало {d['scan_fail'] + d['cam_fail']}\n"
            f"Збої сервера: {d['http_5xx']}, нейромережі: {d['ai_fail']}\n"
            f"Звернень: {d['support']}, відповів сам: {d['support_auto']}, чекають на вас: {wait}")


def _ticket_number(text: str) -> int | None:
    import re
    m = re.match(r"(?:Звернення|Відповідь на звернення) №(\d+)", text or "")
    return int(m.group(1)) if m else None


def decide(action: str, tid: int) -> str:
    with SessionLocal.begin() as s:
        t = s.get(SupportTicket, tid)
        if t is None:
            return "Такого звернення вже немає."
        if t.status in ("answered", "closed"):
            return f"Звернення №{tid} уже опрацьовано."
        if action == "close":
            t.status = "closed"
            done = f"Звернення №{tid} закрито."
        elif action == "send":
            row = s.get(Setting, f"tg_draft:{tid}")
            if row is None:
                return "Чернетки немає. Напишіть відповідь ще раз."
            t.reply, t.status, t.replied_at = row.value, "answered", now_utc()
            s.delete(row)
            done = f"Надіслано. Людина побачить відповідь на сторінці «Підтримка»."
        else:
            return "Такої дії немає."
    return done


def handle(update: dict) -> None:
    """Один запит від Telegram. Усе, що не від прив'язаного чату, мовчки пропускаємо."""
    cb = update.get("callback_query") or {}
    msg = update.get("message") or {}
    chat = ((cb.get("message") or msg).get("chat") or {})
    if chat.get("type") != "private":
        return
    text = (msg.get("text") or "").strip()
    if text.startswith("/start ") and _try_link(chat["id"], text.split(None, 1)[1]):
        say("Готово, цей чат прив'язано до ChefBot.\n\n" + HELP)
        return
    owner = get("tg_owner")
    if not owner or str(chat.get("id")) != owner:
        return
    if cb:
        call("answerCallbackQuery", callback_query_id=cb.get("id"))
        action, _, num = str(cb.get("data") or "").partition(":")
        if num.isdigit():
            if action == "drop":
                put(f"tg_draft:{num}", None)
                say("Чернетку прибрано. Звернення далі чекає.")
            else:
                say(decide(action, int(num)))
        return
    tid = _ticket_number((msg.get("reply_to_message") or {}).get("text") or "")
    if tid and text and not text.startswith("/"):
        put(f"tg_draft:{tid}", text[:3000])
        say(f"Відповідь на звернення №{tid}:\n\n{text[:3000]}", [[("Надіслати", f"send:{tid}"), ("Скасувати", f"drop:{tid}")]])
    elif text.startswith("/stan"):
        say(state_text())
    elif text.startswith("/zvernennya"):
        with SessionLocal() as s:
            ids = s.scalars(select(SupportTicket.id).where(SupportTicket.status == "open").order_by(SupportTicket.id).limit(5)).all()
        for i in ids:
            ticket_waits(i)
        if not ids:
            say("Нічого не чекає: на всі звернення відповіли.")
    else:
        say(HELP)
