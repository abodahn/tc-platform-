/* ============================================================
   TC Platform — front-end controller
   i18n (EN/AR/TR + RTL), theme, sidebar, notifications, search
   ============================================================ */
(function () {
  "use strict";

  const LS = {
    lang: "tc_lang",
    theme: "tc_theme",
    collapsed: "tc_sidebar_collapsed",
    sections: "tc_collapsed_sections",
    navOpen: "tc_nav_open",
  };
  const RTL = new Set(["ar"]);
  let DICT = {};
  // Set once the user has typed into any form, so switching language never
  // reloads away unsaved input (see setLanguage).
  let formDirty = false;
  const cfg = window.TC_CFG || {};
  const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  let STATIC = cfg.staticBase || "static";
  if (!STATIC.startsWith("/")) STATIC = "/" + STATIC;
  STATIC = STATIC.replace(/\/+$/, "");   // -> "/static" (absolute, no trailing slash)

  /* ---------------- i18n ---------------- */
  function t(key) { return (DICT && DICT[key]) || key; }

  async function loadDict(lang) {
    try {
      const v = (cfg.i18nV || {})[lang];
      const res = v
        ? await fetch(`${STATIC}/i18n/${lang}.json?v=${encodeURIComponent(v)}`)
        : await fetch(`${STATIC}/i18n/${lang}.json`, { cache: "no-cache" });
      DICT = await res.json();
    } catch (e) { DICT = {}; }
  }

  function humanizeSlug(s) {
    return s.replace(/_/g, " ").replace(/\b\w/g, c => c.toUpperCase());
  }

  function applyI18n() {
    document.querySelectorAll("[data-i18n]").forEach(el => {
      const k = el.getAttribute("data-i18n");
      let val = t(k);
      // graceful fallback for enum labels (mx.<value>) with no translation
      if (val === k && k.indexOf("mx.") === 0) val = humanizeSlug(k.slice(3));
      // An untranslated key (dictionary not loaded yet, or missing) keeps the server's fallback text
      if (val && val !== k) el.textContent = val;
    });
    document.querySelectorAll("[data-i18n-ph]").forEach(el => {
      const k = el.getAttribute("data-i18n-ph");
      const val = t(k);
      if (val) el.setAttribute("placeholder", val);
    });
    document.querySelectorAll("[data-i18n-title]").forEach(el => {
      const v = t(el.getAttribute("data-i18n-title"));
      el.setAttribute("title", v);
      if (el.classList.contains("nav-item")) el.setAttribute("data-tip", v);
    });
    // Dynamic DB content: <el data-loc-en data-loc-ar data-loc-tr>
    const lang = localStorage.getItem(LS.lang) || "en";
    document.querySelectorAll("[data-loc-en]").forEach(el => {
      const v = el.getAttribute("data-loc-" + lang) || el.getAttribute("data-loc-en");
      if (v) el.textContent = v;
    });
    // Figures: the thousands separator is a locale, not a constant (12,000 /
    // 12.000 / 12٬000). Latin digits in Arabic so one page is not half
    // Arabic-Indic — every other figure on the page is rendered server-side.
    const numLocale = lang === "ar" ? "ar-u-nu-latn" : lang;
    document.querySelectorAll("[data-num]").forEach(el => {
      const n = Number(el.dataset.num);
      if (!isNaN(n)) el.textContent = n.toLocaleString(numLocale);
    });
    // Searchable dropdowns copied their option text when built; show the translated text now
    if (window.tcCombobox && window.tcCombobox.resync) window.tcCombobox.resync();
  }

  async function setLanguage(lang, persist = true) {
    lang = ["en", "ar", "tr"].includes(lang) ? lang : "en";
    localStorage.setItem(LS.lang, lang);
    document.documentElement.lang = lang;
    document.documentElement.dir = RTL.has(lang) ? "rtl" : "ltr";
    await loadDict(lang);
    applyI18n();
    document.dispatchEvent(new CustomEvent("tc:i18n"));   // JS-drawn text can redraw in the new language
    document.querySelectorAll("[data-lang-btn]").forEach(b =>
      b.classList.toggle("on", b.getAttribute("data-lang-btn") === lang));
    if (persist && cfg.authed) {
      // Pages also render text SERVER-side in the reader's language (DB prose and
      // resolved stage/role/status labels — e.g. the Workflow & Governance pages).
      // The client-side swap above cannot touch that text, so persist the choice
      // and reload; without the reload the page is left half-translated.
      // Skipped while a form is dirty — never trade someone's typing for a redraw.
      const ok = await savePrefs({ lang });
      if (ok && !formDirty) location.reload();
    }
  }

  /* ---------------- Theme ---------------- */
  function effectiveTheme(theme) {
    if (theme === "auto") {
      return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }
    return theme;
  }
  function setTheme(theme, persist = true) {
    theme = ["light", "dark", "auto"].includes(theme) ? theme : "light";
    localStorage.setItem(LS.theme, theme);
    document.documentElement.setAttribute("data-theme", effectiveTheme(theme));
    document.querySelectorAll("[data-theme-btn]").forEach(b =>
      b.classList.toggle("on", b.getAttribute("data-theme-btn") === theme));
    if (persist && cfg.authed) savePrefs({ theme });
  }

  function savePrefs(payload) {
    // Returns true only when the server actually stored the preference, so a
    // caller can decide whether it is safe to act on it (see setLanguage).
    return fetch("/prefs", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
      body: JSON.stringify(payload),
    }).then(r => r.ok).catch(() => false);
  }

  // Add a hidden _csrf field to every form (covers all POST forms uniformly).
  function injectCsrfIntoForms() {
    document.querySelectorAll("form").forEach(form => {
      const method = (form.getAttribute("method") || "get").toLowerCase();
      if (method === "get") return;
      if (form.querySelector('input[name="_csrf"]')) return;
      const input = document.createElement("input");
      input.type = "hidden"; input.name = "_csrf"; input.value = CSRF;
      form.appendChild(input);
    });
  }

  /* ---------------- Sidebar ---------------- */
  function initSidebar() {
    const app = document.querySelector(".app");
    if (!app) return;

    // Restore rail (collapsed) state
    if (localStorage.getItem(LS.collapsed) === "1") app.classList.add("collapsed");

    // Off-canvas drawer below 1024px (must match the drawer media query in app.css).
    const drawerMQ = window.matchMedia("(max-width: 1023.98px)");
    const sidebar = document.querySelector(".sidebar");
    const topToggle = document.getElementById("sidebarToggle");
    function setDrawer(open, focusBack) {
      app.classList.toggle("mobile-open", open);
      document.documentElement.classList.toggle("drawer-open", open);
      if (topToggle) topToggle.setAttribute("aria-expanded", open ? "true" : "false");
      // A closed off-canvas drawer must not take Tab focus or be read out.
      if (sidebar) sidebar.inert = drawerMQ.matches && !open;
      if (open && sidebar) {
        const first = sidebar.querySelector(".nav-item.active") || sidebar.querySelector(".brand");
        if (first) first.focus({ preventScroll: true });
      } else if (focusBack && topToggle) topToggle.focus();
    }
    if (topToggle) topToggle.setAttribute("aria-expanded", "false");
    setDrawer(false);
    drawerMQ.addEventListener("change", () => setDrawer(false));
    document.addEventListener("keydown", e => {
      if (e.key === "Escape" && app.classList.contains("mobile-open")) setDrawer(false, true);
    });

    function toggleRail() {
      if (drawerMQ.matches) {
        setDrawer(!app.classList.contains("mobile-open"), true);
      } else {
        app.classList.toggle("collapsed");
        localStorage.setItem(LS.collapsed, app.classList.contains("collapsed") ? "1" : "0");
      }
    }
    const railToggle = document.getElementById("railToggle");
    if (topToggle) topToggle.addEventListener("click", toggleRail);
    if (railToggle) railToggle.addEventListener("click", toggleRail);

    // On mobile, close the drawer when tapping the backdrop or a nav link
    document.addEventListener("click", function (e) {
      if (!drawerMQ.matches || !app.classList.contains("mobile-open")) return;
      if (e.target.closest("#sidebarToggle, #railToggle")) return;
      if (!e.target.closest(".sidebar") || e.target.closest(".nav-item")) setDrawer(false);
    });

    // Sections render collapsed by default (server-side) except the one holding the
    // current page. Re-open any the user explicitly expanded before, and persist that set.
    // Open-by-exception keeps a 10-section / 60-item nav scannable instead of a wall.
    // ONE section open at a time. Opening a second one used to leave the first
    // open too, so the list grew, the page content jumped, and every click felt
    // like the sidebar was rearranging itself. An accordion keeps the nav a
    // fixed, scannable height whatever you click.
    const nav = document.querySelector(".nav");
    const sections = Array.from(document.querySelectorAll(".nav-section[data-section]"));

    let opened = [];
    try { opened = JSON.parse(localStorage.getItem(LS.navOpen) || "[]"); } catch (e) {}
    // Tolerate the old array format: the last entry is the most recent choice.
    const remembered = Array.isArray(opened) ? opened[opened.length - 1] : opened;

    function openOnly(key) {
      sections.forEach(sec => {
        sec.classList.toggle("sec-collapsed", sec.getAttribute("data-section") !== key);
      });
      localStorage.setItem(LS.navOpen, JSON.stringify(key ? [key] : []));
    }

    // The section holding the current page wins over anything remembered —
    // landing on a page whose section is shut is disorienting.
    const activeSec = sections.find(s => s.querySelector(".nav-item.active"));
    const initial = activeSec ? activeSec.getAttribute("data-section")
                              : (remembered || null);
    sections.forEach(sec => {
      sec.classList.toggle("sec-collapsed", sec.getAttribute("data-section") !== initial);
      const label = sec.querySelector("[data-sec-toggle]");
      if (label) label.addEventListener("click", () => {
        if (app.classList.contains("collapsed")) return; // ignore in rail mode
        const key = sec.getAttribute("data-section");
        const wasOpen = !sec.classList.contains("sec-collapsed");
        openOnly(wasOpen ? null : key);   // clicking the open one shuts it
      });
    });

    // The state above was applied while .nav still carries .nav-booting, which
    // disables the collapse transition. Releasing it on the NEXT frame means the
    // first paint is already correct — no section animating open on every page
    // load, which is the flicker — while user clicks stay animated.
    if (nav) requestAnimationFrame(() => requestAnimationFrame(
      () => nav.classList.remove("nav-booting")));

    // Keep the ACTIVE item visible after a full-page navigation. Without this the
    // sidebar re-renders scrolled to the top, hiding the current item when it's
    // in a lower section (e.g. Admin). Center it in the nav viewport instead.
    const navEl = document.querySelector(".nav");
    const activeItem = document.querySelector(".nav-item.active");
    if (navEl && activeItem) {
      const ar = activeItem.getBoundingClientRect();
      const nr = navEl.getBoundingClientRect();
      const target = navEl.scrollTop + (ar.top - nr.top) - (navEl.clientHeight - activeItem.clientHeight) / 2;
      navEl.scrollTop = Math.max(0, target);
    }

    // (tapping a nav link closes the drawer: handled by the document click above)
  }

  /* ---------------- Popovers (menu / notifications) ---------------- */
  function initPopovers() {
    const toggles = [
      ["userBtn", "userMenu"],
      ["notifBtn", "notifPanel"],
    ];
    toggles.forEach(([btnId, panelId]) => {
      const btn = document.getElementById(btnId);
      const panel = document.getElementById(panelId);
      if (!btn || !panel) return;
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        document.querySelectorAll(".menu.open,.panel-pop.open").forEach(p => {
          if (p !== panel) p.classList.remove("open");
        });
        panel.classList.toggle("open");
      });
    });
    document.addEventListener("click", () =>
      document.querySelectorAll(".menu.open,.panel-pop.open").forEach(p => p.classList.remove("open")));
    document.querySelectorAll(".menu,.panel-pop").forEach(p =>
      p.addEventListener("click", e => e.stopPropagation()));

    const markRead = document.getElementById("markRead");
    if (markRead) markRead.addEventListener("click", () => {
      fetch("/notifications/read", { method: "POST", headers: { "X-CSRF-Token": CSRF } }).then(() => {
        document.querySelectorAll("#notifBtn .badge-count, #notifBtn .badge-dot").forEach(e => e.remove());
        document.querySelectorAll("#notifPanel .notif").forEach(n => { n.classList.add("is-read"); const d = n.querySelector(".ndot"); if (d) d.remove(); });
        toast(t("top.mark_read"), "success");
      });
    });

    // Click a single notification -> mark just it read, then open its module.
    document.querySelectorAll("#notifPanel .notif[data-nid]").forEach(a => {
      a.addEventListener("click", (e) => {
        const nid = a.getAttribute("data-nid");
        const href = a.getAttribute("href");
        e.preventDefault();
        let navigated = false;
        const go = () => { if (!navigated) { navigated = true; window.location.href = href; } };
        fetch("/notifications/read", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
          body: JSON.stringify({ id: nid })
        }).then(go, go);
        setTimeout(go, 1200); // fallback so navigation never gets stuck on a slow/failed request
      });
    });
  }

  /* ---------------- Keyboard shortcuts ---------------- */
  function initKeyboard() {
    document.addEventListener("keydown", (e) => {
      const tag = (e.target.tagName || "").toLowerCase();
      const typing = tag === "input" || tag === "textarea" || tag === "select" || e.target.isContentEditable;
      if (e.key === "/" && !typing) {
        const s = document.getElementById("globalSearch");
        if (s) { e.preventDefault(); s.focus(); }
      } else if (e.key === "Escape") {
        document.querySelectorAll(".menu.open,.panel-pop.open").forEach(p => p.classList.remove("open"));
        const box = document.getElementById("searchResults");
        if (box) box.style.display = "none";
      }
    });
  }

  /* ---------------- Global search ---------------- */
  function initSearch() {
    const input = document.getElementById("globalSearch");
    const box = document.getElementById("searchResults");
    if (!input || !box) return;
    let timer = null;
    input.addEventListener("input", () => {
      clearTimeout(timer);
      const q = input.value.trim();
      if (!q) { box.style.display = "none"; return; }
      timer = setTimeout(async () => {
        try {
          const res = await fetch(`/search?q=${encodeURIComponent(q)}`);
          const data = await res.json();
          if (!data.results.length) {
            box.innerHTML = `<a><small>${t("common.no_results")}</small></a>`;
          } else {
            // names are user text (PR titles, chat names): escape before innerHTML
            const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";");
            box.innerHTML = data.results.map(r =>
              `<a href="${esc(r.url)}"><b>${esc(r.name)}</b><br><small>${esc(r.sub)}</small></a>`
            ).join("");
          }
          box.style.display = "block";
        } catch (e) { box.style.display = "none"; }
      }, 200);
    });
    input.addEventListener("blur", () => setTimeout(() => box.style.display = "none", 180));

    // Phones: the search field folds behind an icon; the icon opens it as a row.
    const bar = input.closest(".topbar");
    const opener = document.getElementById("searchToggle");
    if (bar && opener) {
      const setOpen = (open) => {
        bar.classList.toggle("search-open", open);
        opener.setAttribute("aria-expanded", open ? "true" : "false");
        if (open) input.focus();
      };
      opener.addEventListener("click", () => setOpen(!bar.classList.contains("search-open")));
      input.addEventListener("keydown", e => { if (e.key === "Escape") { setOpen(false); opener.focus(); } });
      input.addEventListener("blur", () => setTimeout(() => {
        if (!input.value.trim() && document.activeElement !== input) setOpen(false);
      }, 200));
    }
  }

  /* ---------------- Wide tables ----------------
     Every table scrolls inside its own box instead of pushing the page sideways.
     A table without a scrolling parent gets a .tbl-scroll wrapper; the box fades
     the edge that has more columns behind it, so the scroll is discoverable.
     Overflow is only switched on while the table is actually wider than its box,
     so narrow tables keep their sticky header. */
  function initTables() {
    const boxes = [];
    document.querySelectorAll(".content table").forEach(tbl => {
      if (tbl.closest(".tbl-scroll")) return;
      const parent = tbl.parentElement;
      const ox = getComputedStyle(parent).overflowX;
      let box = parent;
      if (ox !== "auto" && ox !== "scroll") {
        box = document.createElement("div");
        box.className = "tbl-scroll";
        parent.insertBefore(box, tbl);
        box.appendChild(tbl);
      }
      box.classList.add("tbl-hint");
      boxes.push([box, tbl]);
      box.addEventListener("scroll", () => hint(box), { passive: true });
    });
    function hint(box) {
      // scrollLeft is 0..-max in RTL (Chromium, Firefox, Safari all agree now).
      const max = box.scrollWidth - box.clientWidth;
      const pos = Math.abs(box.scrollLeft);
      box.classList.toggle("more-end", max > 1 && pos < max - 1);
      box.classList.toggle("more-start", max > 1 && pos > 1);
      // swipe cue (chevron, CSS) sits just before the box; added the first time it is needed
      if (max > 1 && !(box.previousElementSibling || {}).classList?.contains("tbl-cue")) {
        const cue = document.createElement("div");
        cue.className = "tbl-cue"; cue.setAttribute("aria-hidden", "true");
        box.parentNode.insertBefore(cue, box);
      }
    }
    function measure() {
      boxes.forEach(([box, tbl]) => {
        if (box.classList.contains("tbl-scroll"))
          box.classList.toggle("is-wide", tbl.offsetWidth > box.clientWidth + 1);
        hint(box);
      });
    }
    measure();
    if (window.ResizeObserver) {
      const ro = new ResizeObserver(() => requestAnimationFrame(measure));
      boxes.forEach(([box, tbl]) => { ro.observe(box); ro.observe(tbl); });
    } else window.addEventListener("resize", measure);
  }

  /* ---------------- Latin data on Arabic pages ----------------
     Codes and dates that start with digits ("00-ACC-0001", "2026-08-06 16:42") are
     reordered by the bidi algorithm inside an RTL line, so a storekeeper reads the
     wrong code. A box whose whole text is Latin is laid out LTR (still aligned to the
     start); inside Arabic text, each code / date token is isolated as LTR.
     Translated strings (data-i18n etc.) are left alone. */
  function isolateLatin() {
    if (document.documentElement.dir !== "rtl") return;
    const root = document.querySelector(".content");
    if (!root) return;
    const RTL_CH = /[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]/, LATIN = /[A-Za-z0-9]/, MIXED = /[^A-Za-z\s]/;
    const TOKEN = /\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?(?: CLT)?|(?:[A-Za-z0-9]+(?:[-\/.:#][A-Za-z0-9]+)+|\d+)[+%]?/g;
    const SKIP = "script,style,textarea,select,option,svg,bdi,[contenteditable],[data-i18n],[data-loc-en],[data-num],[data-count],[data-own-dir]";
    const boxOf = el => {
      while (el !== root && getComputedStyle(el).display === "inline") el = el.parentElement;
      return el;
    };
    const ltrBox = new Map();   // box -> false, or the text-align it keeps once LTR
    const ops = [];             // DOM writes, run after every read
    const bdi = (n, v) => {     // isolate text node n, which holds exactly v
      const b = document.createElement("bdi");
      b.dir = "ltr";
      // one token (a code) or a date-time never breaks; anything longer wraps as usual
      b.className = v.length <= 32 && /^(\S+|\d{4}-\d\d-\d\d \d\d:\d\d(:\d\d)?( CLT)?)$/.test(v) ? "ltr-run nw" : "ltr-run";
      n.parentNode.insertBefore(b, n); b.appendChild(n);
    };
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const hits = [];
    for (let n; (n = w.nextNode());) {
      const v = n.nodeValue;
      if (LATIN.test(v) && MIXED.test(v) && !/^\s*[\d.,]+\s*$/.test(v) && !n.parentElement.closest(SKIP)) hits.push(n);
    }
    hits.forEach(n => {
      const v = n.nodeValue;
      if (!RTL_CH.test(v)) {
        const box = boxOf(n.parentElement);
        if (!ltrBox.has(box)) {
          const d = getComputedStyle(box);
          const ok = box !== root && !RTL_CH.test(box.textContent) && !box.querySelector(SKIP) &&
            /^(block|table-cell|list-item|inline-block)$/.test(d.display);
          // keep the alignment it had in RTL; applied after the loop so reads never wait on writes
          ltrBox.set(box, ok && (d.textAlign === "start" ? "right" : d.textAlign === "end" ? "left" : ""));
        }
        if (ltrBox.get(box) !== false) return;
        // Latin text next to Arabic: isolate it; separators and spaces at either end stay outside
        const m = v.match(/^([\s\u00b7\u2022\u2013\u2014:,;|\/-]*)([\s\S]*?)([\s\u00b7\u2022\u2013\u2014:,;|\/-]*)$/);
        if (!MIXED.test(m[2]) || /^[\d.,]+$/.test(m[2])) return;
        ops.push(() => {
          let t = n;
          if (m[1]) t = t.splitText(m[1].length);
          if (m[3]) t.splitText(m[2].length);
          bdi(t, m[2]);
        });
        return;
      }
      // Arabic text with codes / dates in it: isolate each token
      const toks = [...v.matchAll(TOKEN)].filter(x => /\d/.test(x[0]) && /[^A-Za-z0-9]/.test(x[0]));
      if (toks.length) ops.push(() => {
        for (let i = toks.length - 1; i >= 0; i--) {
          const t = n.splitText(toks[i].index);
          t.splitText(toks[i][0].length);
          bdi(t, toks[i][0]);
        }
      });
    });
    ops.forEach(f => f());
    ltrBox.forEach((align, box) => {
      if (align === false) return;
      if (align) box.style.textAlign = align;
      box.dir = "ltr";
    });
    // A native select showing a Latin value ("ACC-LBL-MAIN — Main woven label") clips
    // the START of it in an RTL box, so the item code is lost: show it LTR.
    const fit = s => {
      const o = s.options[s.selectedIndex], v = o ? o.text : "";
      s.dir = !RTL_CH.test(v) && LATIN.test(v) && MIXED.test(v) ? "ltr" : "";
    };
    root.querySelectorAll("select:not([multiple])").forEach(s => {
      fit(s); s.addEventListener("change", () => fit(s));
    });
  }

  /* ---------------- Animated counters ---------------- */
  function animateCounters() {
    document.querySelectorAll("[data-count]").forEach(el => {
      const target = parseFloat(el.getAttribute("data-count"));
      if (isNaN(target)) return;
      const dur = 900, start = performance.now();
      const suffix = el.getAttribute("data-suffix") || "";
      function step(now) {
        const p = Math.min((now - start) / dur, 1);
        const eased = 1 - Math.pow(1 - p, 3);
        el.textContent = Math.round(target * eased).toLocaleString() + suffix;
        if (p < 1) requestAnimationFrame(step);
      }
      requestAnimationFrame(step);
    });
  }

  /* ---------------- Live status polling ---------------- */
  function initStatusPolling() {
    const nodes = document.querySelectorAll("[data-status-key]");
    if (!nodes.length) return;
    async function poll() {
      if (document.hidden) return;
      try {
        const res = await fetch("/api/status");
        if (!res.ok) return;
        const data = await res.json();
        nodes.forEach(node => {
          const key = node.getAttribute("data-status-key");
          const s = data[key];
          if (!s) return;
          node.className = node.className.replace(/b-(online|offline|warning|unknown)/g, "") + " b-" + s.status;
          const label = node.querySelector("[data-status-label]");
          if (label) label.textContent = t("status." + s.status);
        });
      } catch (e) {}
    }
    // The page renders with fresh status, so no poll on load; none while the tab is hidden.
    setInterval(poll, 60000);
    let lastShown = Date.now();
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && Date.now() - lastShown > 15000) { lastShown = Date.now(); poll(); }
    });
  }

  /* ---------------- Live notifications (sound + popup + bell) ---------------- */
  function initLiveNotifications() {
    const bell = document.getElementById("notifBtn");
    const panel = document.getElementById("notifPanel");
    if (!bell || !panel) return;                       // only on authenticated pages
    const KNOWN = ["itsm", "assets", "monitoring", "commandtrack", "production"];
    const listBox = panel.querySelector('div[style*="overflow"]');
    const hrefFor = (m) => KNOWN.indexOf(m) >= 0 ? "/module/" + m : "/";
    const iconOf = (sev) => sev === "critical" ? "alert" : (sev === "warning" ? "bell" : "check");

    // highest notification id already shown on the page
    let lastSeen = 0;
    document.querySelectorAll('#notifPanel .notif[data-nid]').forEach(a => {
      const id = +a.getAttribute("data-nid"); if (id > lastSeen) lastSeen = id;
    });

    // ---- sound: a synthesized chime (no audio file needed, works offline) ----
    const SKEY = "tc_notif_sound";
    let soundOn = localStorage.getItem(SKEY) !== "0";
    let actx = null;
    function arm() { try { actx = actx || new (window.AudioContext || window.webkitAudioContext)(); if (actx.state === "suspended") actx.resume(); } catch (e) {} }
    document.addEventListener("click", function once() { arm(); document.removeEventListener("click", once, true); }, true);
    function chime(sev) {
      if (!soundOn) return; arm(); if (!actx) return;
      try {
        const now = actx.currentTime;
        const tones = sev === "buzz" ? [988, 740, 988, 740, 988, 740] :
          sev === "critical" ? [880, 1245, 880, 1245] : (sev === "warning" ? [784, 1047] : [659, 988]);
        tones.forEach((f, i) => {
          const o = actx.createOscillator(), g = actx.createGain();
          o.type = sev === "buzz" ? "square" : "sine"; o.frequency.value = f; o.connect(g); g.connect(actx.destination);
          const ts = now + i * 0.15;
          g.gain.setValueAtTime(0.0001, ts);
          g.gain.exponentialRampToValueAtTime(sev === "buzz" ? 0.14 : 0.22, ts + 0.02);
          g.gain.exponentialRampToValueAtTime(0.0001, ts + 0.16);
          o.start(ts); o.stop(ts + 0.18);
        });
      } catch (e) {}
    }
    const soundBtn = document.getElementById("notifSound");
    function paintSound() { if (soundBtn) soundBtn.textContent = soundOn ? "🔔" : "🔕"; }
    paintSound();
    if (soundBtn) soundBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      soundOn = !soundOn; localStorage.setItem(SKEY, soundOn ? "1" : "0"); paintSound();
      if (soundOn) { arm(); chime("info"); toast(t("top.sound_on"), "success"); } else { toast(t("top.sound_off"), ""); }
    });

    // ---- the first bell tap also turns on push for this device (permission + subscribe, push-auto.js) ----
    bell.addEventListener("click", () => {
      try {
        if ("Notification" in window && Notification.permission === "default" && window.tcPush) window.tcPush.enable().catch(() => {});
      } catch (e) {}
      poll();   // opening the bell pulls the latest immediately
    });
    function desktop(n) {
      try {
        if (!("Notification" in window) || Notification.permission !== "granted") return;
        const own = typeof n.link === "string" && /^\/(?!\/)/.test(n.link) && n.link.indexOf("\\") < 0;
        const title = n.title || "TC Platform", href = own ? n.link : hrefFor(n.module);
        // tag = the Web Push one for this row (push.py payload_for): the two replace
        // each other instead of stacking. Via the service worker: phones refuse new Notification().
        // a chat row shares the chat Web Push tag (tc-chat-<thread>), so the two do not stack
        const chatTid = n.module === "chat" && own ? (n.link.match(/^\/chat\/t\/(\d+)$/) || [])[1] : null;
        const opts = { body: n.message || "", tag: chatTid ? "tc-chat-" + chatTid : "tc-n-" + n.id, icon: "/static/img/icon-192.png",
                       requireInteraction: n.severity === "critical", data: { url: href } };
        const plain = () => {
          try {
            const dn = new Notification(title, opts);
            dn.onclick = () => { window.focus(); markAndGo(n.id, href); dn.close(); };
          } catch (e) {}
        };
        if (!navigator.serviceWorker) return plain();
        navigator.serviceWorker.getRegistration().then((r) => (r ? r.showNotification(title, opts) : plain()), plain);
      } catch (e) {}
    }

    function markAndGo(id, href) {
      fetch("/notifications/read", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF }, body: JSON.stringify({ id }) })
        .then(() => { window.location.href = href; }, () => { window.location.href = href; });
    }

    // the row's own same-origin link first (chat rows: /chat/t/<id>), else the module page
    function linkOf(n) {
      return (typeof n.link === "string" && /^\/(?!\/)/.test(n.link) && n.link.indexOf("\\") < 0) ? n.link : hrefFor(n.module);
    }

    // ---- rich slide-in popup ----
    function popup(n) {
      let wrap = document.querySelector(".npops");
      if (!wrap) { wrap = document.createElement("div"); wrap.className = "npops"; document.body.appendChild(wrap); }
      const el = document.createElement("div");
      el.className = "npop sev-" + n.severity;
      el.innerHTML = '<div class="nicon"><svg class="ico" style="width:18px;height:18px"><use href="#i-' + iconOf(n.severity) + '"></use></svg></div>' +
        '<div class="npop-body"><div class="npop-title"></div><div class="npop-msg"></div></div>' +
        '<button class="npop-x" type="button" aria-label="close">&times;</button>';
      el.querySelector(".npop-title").textContent = n.title || "Notification";
      el.querySelector(".npop-msg").textContent = n.message || "";
      el.addEventListener("click", (e) => { if (e.target.closest(".npop-x")) { el.classList.remove("show"); setTimeout(() => el.remove(), 300); return; } markAndGo(n.id, linkOf(n)); });
      wrap.appendChild(el);
      requestAnimationFrame(() => el.classList.add("show"));
      setTimeout(() => { el.classList.remove("show"); setTimeout(() => el.remove(), 350); }, n.severity === "critical" ? 9000 : 6000);
    }

    function prependBell(n) {
      if (!listBox) return;
      const empty = listBox.querySelector(".empty"); if (empty) empty.remove();
      const a = document.createElement("a");
      a.className = "notif sev-" + n.severity;
      a.setAttribute("href", linkOf(n));
      a.setAttribute("data-nid", n.id);
      a.innerHTML = '<div class="nicon"><svg class="ico" style="width:17px;height:17px"><use href="#i-' + iconOf(n.severity) + '"></use></svg></div>' +
        '<div><div class="ntitle"></div><div class="nmsg"></div><div class="ntime"></div></div>' +
        '<span class="ndot" aria-hidden="true"></span>';
      a.querySelector(".ntitle").textContent = n.title || "";
      a.querySelector(".nmsg").textContent = n.message || "";
      a.querySelector(".ntime").textContent = (n.module || "") + " · " + (n.created_at || "");
      a.addEventListener("click", (e) => { e.preventDefault(); markAndGo(n.id, a.getAttribute("href")); });
      listBox.insertBefore(a, listBox.firstChild);
    }

    function setBadge(unread) {
      let badge = bell.querySelector(".badge-count");
      if (unread > 0) {
        if (!badge) { badge = document.createElement("span"); badge.className = "badge-count"; bell.appendChild(badge); }
        badge.textContent = unread < 100 ? String(unread) : "99+";
      } else if (badge) { badge.remove(); }
      // the same count on the installed app's icon (cleared once everything is read)
      try {
        if (navigator.setAppBadge) (unread > 0 ? navigator.setAppBadge(unread) : navigator.clearAppBadge()).catch(() => {});
      } catch (_) { /* unsupported */ }
    }

    async function poll() {
      if (document.hidden) return;
      try {
        const res = await fetch("/notifications/feed", { credentials: "same-origin", headers: { "X-CSRF-Token": CSRF } });
        if (!res.ok) return;
        const data = await res.json();
        setBadge(data.unread);
        if (data.max_id > lastSeen) {
          const fresh = (data.items || []).filter(n => n.id > lastSeen).sort((a, b) => a.id - b.id);
          fresh.forEach(prependBell);                  // ascending insert -> newest ends on top
          if (fresh.length) {
            const top = fresh[fresh.length - 1];
            // a Reminder (approvals/remind.py, link carries buzz=1) gets its own louder sound
            const buzz = fresh.some(n => typeof n.link === "string" && n.link.indexOf("buzz=1") >= 0);
            chime(buzz ? "buzz" : top.severity);
            if (buzz && navigator.vibrate) { try { navigator.vibrate([500, 200, 500, 200, 500]); } catch (e) {} }
            bell.classList.add("ring"); setTimeout(() => bell.classList.remove("ring"), 900);
            fresh.forEach(popup);
            fresh.forEach(desktop);
          }
          lastSeen = data.max_id;
        }
      } catch (e) {}
    }
    poll();
    setInterval(poll, 60000);
    // a Reminder push reached this device: show it now instead of at the next minute
    if (navigator.serviceWorker) navigator.serviceWorker.addEventListener("message", (e) => {
      if (e.data && e.data.type === "tc-buzz") poll();
    });
    // Catch up as soon as the tab is shown again (throttled so tab-flipping does not spam).
    let lastShown = Date.now();
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && Date.now() - lastShown > 15000) { lastShown = Date.now(); poll(); }
    });
  }

  /* ---------------- Install as app (PWA) ---------------- */
  function initPwaInstall() {
    const btns = document.querySelectorAll(".pwa-install");
    if (!btns.length) return;
    const hide = () => btns.forEach(b => b.classList.add("pwa-hidden"));
    const standalone = window.matchMedia("(display-mode: standalone)").matches ||
                       window.navigator.standalone === true;  // already installed
    if (standalone) { hide(); return; }   // installed -> nothing to offer

    const ua = navigator.userAgent || "";
    const isIOS = /iphone|ipad|ipod/i.test(ua) ||
                  (/macintosh/i.test(ua) && "ontouchend" in document);  // iPadOS
    let deferred = null;

    // The button is ALWAYS visible (unless installed). If the browser supports
    // one-tap install it captures the event for a direct prompt; otherwise the
    // click explains how to install on that browser.
    window.addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); deferred = e; });
    window.addEventListener("appinstalled", () => { hide(); try { toast(t("pwa.installed"), "success"); } catch (e) {} });

    btns.forEach(btn => btn.addEventListener("click", async () => {
      if (deferred) {
        deferred.prompt();
        try { await deferred.userChoice; } catch (e) {}
        deferred = null; hide();
      } else if (isIOS) {
        showIosInstallSheet();
      } else {
        alert(t("pwa.generic_hint"));
      }
    }));
  }

  function showIosInstallSheet() {
    if (document.querySelector(".ios-sheet-backdrop")) return;
    const shareSvg = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 15V4"/><path d="M8.5 7.5 12 4l3.5 3.5"/><path d="M6 12v6a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1v-6"/></svg>';
    const bd = document.createElement("div");
    bd.className = "ios-sheet-backdrop";
    bd.innerHTML =
      '<div class="ios-sheet" role="dialog" aria-modal="true">' +
        '<button class="ios-sheet-x" aria-label="close" type="button">&times;</button>' +
        '<div class="ios-sheet-emoji">📲</div>' +
        '<h3>' + t("pwa.ios_title") + '</h3>' +
        '<ol class="ios-steps">' +
          '<li><span class="ios-step-ic">' + shareSvg + '</span><span>' + t("pwa.ios_step1") + '</span></li>' +
          '<li><span class="ios-step-ic">+</span><span>' + t("pwa.ios_step2") + '</span></li>' +
          '<li><span class="ios-step-ic">&#10003;</span><span>' + t("pwa.ios_step3") + '</span></li>' +
        '</ol>' +
        '<div class="ios-note">' + t("pwa.ios_safari") + '</div>' +
      '</div>';
    const close = () => bd.remove();
    bd.addEventListener("click", (e) => { if (e.target === bd || e.target.closest(".ios-sheet-x")) close(); });
    document.body.appendChild(bd);
  }

  /* ---------------- Toasts ---------------- */
  function toast(msg, type = "") {
    let wrap = document.querySelector(".toasts");
    if (!wrap) { wrap = document.createElement("div"); wrap.className = "toasts"; document.body.appendChild(wrap); }
    const el = document.createElement("div");
    el.className = "toast " + type;
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(() => { el.style.opacity = "0"; setTimeout(() => el.remove(), 300); }, 3200);
  }
  window.tcToast = toast;
  window.tcT = t;                 // translate a key (for dynamic content)
  window.tcApplyI18n = applyI18n; // re-translate after injecting DOM

  /* ---------------- Confirm before moving a request on ----------------
     A submit button marked data-advance sends a request to its next stage,
     which the user cannot step back from on this page — ask once first.
     Capture phase, registered before the progress bar's listener, so a
     cancelled confirm never starts the bar. */
  let advDlg;
  const tt = (k, f) => { const v = t(k); return v === k ? f : v; };
  document.addEventListener("submit", (e) => {
    const btn = e.submitter, form = e.target;
    if (e.defaultPrevented || !btn || !btn.hasAttribute("data-advance") || btn.dataset.advOk) return;
    e.preventDefault();
    if (!advDlg) {
      advDlg = document.createElement("dialog");
      advDlg.className = "tc-dialog";
      advDlg.setAttribute("aria-labelledby", "advDlgT");
      advDlg.innerHTML = '<h3 id="advDlgT"></h3><p class="mt-2"><b class="adv-act"></b></p>'
        + '<p class="muted mt-2 adv-body"></p>'
        + '<div class="flex gap wrap mt-3" style="justify-content:flex-end">'
        + '<button type="button" class="btn btn-ghost adv-no" autofocus></button>'
        + '<button type="button" class="btn btn-primary adv-yes"></button></div>';
      document.body.appendChild(advDlg);
      advDlg.querySelector(".adv-no").addEventListener("click", () => advDlg.close());
    }
    advDlg.querySelector("h3").textContent = tt("proc.adv.title", "Move to the next step?");
    advDlg.querySelector(".adv-act").textContent = (btn.textContent || "").replace(/\s+/g, " ").trim();
    advDlg.querySelector(".adv-body").textContent = tt("proc.adv.body",
      "Once you continue, you can't easily come back to this step. Check that everything above is correct.");
    advDlg.querySelector(".adv-no").textContent = tt("proc.adv.no", "Go back and check");
    const yes = advDlg.querySelector(".adv-yes");
    yes.textContent = tt("proc.adv.yes", "Yes, continue");
    yes.onclick = () => {
      advDlg.close();
      btn.dataset.advOk = "1";
      form.requestSubmit(btn);            // re-runs the submit with the same button
      delete btn.dataset.advOk;           // ask again if the user returns via Back
    };
    advDlg.showModal();
  }, true);

  /* ---------------- Boot ---------------- */
  document.addEventListener("DOMContentLoaded", async () => {
    const initTheme = cfg.theme || localStorage.getItem(LS.theme) || "light";
    setTheme(initTheme, false);
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      if ((localStorage.getItem(LS.theme) || "light") === "auto") setTheme("auto", false);
    });

    initTables();   // before the i18n fetch, so wide tables never push the first paint sideways
    const initLang = cfg.lang || localStorage.getItem(LS.lang) || "en";
    await setLanguage(initLang, false);
    isolateLatin();

    document.querySelectorAll("[data-lang-btn]").forEach(b =>
      b.addEventListener("click", () => setLanguage(b.getAttribute("data-lang-btn"))));
    document.querySelectorAll("[data-theme-btn]").forEach(b =>
      b.addEventListener("click", () => setTheme(b.getAttribute("data-theme-btn"))));

    document.addEventListener("input", e => {
      if (e.target && e.target.closest && e.target.closest("form")) formDirty = true;
    }, true);

    injectCsrfIntoForms();
    initSidebar();
    initPopovers();
    initSearch();
    initKeyboard();
    initStatusPolling();
    initLiveNotifications();
    initPwaInstall();
    animateCounters();

    // flash messages -> toasts
    (window.TC_FLASH || []).forEach(f => toast(t(f.msg) !== f.msg ? t(f.msg) : f.msg, f.cat));
  });
})();

