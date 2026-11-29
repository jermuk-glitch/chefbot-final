/* «В улюблені» і «В покупки» без перезавантаження сторінки.
   Форма лишається звичайною (працює й без JS); тут лише перехоплюємо відправлення,
   міняємо вигляд кнопки на місці й показуємо коротке підтвердження. */
(() => {
  const toast = (text) => {
    let t = document.getElementById("cb-toast");
    if (!t) { t = document.createElement("div"); t.id = "cb-toast"; t.setAttribute("role", "status"); document.body.appendChild(t); }
    t.textContent = text; t.classList.add("show");
    clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 2200);
  };
  const paint = (form, fav) => {
    const b = form.querySelector("button"); if (!b) return;
    if (b.classList.contains("heart")) {
      b.textContent = fav ? "♥" : "♡"; b.classList.toggle("on", fav);
      b.title = fav ? T("Прибрати з улюблених") : T("Зберегти в улюблені");
    } else {
      b.textContent = fav ? T("♥ В улюблених") : T("♡ В улюблені");
    }
  };
  document.addEventListener("submit", async (e) => {
    const form = e.target;
    const m = (form.getAttribute("action") || form.action || "").match(/\/recipes\/([^/]+)\/(favorite|shop)$/);
    if (!m) return;
    e.preventDefault();
    const btn = form.querySelector("button"); if (btn) btn.disabled = true;
    try {
      const res = await fetch(form.action, { method: "POST", body: new FormData(form), headers: { Accept: "application/json" }, credentials: "same-origin" });
      if (res.redirected && /\/login/.test(res.url)) { location.href = res.url; return; }
      const d = await res.json();
      if (m[2] === "favorite") {
        document.querySelectorAll(`form[action$="/recipes/${m[1]}/favorite"]`).forEach((f) => paint(f, d.fav));
        document.dispatchEvent(new CustomEvent("cb:fav", { detail: { key: m[1], fav: d.fav } }));
        toast(d.fav ? T("Додано в улюблені ♥") : T("Прибрано з улюблених"));
        if (!d.fav && location.pathname === "/favorites") { const c = form.closest(".rcard, .card, article, li"); if (c) c.remove(); }
      } else {
        toast(T("«{0}» — у списку покупок", d.name));
      }
    } catch (err) {
      form.submit();  // якщо щось пішло не так — звичайне відправлення форми
    } finally { if (btn) btn.disabled = false; }
  });
})();
