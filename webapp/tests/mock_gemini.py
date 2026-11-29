"""Мок-сервер Gemini API для тестів ChefBot: справжній клієнт google-genai і Agno,
але відповіді «моделі» задані сценарієм. Так перевіряємо весь цикл агента
(виклик інструмента → результат → відповідь) без ключа і без мережі."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

REQUESTS: list[dict] = []   # усі запити до «моделі» — для перевірок у тестах
UNAVAILABLE: set[str] = set()  # моделі, які відповідають 503 (імітація «high demand»)
MISSING: set[str] = set()      # моделі, яких «не існує» (404)


def _text(parts):
    return " ".join(p.get("text", "") for p in parts if "text" in p)


def _reply_text(text):
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 10, "totalTokenCount": 20}}


def _reply_call(name, args):
    return {"candidates": [{"content": {"role": "model", "parts": [{"functionCall": {"name": name, "args": args}}]},
                            "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 10, "totalTokenCount": 20}}


def scripted_model(body: dict) -> dict:
    contents = body.get("contents", [])
    system = _text((body.get("systemInstruction") or {}).get("parts", []))
    last = contents[-1] if contents else {}
    parts = last.get("parts", [])

    # Після результату інструмента — «пояснюємо» його (або продовжуємо ланцюжок)
    responses = [p["functionResponse"] for p in parts if "functionResponse" in p]
    if responses:
        r = responses[-1]
        data = r.get("response", {})
        raw = data.get("result", data)
        try:
            res = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            res = {}
        name = r["name"]
        if name == "search_recipes":
            if res.get("recipes"):
                return _reply_call("get_recipe", {"dish": res["recipes"][0]["name"], "servings": 8})
            return _reply_text("На жаль, у базі немає такої страви.")
        if name == "get_recipe":
            lines = "\n".join(f"- {a} — {q}" for a, q in res.get("amounts", []))
            return _reply_text(f"**{res.get('name')}** на {res.get('servings')} порц.:\n{lines}")
        if name == "convert_units":
            if "result" in res:
                return _reply_text(f"Це {res['result']:g} г.")
            if "MOCK_INVENT" in json.dumps(contents, ensure_ascii=False):
                return _reply_text("Густина невідома, але зазвичай це 170-180 грамів.")
            return _reply_text("Густина невідома — краще зважити.")
        if name == "find_substitute":
            return _reply_text("Замінники: " + "; ".join(x["замінник"] for x in res.get("substitutes", [])))
        if name == "get_sauce":
            return _reply_text(f"Раджу {res.get('name')}.")
        if name == "pair_drinks":
            return _reply_text("До страви: " + ", ".join(f"{d['name']} ({d['temp']})" for d in res.get("drinks", [])))
        if name == "plan_week_menu":
            days = res.get("меню", [])
            return _reply_text("Меню на тиждень:\n" + "\n".join(f"- {d['день']}: {d['обід']}, {d['вечеря']}" for d in days))
        if name == "get_nutrition":
            return _reply_text(f"Оцінка: ≈ {res.get('kcal')} ккал на порцію.")
        if name == "add_to_shopping":
            return _reply_text(f"Додала {res.get('items_added')} продуктів до списку покупок.")
        if name == "save_preferences":
            return _reply_text("Зберегла у профіль: " + res.get("profile", ""))
        if name == "add_favorite":
            return _reply_text(f"Зберегла «{res.get('saved')}» в улюблені.")
        if name == "list_favorites":
            return _reply_text("Ваші улюблені: " + ", ".join(f["name"] for f in res.get("favorites", [])))
        if name == "save_family_member":
            return _reply_text("Запам'ятала: " + res.get("family", ""))
        return _reply_text("Готово.")

    user = _text(parts)
    low = user.lower()
    if "меню на тиждень" in low:
        return _reply_call("plan_week_menu", {"new": True})
    if "MOCK_FAKE_SHOP" in user:
        return _reply_text("Додала все до списку покупок!")
    if "MOCK_ALLERGEN" in user:
        return _reply_text("Раджу пасту з креветками у вершковому соусі — Паста з креветками у вершковому соусі чудова.")
    if "MOCK_INVENT" in user:
        return _reply_call("convert_units", {"amount": 1, "from_unit": "склянка", "to_unit": "г", "ingredient": "кіноа"})
    if "дієт" in low and "не люблю" in low:
        return _reply_call("save_preferences", {"diets": ["пескетаріанська"], "dislikes": ["гриби"], "name": "Надія"})
    if "що в мене в улюблених" in low or "що в улюблених" in low:
        return _reply_call("list_favorites", {})
    if "улюблен" in low:
        return _reply_call("add_favorite", {"dish": "сирники"})
    if "легке" in low:
        return _reply_call("search_recipes", {"query": "", "diets": ["легка"]})
    if "алергія" in low:
        return _reply_call("save_family_member", {"name": "син", "allergies": ["горіхи"]})
    if "склянк" in low:
        return _reply_call("convert_units", {"amount": 2, "from_unit": "склянка", "to_unit": "г", "ingredient": "борошно"})
    if "замін" in low:
        return _reply_call("find_substitute", {"ingredient": "яйце", "dish": "сирники"})
    if "соус" in low:
        return _reply_call("get_sauce", {"query": "курка"})
    if "вино" in low:
        return _reply_call("pair_drinks", {"dish": "Стейк з перцевим соусом", "wine_first": True})
    if "калорі" in low:
        return _reply_call("get_nutrition", {"dish": "сирники"})
    if "покупк" in low:
        return _reply_call("add_to_shopping", {"dish": "Лосось у медово-гірчичному соусі", "servings": 4})
    if "рецепт" in low or "приготувати" in low:
        q = re.sub(r"(дай|рецепт|на \d+ порц\w*|що приготувати)", "", low).strip(" ?")
        return _reply_call("search_recipes", {"query": q})
    return _reply_text("Я допомагаю з рецептами, мірами й замінниками.")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        key = self.headers.get("x-goog-api-key")
        REQUESTS.append({"path": self.path, "body": None, "key": key, "model": ""})
        if key == "BAD_KEY_000000000000000000000000000":
            payload, status = {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                                         "status": "INVALID_ARGUMENT"}}, 400
        else:
            payload, status = {"models": [{"name": "models/gemini-3.5-flash-lite"}, {"name": "models/gemini-2.5-flash"}]}, 200
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        REQUESTS.append({"path": self.path, "body": body, "key": self.headers.get("x-goog-api-key")})
        model = re.search(r"models/([^:/]+):", self.path)
        model = model.group(1) if model else ""
        REQUESTS[-1]["model"] = model
        if (self.headers.get("x-goog-api-key") or "").startswith("AIzaNOFREE"):
            payload, status = {"error": {"code": 403, "message": "The Gemini API free tier is not available for this project. "
                                         "To use the Gemini API, please set up billing to upgrade to the paid tier.",
                                         "status": "PERMISSION_DENIED"}}, 403
        elif self.headers.get("x-goog-api-key") == "BAD_KEY":
            payload, status = {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                                         "status": "INVALID_ARGUMENT"}}, 400
        elif model in UNAVAILABLE:
            payload, status = {"error": {"code": 503, "message": "This model is currently experiencing high demand. "
                                         "Spikes in demand are usually temporary. Please try again later.",
                                         "status": "UNAVAILABLE"}}, 503
        elif model in MISSING:
            payload, status = {"error": {"code": 404, "message": f"models/{model} is not found for API version v1beta",
                                         "status": "NOT_FOUND"}}, 404
        else:
            payload, status = scripted_model(body), 200
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start() -> str:
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"