// Password show/hide eye toggle (adds a clickable eye to every password field)
(function () {
  function addEye(inp) {
    if (inp.dataset.eyeDone) return;
    inp.dataset.eyeDone = "1";
    var wrap = document.createElement("span");
    wrap.style.cssText = "position:relative;display:block;";
    inp.parentNode.insertBefore(wrap, inp);
    wrap.appendChild(inp);
    inp.style.paddingInlineEnd = "42px";
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pw-eye";
    btn.tabIndex = -1;
    btn.setAttribute("aria-label", "Show or hide password");
    btn.title = "Show / hide password";
    btn.innerHTML = "👁"; // eye
    btn.style.cssText = "position:absolute;top:50%;inset-inline-end:10px;transform:translateY(-50%);" +
      "background:none;border:0;cursor:pointer;font-size:17px;line-height:1;opacity:.55;padding:4px;color:inherit;";
    btn.addEventListener("click", function () {
      var hidden = inp.type === "password";
      inp.type = hidden ? "text" : "password";
      btn.style.opacity = hidden ? "1" : ".55";
    });
    wrap.appendChild(btn);
  }
  function run() { document.querySelectorAll('input[type="password"]').forEach(addEye); }
  if (document.readyState !== "loading") run();
  else document.addEventListener("DOMContentLoaded", run);
})();

