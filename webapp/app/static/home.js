/* Головна ChefBot: список страв, картка рецепта, вибір за настроєм і перерахунок мір.
   Усі числа — з даних сервера (база рецептів, таблиці мір); тут лише відображення й масштабування порцій. */
(() => {
  const $ = (id) => document.getElementById(id);
  const D = JSON.parse($("book-data").textContent || "[]");
  const CV = JSON.parse($("conv-data").textContent || "{}");
  const H = window.HOME || {};
  const byKey = Object.fromEntries(D.map((r, i) => [r.key, i]));
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const low = (s) => String(s || "").toLowerCase();

  // ── масштабування кількостей ──
  const FR = { "½": 0.5, "¼": 0.25, "¾": 0.75, "⅓": 1 / 3, "⅔": 2 / 3 };
  const fmt = (v) => { const r = v >= 100 ? Math.round(v / 10) * 10 : v >= 10 ? Math.round(v) : Math.round(v * 10) / 10; return Number.isInteger(r) ? String(r) : String(r).replace(".", ","); };
  // кухонні міри (ложки, штуки, зубчики, склянки) — до ¼, а не «0,7 ст. л.»
  const KU = /^\s*(ст|ч\.|ч |шт|зубч|склян|банк|пуч|скиб|голов|гілоч|лист|пакет|упак|жмен|cup|tbsp|tsp|pcs|clove|c\. à|cuill|gousse|pièce|cucchia|spicch|pz|EL|TL|Stk|Zehe|Tasse|tazz|verre)/i;
  const kfrac = (x) => { const step = x < 3 ? 0.25 : x < 10 ? 0.5 : 1; const r = Math.max(0.25, Math.round(x / step) * step);
    const w = Math.floor(r), f = Math.round((r - w) * 100) / 100, g = { 0.25: "¼", 0.5: "½", 0.75: "¾" }[f] || "";
    return f ? (w ? `${w} ${g}` : g) : String(w); };
  const scale = (q, k) => {
    if (!q || k === 1) return q;
    const m = q.match(/^(\d+)?\s*([½¼¾⅓⅔])|^(\d+(?:[.,]\d+)?)/); if (!m) return q;
    const v = (m[3] ? parseFloat(m[3].replace(",", ".")) : (+(m[1] || 0) + FR[m[2]])) * k;
    const rest = q.slice(m[0].length).replace(/\((\d+(?:[.,]\d+)?)\s*(г|мл|g|ml)\)/, (_, n, u) => `(${fmt(parseFloat(n.replace(',', '.')) * k)} ${u})`);
    if (/^\s*(кг|kg)/.test(rest) && v < 1) return fmt(Math.round(v * 1000 / 10) * 10) + rest.replace(/^\s*(кг|kg)/, (u) => /kg/.test(u) ? " g" : " г");
    return (KU.test(rest) ? kfrac(v) : fmt(v)) + rest;
  };

  // ── фільтри ──
  const st = { q: "", cat: "", time: "", who: "", mood: "", cur: null, n: 4 };
  const MOOD = {
    light: (r) => r.cols.includes(T("Легке")),
    hearty: (r) => r.cat !== T("Десерт") && ((r.kcal && r.kcal.kcal >= 450) || [T("Родинне"), T("Святкове"), T("Вечеря")].includes(r.cat)),
    fest: (r) => r.cols.includes(T("Родинне свято")) || r.cols.includes(T("Вечеря при свічках")),
    sweet: (r) => r.cat === T("Десерт"),
  };
  const visible = () => D.map((r, i) => i).filter((i) => {
    const r = D[i];
    if (st.cat && r.cat !== st.cat) return false;
    if (st.time === "20" && r.mins > 20) return false;
    if (st.time === "45" && r.mins > 45) return false;
    if (st.mood && !MOOD[st.mood](r)) return false;
    if (st.q) {
      const hay = low(r.name + " " + r.desc + " " + r.amounts.map((a) => a[0]).join(" "));
      if (!st.q.split(/\s+/).every((w) => hay.includes(w.slice(0, Math.max(3, w.length - 2))))) return false;
    }
    return true;
  });
  const whoServings = (r) => st.who === "1" ? 1 : st.who === "2" ? 2 : st.who === "fam" ? Math.max(2, (H.familyN || 0) + 1, H.familyN ? 0 : 4) : r.servings;

  function drawList() {
    const v = visible(), box = $("hl-rows");
    box.textContent = "";
    $("hl-n").textContent = T("{0} з {1} рецептів", v.length, D.length);
    v.forEach((i) => {
      const r = D[i], b = el("button", "hl-row");
      b.type = "button"; b.dataset.k = r.key;
      if (i === st.cur) b.setAttribute("aria-current", "true");
      if (r.img) { const im = el("img", "thumb"); im.src = `/static/img/${r.img}`; im.alt = ""; im.loading = "lazy"; b.append(im); }
      else b.append(el("span", "thumb mono", r.name[0]));
      const t = el("span", "hl-t"); t.append(el("b", null, r.name));
      const m = el("span", "hl-m", `${r.cat} · ${r.time}`);
      if (r.own) m.append(el("em", "mine", T("мій")));
      if (r.conflicts && r.conflicts.length) m.append(el("em", "mine warnx", "⚠"));
      t.append(m); b.append(t);
      b.addEventListener("click", () => { select(i); if (innerWidth < 1100) $("hrec").scrollIntoView({ behavior: "smooth", block: "start" }); });
      box.append(b);
    });
    if (!v.length) box.append(el("p", "muted small", T("Нічого не знайдено. Спробуйте інший продукт або зніміть фільтр.")));
  }

  function drawIng() {
    const r = D[st.cur], k = st.n / (r.servings || 4), ul = $("hr-ing");
    ul.textContent = "";
    r.amounts.forEach(([name, q], j) => {
      const li = el("li"); li.append(el("span", "n", name), el("span", "dots"), el("span", "q", scale(q, k) || "—"));
      const subs = r.subs[j];
      if (subs && subs.length) {
        const t = el("button", "sub-t", T("немає? чим замінити")); t.type = "button";
        const box = el("div", "sub-box"); box.hidden = true;
        subs.forEach((x) => { const p = el("p"); p.append(el("b", null, x["замінник"]), document.createTextNode(" — " + T("{0}. Підходить: {1}.", x["пропорція"], x["підходить"]) + (x["вплив"] && x["вплив"] !== "—" ? " " + T("Нюанс: {0}.", x["вплив"]) : ""))); box.append(p); });
        t.addEventListener("click", () => { box.hidden = !box.hidden; t.classList.toggle("on", !box.hidden); });
        li.classList.add("has-sub"); li.append(t, box);
      }
      ul.append(li);
    });
    $("hr-n").textContent = st.n;
    $("hr-shop-n").value = st.n;
  }

  // кнопка «В улюблені» змінилася без перезавантаження — оновлюємо й дані страви
  document.addEventListener("cb:fav", (e) => { const i = byKey[e.detail.key]; if (i != null) D[i].fav = e.detail.fav; });

  function select(i) {
    if (i == null || !D[i]) return;
    const r = D[i]; st.cur = i; st.n = whoServings(r);
    $("hr-ph").style.backgroundImage = r.img ? `url('/static/img/${r.img}')` : "none";
    $("hr-ph").classList.toggle("noimg", !r.img);
    // «живе фото»: коротке беззвучне відео страви, якщо воно є
    let vid = $("hr-ph").querySelector("video");
    if (r.video) {
      if (!vid) { vid = document.createElement("video"); vid.className = "ph-video"; vid.muted = true; vid.loop = true;
        vid.autoplay = true; vid.playsInline = true; vid.setAttribute("aria-hidden", "true"); $("hr-ph").append(vid); }
      if (vid.getAttribute("src") !== r.video) { vid.src = r.video; vid.poster = r.img ? `/static/img/${r.img}` : ""; vid.play().catch(() => {}); }
    } else if (vid) vid.remove();
    $("hr-cat").textContent = r.cat; $("hr-name").textContent = r.name; $("hr-desc").textContent = r.desc;
    $("hr-time").textContent = r.time;
    const safe = $("hr-safe"); safe.className = "small";
    if (r.conflicts && r.conflicts.length) { safe.textContent = T("⚠ Не для всіх:") + " " + r.conflicts.join("; "); safe.classList.add("famalert"); }
    else if (H.familyN) { safe.textContent = T("✓ Безпечно для всієї вашої родини"); safe.classList.add("famok"); }
    else safe.textContent = "";
    drawIng();
    const kb = $("hr-kbzv"); kb.textContent = "";
    if (r.kcal) {
      [[r.kcal.kcal, T("ккал")], [r.kcal.p, T("г білків")], [r.kcal.f, T("г жирів")], [r.kcal.c, T("г вуглеводів")]].forEach(([v, l]) => { const s = el("span"); s.append(el("b", null, v), document.createTextNode(" " + l)); kb.append(s); });
      kb.append(el("small", null, T("на порцію · оцінка за таблицею продуктів")));
    }
    if (r.allergens.length) kb.append(el("small", null, T("Алергени:") + " " + r.allergens.join(", ")));
    const ol = $("hr-steps"); ol.textContent = ""; r.steps.forEach((t) => ol.append(el("li", null, t)));
    const dr = $("hr-drinks"); dr.textContent = "";
    if (r.drinks.length) { dr.append(el("h3", null, T("До страви пасує"))); const w = el("div", "hr-tags"); r.drinks.forEach((d) => w.append(el("span", "hr-tag", d))); dr.append(w); }
    const tb = $("hr-table"); tb.textContent = "";
    if (r.table) {
      tb.append(el("h3", null, T("Як накрити стіл") + " · " + r.table.style));
      [[T("Скатертина"), "скатертина"], [T("Посуд"), "посуд"], [T("Келихи"), "келихи"], [T("Декор"), "декор"]].forEach(([l, k]) => { const p = el("p", "small"); p.append(el("b", null, l + ": "), document.createTextNode(r.table[k])); tb.append(p); });
      tb.append(el("p", "small muted", "💡 " + r.table["порада"]));
    }
    $("hr-shop").action = `/recipes/${r.key}/shop`; $("hr-shop-back").value = `/chat?added=1#${r.key}`;
    $("hr-fav").action = `/recipes/${r.key}/favorite`; $("hr-fav-back").value = `/chat#${r.key}`;
    $("hr-fav-b").textContent = r.fav ? T("♥ В улюблених") : T("♡ В улюблені");
    $("hr-open").href = $("hr-name").href = `/recipes/${r.key}?servings=${st.n}`;
    document.querySelectorAll(".hl-row").forEach((b) => b.toggleAttribute("aria-current", b.dataset.k === r.key));
    if (location.hash !== "#" + r.key) history.replaceState(null, "", "#" + r.key);
    rememberDish(r.key);
  }

  // Обрана страва зберігається в кабінеті: після повторного входу головна відкриється на ній.
  let dishTimer = null, lastSaved = H.firstKey;
  function rememberDish(key) {
    if (!window.CSRF || key === lastSaved) return;
    clearTimeout(dishTimer);
    dishTimer = setTimeout(() => {
      lastSaved = key;
      fetch("/prefs", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": window.CSRF },
        body: JSON.stringify({ dish: key }) }).catch(() => {});
    }, 800);
  }

  document.querySelectorAll("#hrec .sc-step").forEach((b) => b.addEventListener("click", () => {
    st.n = Math.max(1, Math.min(40, st.n + +b.dataset.d)); drawIng(); $("hr-open").href = $("hr-name").href = `/recipes/${D[st.cur].key}?servings=${st.n}`;
  }));
  $("hl-q").addEventListener("input", (e) => { st.q = low(e.target.value.trim()); drawList(); });
  document.querySelectorAll("#hl-cats .pill").forEach((b) => b.addEventListener("click", () => {
    document.querySelectorAll("#hl-cats .pill").forEach((x) => x.classList.toggle("on", x === b));
    st.cat = b.dataset.cat; drawList();
  }));
  document.querySelectorAll("#pickbox .pk").forEach((b) => b.addEventListener("click", () => {
    const g = b.closest(".pk-g").dataset.g, on = b.classList.contains("on");
    b.closest(".pk-g").querySelectorAll(".pk").forEach((x) => x.classList.remove("on"));
    if (!on) b.classList.add("on");
    st[g] = on ? "" : b.dataset.f;
    if (g === "time" && st.time === "any") st.time = "";
    drawList();
    if (g === "who" && st.cur != null) { st.n = whoServings(D[st.cur]); drawIng(); }
    else { const v = visible(); if (v.length && !v.includes(st.cur)) select(v[0]); }
  }));
  $("pk-go").addEventListener("click", () => {
    const input = $("input"), form = $("chatform");
    const parts = [...document.querySelectorAll("#pickbox .pk.on")].map((b) => b.dataset.v);
    const q = T("Що приготувати {0}? Запропонуй 3 страви з бази.", parts.length ? parts.join(", ") : (H.moment || ""));
    if (input && !input.disabled) { input.value = q; form.requestSubmit(); }
    else if (input) { input.value = q; }
    $("chatform").scrollIntoView({ behavior: "smooth", block: "center" });
  });
  document.addEventListener("click", (e) => {
    const a = e.target.closest("[data-open]"); if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1) return;
    const i = byKey[a.dataset.open]; if (i === undefined) return;
    e.preventDefault(); select(i); $("hrec").scrollIntoView({ behavior: "smooth", block: "start" });
  });
  window.addEventListener("hashchange", () => { const i = byKey[location.hash.slice(1)]; if (i !== undefined && i !== st.cur) select(i); });

  // ── перерахунок мір (ті самі таблиці, що й у інструменті convert_units) ──
  const VU = ["склянка", "cup", "ст. л.", "ч. л.", "мл", "л", "fl oz"], MU = ["г", "кг", "oz", "lb"], TU = ["°F", "°C"];
  const fill = (sel, items, val) => { sel.textContent = ""; items.forEach((u) => { const o = el("option", null, T(u)); o.value = u; sel.append(o); }); if (val) sel.value = val; };
  fill($("cv-f"), [...VU, ...MU, ...TU], "склянка");
  fill($("cv-i"), ["— продукт —", ...Object.keys(CV.dens || {})].map((u) => u), "борошно");
  fill($("cv-t"), [...MU, ...VU, ...TU], "г");
  function conv() {
    const a = parseFloat($("cv-a").value), f = $("cv-f").value, t = $("cv-t").value, ing = $("cv-i").value, out = $("cv-r");
    if (!(a >= 0)) { out.textContent = ""; return; }
    let res = null, unit = t;
    if (f === "°F" && t === "°C") res = Math.round((a - 32) * 5 / 9);
    else if (f === "°C" && t === "°F") res = Math.round(a * 9 / 5 + 32);
    else if (TU.includes(f) || TU.includes(t)) { out.textContent = f === t ? `${a} ${t}` : T("Температуру переводимо лише між °F і °C."); return; }
    else {
      const fv = CV.vol[f], tv = CV.vol[t], fm = CV.mass[f], tm = CV.mass[t], d = CV.dens[ing];
      if (fv && tv) res = a * fv / tv;
      else if (fm && tm) res = a * fm / tm;
      else if (!d) { out.textContent = T("Оберіть продукт — без нього об'єм у вагу точно не перевести."); return; }
      else res = fv ? a * fv * d / tm : a * fm / d / tv;
    }
    const lbl = d0 => (CV.dens[ing] && !(CV.vol[f] && CV.vol[t]) && !(CV.mass[f] && CV.mass[t]) && !TU.includes(f)) ? ` (${T(ing)})` : "";
    const r1 = Math.abs(res) >= 10 ? Math.round(res) : Math.round(res * 10) / 10;
    const fu = f === "склянка" ? T(a % 1 ? "склянки" : (a % 10 === 1 && a % 100 !== 11) ? "склянка"
      : ([2, 3, 4].includes(a % 10) && ![12, 13, 14].includes(a % 100)) ? "склянки" : "склянок") : T(f);
    out.textContent = `${fmt(a)} ${fu}${lbl()} ≈ ${String(r1).replace('.', ',')} ${T(unit)}`;
  }
  ["cv-a", "cv-f", "cv-i", "cv-t"].forEach((id) => $(id).addEventListener("input", conv));
  conv();

  // ── кулінарні поради ──
  const TIPS = JSON.parse(($("tips-data") || {}).textContent || "[]");
  let ti = (H.tipStart || 0) % (TIPS.length || 1);
  const drawTip = () => { if (!TIPS.length) return; $("ht-t").textContent = TIPS[ti].t; $("ht-x").textContent = TIPS[ti].x; $("ht-i").textContent = `${ti + 1} / ${TIPS.length}`; };
  if ($("ht-next")) {
    $("ht-next").addEventListener("click", () => { ti = (ti + 1) % TIPS.length; drawTip(); });
    $("ht-prev").addEventListener("click", () => { ti = (ti - 1 + TIPS.length) % TIPS.length; drawTip(); });
    drawTip();
  }
  document.querySelectorAll(".ht-season [data-q]").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault(); const q = $("hl-q"); q.value = a.dataset.q; st.q = low(a.dataset.q); drawList();
    const v = visible(); if (v.length) select(v[0]); q.scrollIntoView({ behavior: "smooth", block: "center" });
  }));

  // ── нижня панель на телефоні: плавний перехід до розділу, без зміни #рецепта в адресі ──
  document.querySelectorAll(".mtabs a[data-t]").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault(); const t = $(a.dataset.t); if (t) t.scrollIntoView({ behavior: "smooth", block: "start" });
    if (a.dataset.t === "m-chat") setTimeout(() => { const i = $("input"); if (i && !i.disabled) i.focus({ preventScroll: true }); }, 400);
  }));
  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver((es) => es.forEach((en) => { if (en.isIntersecting)
      document.querySelectorAll(".mtabs a").forEach((a) => a.classList.toggle("on", a.dataset.t === en.target.id)); }), { rootMargin: "-45% 0px -50% 0px" });
    ["m-list", "hrec", "m-chat", "m-conv"].forEach((id) => $(id) && io.observe($(id)));
  }

  // ── старт ──
  drawList();
  const h = byKey[location.hash.slice(1)];
  select(h !== undefined ? h : (byKey[H.firstKey] !== undefined ? byKey[H.firstKey] : visible()[0]));
})();