// ---------------- Top loading progress bar ----------------
// Shows on initial page load, same-origin navigation, and form submits. Uses a
// CSS transform animation (see #tcbar in app.css); a safety timeout guarantees it
// never sticks. Exposes window.TCBar.start()/done() for AJAX flows to hook.
(function () {
  var safety = null;
  function bar() { return document.getElementById("tcbar"); }
  function start() {
    var b = bar(); if (!b) return;
    b.classList.remove("done");
    void b.offsetWidth;                 // reflow so the animation restarts
    b.classList.add("run");
    clearTimeout(safety); safety = setTimeout(done, 15000);
  }
  function done() {
    var b = bar(); if (!b) return;
    clearTimeout(safety);
    b.classList.remove("run");
    b.classList.add("done");
    setTimeout(function () { b.classList.remove("done"); }, 650);
  }
  window.TCBar = { start: start, done: done };

  // finish the initial-load bar (started inline in the template)
  if (document.readyState === "complete") done();
  else window.addEventListener("load", done);

  // start on a genuine same-origin navigation
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a || e.defaultPrevented || e.button !== 0) return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (a.target === "_blank" || a.hasAttribute("download")) return;
    var href = a.getAttribute("href") || "";
    if (!href || href.charAt(0) === "#") return;
    if (/^(javascript|mailto|tel):/i.test(href)) return;
    try {
      var u = new URL(a.href, location.href);
      if (u.origin !== location.origin) return;               // external link
      if (u.pathname === location.pathname && u.hash) return; // in-page anchor
    } catch (_) { return; }
    start();
  }, true);

  // start on a real (navigating) form submit
  document.addEventListener("submit", function (e) {
    if (!e.defaultPrevented) start();
  }, true);
})();

// ---------------- Sidebar: filter + pinned favorites ----------------
(function () {
  var LS = "tc_nav_pins";
  function load() { try { return JSON.parse(localStorage.getItem(LS) || "[]"); } catch (e) { return []; } }
  function save(v) { try { localStorage.setItem(LS, JSON.stringify(v)); } catch (e) {} }
  function esc(s){ var d=document.createElement('div'); d.textContent=(s==null?'':String(s)); return d.innerHTML; }

  function itemHtml(p) {
    return '<a class="nav-item pinned" href="' + esc(p.href) + '" data-navkey="' + esc(p.key) + '">'
      + '<svg class="ico"><use href="#i-' + esc(p.icon) + '"></use></svg>'
      + '<span class="lbl">' + esc(p.label) + '</span>'
      + '<button type="button" class="nav-star" data-star title="Unpin" aria-label="Unpin"><svg class="ico"><use href="#i-star"></use></svg></button>'
      + '</a>';
  }
  function render() {
    // A pin only shows while its page is still in this user's menu (a narrower
    // scope, e.g. procurement-only, must not keep a stale shortcut to Orders).
    var shown = {};
    document.querySelectorAll(".nav-item[data-navkey]").forEach(function (it) {
      if (!it.closest("#navPinned")) shown[it.getAttribute("data-navkey")] = 1;
    });
    var pins = load().filter(function (p) { return shown[p.key]; });
    var cont = document.getElementById("navPinnedItems");
    var wrap = document.getElementById("navPinned");
    if (cont) cont.innerHTML = pins.map(itemHtml).join("");
    if (wrap) wrap.style.display = pins.length ? "" : "none";
    var keys = pins.map(function (p) { return p.key; });
    document.querySelectorAll(".nav-item[data-navkey]").forEach(function (it) {
      if (it.closest("#navPinned")) return;               // skip the clones
      it.classList.toggle("pinned", keys.indexOf(it.getAttribute("data-navkey")) >= 0);
    });
  }

  function toggle(item) {
    var key = item.getAttribute("data-navkey");
    if (!key) return;
    var pins = load();
    var i = pins.map(function (p) { return p.key; }).indexOf(key);
    if (i >= 0) { pins.splice(i, 1); }
    else {
      var lbl = item.querySelector(".lbl");
      pins.push({ key: key, href: item.getAttribute("href"),
                  icon: item.getAttribute("data-navicon") || "grid",
                  label: lbl ? lbl.textContent.trim() : key });
    }
    save(pins); render();
  }

  document.addEventListener("click", function (e) {
    var star = e.target.closest && e.target.closest("[data-star]");
    if (!star) return;
    e.preventDefault(); e.stopPropagation();
    toggle(star.closest(".nav-item"));
  }, true);

  // Restore each section to its default open/closed state (active or user-opened = open).
  function restoreSections() {
    var opened = [];
    try { opened = JSON.parse(localStorage.getItem("tc_nav_open") || "[]"); } catch (e) {}
    document.querySelectorAll(".nav-section[data-section]").forEach(function (sec) {
      var key = sec.getAttribute("data-section");
      var openIt = !!sec.querySelector(".nav-item.active") || opened.indexOf(key) >= 0;
      sec.classList.toggle("sec-collapsed", !openIt);
    });
  }
  var filter = document.getElementById("navFilter");
  if (filter) filter.addEventListener("input", function () {
    var q = (filter.value || "").toLowerCase().trim();
    var navEl = document.querySelector(".nav");          // HR desks: quiet entries show while filtering
    if (navEl) navEl.classList.toggle("nav-filtering", q.length > 0);
    if (!q) {
      // Cleared: show everything again and collapse back to the smart default.
      document.querySelectorAll(".nav-section").forEach(function (sec) {
        sec.style.display = "";
        sec.querySelectorAll(".nav-item").forEach(function (it) { it.classList.remove("nav-hidden"); });
      });
      restoreSections();
      return;
    }
    // Filtering: reveal matches and expand the sections that hold them.
    document.querySelectorAll(".nav-section").forEach(function (sec) {
      if (sec.id === "navPinned") return;
      var any = false;
      sec.querySelectorAll(".nav-item").forEach(function (it) {
        var lbl = it.querySelector(".lbl");
        var show = lbl && lbl.textContent.toLowerCase().indexOf(q) >= 0;
        it.classList.toggle("nav-hidden", !show);
        if (show) any = true;
      });
      sec.style.display = any ? "" : "none";
      if (any) sec.classList.remove("sec-collapsed");
    });
  });

  // "/" focuses the menu filter (desktop only; ignored while typing in a field).
  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
    if (window.innerWidth < 1024) return;
    var t = e.target, tag = t && t.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (t && t.isContentEditable)) return;
    if (filter) { e.preventDefault(); filter.focus(); }
  });

  // pinned labels come from resolved i18n text, so render after translation
  if (document.readyState !== "loading") setTimeout(render, 0);
  else document.addEventListener("DOMContentLoaded", function () { setTimeout(render, 0); });
})();

// ---------------- Command palette (Ctrl / Cmd-K) ----------------
(function () {
  var modal = document.getElementById("cmdk");
  if (!modal) return;
  var input = document.getElementById("cmdkInput");
  var list = document.getElementById("cmdkList");
  var items = [], filtered = [], sel = 0, isOpen = false;
  function esc(s){ var d=document.createElement('div'); d.textContent=(s==null?'':String(s)); return d.innerHTML; }

  var records = [], recSeq = 0, recTimer = null;
  var RICON = { pr: "cart", ticket: "report", machine: "factory", spare: "boxes",
                module: "apps", production: "factory", chat: "chat" };

  function build() {
    items = [];
    document.querySelectorAll(".nav .nav-item[data-navkey]").forEach(function (a) {
      if (a.closest("#navPinned")) return;
      var lbl = a.querySelector(".lbl");
      var sec = a.closest(".nav-section");
      var gEl = sec && sec.querySelector(".nav-label .nl-text");
      items.push({ label: lbl ? lbl.textContent.trim() : a.getAttribute("data-navkey"),
                   href: a.getAttribute("href"), icon: a.getAttribute("data-navicon") || "grid",
                   group: gEl ? gEl.textContent.trim() : "" });
    });
  }
  function render() {
    var q = (input.value || "").toLowerCase().trim();
    var navHits = items.filter(function (it) {
      return !q || it.label.toLowerCase().indexOf(q) >= 0 || it.group.toLowerCase().indexOf(q) >= 0;
    });
    filtered = navHits.concat(records);         // pages first, then records
    sel = 0;
    if (!filtered.length) { list.innerHTML = '<div class="cmdk-empty">No matches</div>'; return; }
    list.innerHTML = filtered.map(function (it, i) {
      return '<div class="cmdk-item' + (i === 0 ? " sel" : "") + '" data-i="' + i + '">'
        + '<svg class="ico"><use href="#i-' + esc(it.icon) + '"></use></svg>'
        + '<span>' + esc(it.label) + '</span>'
        + (it.group ? '<span class="k-group">' + esc(it.group) + '</span>' : '')
        + '</div>';
    }).join("");
  }
  function fetchRecords() {
    var q = (input.value || "").trim();
    if (q.length < 2) { records = []; render(); return; }
    var mine = ++recSeq;
    fetch("/search?q=" + encodeURIComponent(q), { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (mine !== recSeq) return;            // a newer query already fired
        records = (d.results || []).filter(function (r) { return r.type !== "module"; })
          .map(function (r) { return { label: r.name, href: r.url, group: r.sub || r.type,
                                       icon: RICON[r.type] || "grid" }; });
        render();
      }).catch(function () {});
  }
  function open() { build(); input.value = ""; records = []; render(); modal.classList.add("open"); isOpen = true; setTimeout(function () { input.focus(); }, 30); }
  function close() { modal.classList.remove("open"); isOpen = false; }
  function go(i) { var it = filtered[i]; if (it) { close(); window.location.href = it.href; } }
  function move(d) {
    var els = list.querySelectorAll(".cmdk-item"); if (!els.length) return;
    if (els[sel]) els[sel].classList.remove("sel");
    sel = (sel + d + els.length) % els.length;
    els[sel].classList.add("sel"); els[sel].scrollIntoView({ block: "nearest" });
  }
  document.addEventListener("keydown", function (e) {
    if ((e.metaKey || e.ctrlKey) && (e.key === "k" || e.key === "K")) { e.preventDefault(); isOpen ? close() : open(); return; }
    if (!isOpen) return;
    if (e.key === "Escape") { close(); }
    else if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
    else if (e.key === "Enter") { e.preventDefault(); go(sel); }
  });
  input.addEventListener("input", function () {
    render();                                   // instant nav filtering
    clearTimeout(recTimer); recTimer = setTimeout(fetchRecords, 180);  // debounced records
  });
  list.addEventListener("click", function (e) { var it = e.target.closest(".cmdk-item"); if (it) go(parseInt(it.getAttribute("data-i"), 10)); });
  modal.addEventListener("click", function (e) { if (e.target === modal) close(); });
})();

// ---------------- Enter in a comment box never picks the first decision button (Approve) ----------------
document.addEventListener("keydown", function (e) {
  var t = e.target;
  if (e.key === "Enter" && !e.isComposing && t.tagName === "INPUT" && t.form && !/^(submit|button)$/.test(t.type) &&
      t.form.querySelectorAll('button[name="decision"]').length > 1) e.preventDefault();
});

// ---------------- One submit per form ([data-once]): money forms on slow phones ----------------
document.addEventListener("submit", function (e) {
  var f = e.target;
  if (e.defaultPrevented || !f.hasAttribute || !f.hasAttribute("data-once")) return;
  if (f.dataset.sent) { e.preventDefault(); return; }
  f.dataset.sent = "1";
  f.setAttribute("aria-busy", "true");
});
// Back can restore the page exactly as it was left (bfcache), with the form still locked.
window.addEventListener("pageshow", function (e) {
  if (e.persisted) document.querySelectorAll("form[data-sent]").forEach(function (f) {
    delete f.dataset.sent;
    f.removeAttribute("aria-busy");
  });
});
