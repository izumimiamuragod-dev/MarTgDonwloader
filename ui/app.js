(() => {
  "use strict";

  const TAB_ORDER = ["downloads", "details", "history", "settings"];

  const state = {
    settings: null,
    presets: {},
    history: [],
    sysInfo: { cpu_count: 4, ram_gb: 8, free_disk_gb: 50, has_independent_session: false },
    items: [],
    checkedIds: new Set(),
    activeFilter: "all",
    historyFilter: "all",
    expandedHistoryIds: new Set(),
    chatsCache: [],
    dlPollTimer: null,
    qrPollTimer: null,
    isDownloading: false,
    isSleeping: false,
    sleepBlurTimer: null,
    currentTab: "downloads",
    taskDomMap: new Map(),
    lastTaskKeysSig: "",
    cselects: new Map(),
    i18n: { languages: [], dicts: {} },
    fonts: { custom_fonts: [], dir: "" },
    langsSig: "",
    fontsSig: "",
    sessionStatus: { checked: false, checking: false, ok: false, broken: false, session_ns: "default", error: "", detail: "" },
    lastBench: null,
    lastBotRec: null,
    lastDlState: null,
    speedHistory: [],
    sessionPeakBps: 0,
    lastSparkPts: [],
    activeFontId: "",
    pendingArchivePayload: null,
    pendingUnpackItem: null,
    capturingCmdId: null,
    portaledMenus: [],
    chatPickerMode: "chat",
    tourActive: false,
    tourStep: 0,
    tourDraggedPos: false,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const api = () => window.pywebview && window.pywebview.api;

  const CHECK_SVG = `<svg width="12" height="12" viewBox="0 0 14 14" fill="none"><path d="M2.5 7.2L5.6 10.3L11.5 3.8" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  const DOTS_SVG = `<svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg>`;

  function isRuLang() {
    return (state.settings?.language || "ru") === "ru";
  }

  function formatSize(bytes) {
    const units = isRuLang() ? ["Б", "КБ", "МБ", "ГБ", "ТБ"] : ["B", "KB", "MB", "GB", "TB"];
    if (!bytes || bytes <= 0) return `0 ${units[0]}`;
    let val = Number(bytes);
    for (let i = 0; i < units.length; i++) {
      if (val < 1024 || i === units.length - 1) {
        if (i === 0) return `${Math.round(val)} ${units[0]}`;
        if (i === 1) return `${Math.round(val)} ${units[1]}`;
        if (i === 2) return `${val.toFixed(1)} ${units[2]}`;
        return `${val.toFixed(2)} ${units[i]}`;
      }
      val /= 1024;
    }
    return `${bytes} ${units[0]}`;
  }

  function formatSpeed(bps) {
    if (!bps || bps <= 0) return "—";
    return `${formatSize(bps)}/${isRuLang() ? "с" : "s"}`;
  }

  function formatEta(sec) {
    if (sec === null || sec === undefined || sec < 0) return "—";
    const sU = isRuLang() ? "сек" : "s";
    const mU = isRuLang() ? "мин" : "m";
    const hU = isRuLang() ? "ч" : "h";
    if (sec === 0) return `0 ${sU}`;
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = Math.floor(sec % 60);
    if (h > 0) return `~${h} ${hU} ${m} ${mU}`;
    if (m > 0) return `~${m} ${mU} ${s} ${sU}`;
    return `~${s} ${sU}`;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
  }

  function folderTail(fullPath) {
    if (!fullPath) return "downloads";
    const parts = fullPath.replace(/[\\/]+$/, "").split(/[\\/]/);
    return parts.slice(-2).join("/") || fullPath;
  }

  // ==================== CURSOR SPOTLIGHT & REACTIVE BACKGROUND ====================
  let bgRafPending = false;
  let bgLastX = window.innerWidth * 0.5;
  let bgLastY = window.innerHeight * 0.38;
  let bgAppliedX = -999;
  let bgAppliedY = -999;
  let sbHoverEl = null;
  let sbHoverTimer = null;

  function clearSbEdgeHover() {
    if (sbHoverEl) {
      sbHoverEl.classList.remove("sb-edge-hover");
      sbHoverEl = null;
    }
    clearTimeout(sbHoverTimer);
  }

  document.addEventListener("mousemove", (e) => {
    bgLastX = e.clientX;
    bgLastY = e.clientY;

    // Show scrollbar smoothly only when pointer is near right edge of a scrollable container
    const scroller = e.target.closest?.(".tab-pane, .files-scroll, .details-scroll, .history-scroll, .settings-scroll, .cselect-menu, .raw-log-box, .cmd-list, .chat-modal-list, .chats-list");
    if (scroller && scroller.scrollHeight > scroller.clientHeight + 2) {
      const sRect = scroller.getBoundingClientRect();
      if (e.clientX >= sRect.right - 22 && e.clientX <= sRect.right) {
        if (sbHoverEl && sbHoverEl !== scroller) sbHoverEl.classList.remove("sb-edge-hover");
        sbHoverEl = scroller;
        scroller.classList.add("sb-edge-hover");
        clearTimeout(sbHoverTimer);
        sbHoverTimer = setTimeout(clearSbEdgeHover, 650);
      } else if (sbHoverEl === scroller) {
        clearTimeout(sbHoverTimer);
        sbHoverTimer = setTimeout(clearSbEdgeHover, 260);
      }
    } else if (sbHoverEl) {
      clearTimeout(sbHoverTimer);
      sbHoverTimer = setTimeout(clearSbEdgeHover, 260);
    }

    if (document.body.classList.contains("gfx-simple") || state.isSleeping) return;
    if (!bgRafPending && (Math.abs(bgLastX - bgAppliedX) >= 3 || Math.abs(bgLastY - bgAppliedY) >= 3)) {
      bgRafPending = true;
      requestAnimationFrame(() => {
        bgRafPending = false;
        bgAppliedX = bgLastX;
        bgAppliedY = bgLastY;
        const bgLayer = document.querySelector(".bg-layer");
        if (bgLayer) {
          bgLayer.style.setProperty("--bg-mx", `${bgAppliedX}px`);
          bgLayer.style.setProperty("--bg-my", `${bgAppliedY}px`);
        }
      });
    }
    const target = e.target.closest?.(".hover-spot");
    if (!target) return;
    const rect = target.getBoundingClientRect();
    target.style.setProperty("--mx", `${e.clientX - rect.left}px`);
    target.style.setProperty("--my", `${e.clientY - rect.top}px`);
  }, { passive: true });

  // ==================== SEMI-SLEEP MODE ====================
  function setSleepMode(sleeping) {
    if (!sleeping) document.body.classList.remove("win-minimizing");
    if (state.isSleeping === sleeping) return;
    state.isSleeping = sleeping;
    document.body.classList.toggle("app-sleeping", sleeping);
    if (sleeping) {
      try { api()?.trim_idle_memory?.(); } catch (_) {}
    }
    if (state.isDownloading) {
      startPollingDownload();
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) document.body.classList.remove("win-minimizing");
    setSleepMode(document.hidden);
  });

  window.addEventListener("blur", () => {
    clearTimeout(state.sleepBlurTimer);
    state.sleepBlurTimer = setTimeout(() => setSleepMode(true), 900);
  });

  window.addEventListener("focus", () => {
    clearTimeout(state.sleepBlurTimer);
    document.body.classList.remove("win-minimizing");
    setSleepMode(false);
    if (state.isDownloading) pollDownloadState();
  });

  function portalMenu(menuEl, anchorEl, minWidth = 0) {
    if (!menuEl || !anchorEl) return;
    const origParent = menuEl.parentElement;
    if (origParent && origParent !== document.body) {
      menuEl._origParent = origParent;
      document.body.appendChild(menuEl);
      state.portaledMenus.push(menuEl);
    }
    const aRect = anchorEl.getBoundingClientRect();
    menuEl.classList.add("floating");
    menuEl.classList.remove("hidden", "open-up", "align-right");
    menuEl.style.left = "0px";
    menuEl.style.top = "0px";
    menuEl.style.right = "auto";
    menuEl.style.bottom = "auto";
    if (minWidth > 0) menuEl.style.minWidth = `${Math.round(minWidth)}px`;
    const mRect = menuEl.getBoundingClientRect();
    const pad = 12;
    let top = aRect.bottom + 6;
    if (top + mRect.height > window.innerHeight - pad && aRect.top - mRect.height - 6 >= pad) {
      top = aRect.top - mRect.height - 6;
    } else if (top + mRect.height > window.innerHeight - pad) {
      top = Math.max(pad, window.innerHeight - pad - mRect.height);
    }
    let left = minWidth > 0 ? aRect.left : (aRect.right - mRect.width);
    if (left + mRect.width > window.innerWidth - pad) left = window.innerWidth - pad - mRect.width;
    if (left < pad) left = pad;
    menuEl.style.top = `${Math.round(top)}px`;
    menuEl.style.left = `${Math.round(left)}px`;
  }

  // ==================== CUSTOM DROPDOWNS ====================
  function initCustomSelect(id, options, onChange, onBeforeOpen = null) {
    const root = $(`#${id}`);
    if (!root) return null;
    const trigger = root.querySelector(".cselect-trigger");
    const menu = root.querySelector(".cselect-menu");
    const valSpan = root.querySelector(".cselect-value");

    const buildOptHtml = (opt, isSel) => {
      const dot = opt.swatch ? `<span class="cselect-swatch" style="background:${opt.swatch};color:${opt.swatch};"></span>` : "";
      return `<span class="cselect-opt-label">${dot}<span>${escapeHtml(opt.label)}</span></span>${isSel ? CHECK_SVG : ""}`;
    };

    const instance = {
      value: null,
      options: [],
      setOptions(newOpts, selectedVal) {
        this.options = newOpts;
        menu.innerHTML = "";
        newOpts.forEach((opt) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "cselect-option hover-spot";
          btn.dataset.val = String(opt.value);
          const isSel = String(opt.value) === String(selectedVal);
          btn.innerHTML = buildOptHtml(opt, isSel);
          if (isSel) btn.classList.add("selected");
          btn.addEventListener("click", (e) => {
            e.stopPropagation();
            this.setValue(opt.value);
            closeAllMenus();
            if (onChange) onChange(opt.value);
          });
          menu.appendChild(btn);
        });
        this.setValue(selectedVal);
      },
      setValue(val) {
        this.value = val;
        const found = this.options.find((o) => String(o.value) === String(val));
        valSpan.textContent = found ? found.label : String(val);
        menu.querySelectorAll(".cselect-option").forEach((b) => {
          const isSel = b.dataset.val === String(val);
          b.classList.toggle("selected", isSel);
          const optObj = this.options.find((o) => String(o.value) === b.dataset.val);
          if (optObj) b.innerHTML = buildOptHtml(optObj, isSel);
        });
      },
    };

    trigger.addEventListener("click", async (e) => {
      e.stopPropagation();
      const wasOpen = root.classList.contains("open");
      closeAllMenus();
      if (!wasOpen) {
        if (onBeforeOpen) {
          try { await onBeforeOpen(); } catch (_) {}
        }
        root.classList.add("open");
        menu._ownerSelect = root;
        const tRect = trigger.getBoundingClientRect();
        portalMenu(menu, trigger, Math.max(tRect.width, 200));
      }
    });

    instance.setOptions(options, options[0]?.value ?? "");
    state.cselects.set(id, instance);
    return instance;
  }

  function closeAllMenus() {
    $$(".cselect.open").forEach((el) => el.classList.remove("open"));
    state.portaledMenus.forEach((m) => {
      m.classList.add("hidden");
      m.classList.remove("floating");
      m.style.top = "";
      m.style.left = "";
      m.style.minWidth = "";
      if (m._origParent) m._origParent.appendChild(m);
    });
    state.portaledMenus = [];
    $$(".cselect-menu").forEach((m) => m.classList.add("hidden"));
    $$(".card-menu-open").forEach((c) => c.classList.remove("card-menu-open"));
    $$(".hist-menu").forEach((m) => m.classList.add("hidden"));
    $$(".hist-item.menu-open").forEach((h) => h.classList.remove("menu-open"));
  }
  document.addEventListener("click", closeAllMenus);

  function getSessionOptions() {
    return [
      { value: "default", label: t("set.session_default", "Прямая (общая с Telegram)") },
      { value: "martg", label: t("set.session_martg", "Отдельная независимая сессия (MarTg)") },
    ];
  }

  function getProxyModeOptions() {
    return [
      { value: "none", label: t("set.proxy_opt_none", "Прямое подключение (без прокси)") },
      { value: "tgws", label: t("set.proxy_opt_tgws", "TG WS Proxy (авто / локальный)") },
      { value: "mtproto", label: t("set.proxy_opt_mtproto", "MTProto Proxy (tg://proxy?... / FakeTLS)") },
      { value: "socks5", label: t("set.proxy_opt_socks5", "SOCKS5 Proxy") },
      { value: "http", label: t("set.proxy_opt_http", "HTTP / HTTPS Proxy") },
    ];
  }

  function getAccentOptions() {
    return [
      { value: "coral", swatch: "#ff7a6b", label: t("set.theme_coral", "Коралловый (тёплый красный)") },
      { value: "ice", swatch: "#7bb2ff", label: t("set.theme_ice", "Ледяной синий") },
      { value: "emerald", swatch: "#4fd992", label: t("set.theme_emerald", "Изумрудный") },
      { value: "violet", swatch: "#b388ff", label: t("set.theme_violet", "Сумеречный фиолетовый") },
      { value: "amber", swatch: "#ffb84d", label: t("set.theme_amber", "Янтарный") },
      { value: "mono", swatch: "#e2e6ef", label: t("set.theme_mono", "Строгий монохром (белый)") },
      { value: "cyan", swatch: "#48e5f5", label: t("set.theme_cyan", "Аквамарин (неон-циан)") },
      { value: "rose", swatch: "#ff6ea9", label: t("set.theme_rose", "Малиновый неон") },
      { value: "lime", swatch: "#a4ea4f", label: t("set.theme_lime", "Кибер-лайм") },
      { value: "mint", swatch: "#47ebbc", label: t("set.theme_mint", "Арктическая мята") },
    ];
  }

  function buildFontOptions() {
    const builtins = [
      { value: "inter", label: t("set.font_default_inter", "Inter (по умолчанию)") },
      { value: "manrope", label: "Manrope" },
      { value: "onest", label: "Onest" },
      { value: "rubik", label: "Rubik" },
      { value: "geologica", label: "Geologica" },
      { value: "ibm_plex", label: "IBM Plex Sans" },
      { value: "system", label: "Segoe UI" },
    ];
    const custom = (state.fonts?.custom_fonts || []).map((cf) => ({
      value: cf.id,
      label: tf("set.font_custom_fmt", { name: cf.name }, `${cf.name} (custom)`),
    }));
    return [...builtins, ...custom];
  }

  async function applyFont(fontId) {
    const fid = fontId || "inter";
    if (state.activeFontId === fid) return;
    state.activeFontId = fid;

    const builtinMap = {
      inter: '"Inter", "Segoe UI", sans-serif',
      manrope: '"Manrope", "Inter", "Segoe UI", sans-serif',
      onest: '"Onest", "Inter", "Segoe UI", sans-serif',
      rubik: '"Rubik", "Inter", "Segoe UI", sans-serif',
      geologica: '"Geologica", "Inter", "Segoe UI", sans-serif',
      ibm_plex: '"IBM Plex Sans", "Inter", "Segoe UI", sans-serif',
      system: '"Segoe UI", "Inter", sans-serif',
    };

    let customStyle = document.getElementById("custom-font-style");
    if (fid.startsWith("file:") && api()) {
      const fname = fid.slice(5);
      try {
        const res = await api().get_custom_font_data(fname);
        if (res && res.ok && res.data_url) {
          if (!customStyle) {
            customStyle = document.createElement("style");
            customStyle.id = "custom-font-style";
            document.head.appendChild(customStyle);
          }
          customStyle.textContent = `@font-face { font-family: "CustomUserFont"; src: url("${res.data_url}") format("${res.format}"); font-display: swap; }`;
          document.documentElement.style.setProperty("--font-ui", '"CustomUserFont", "Inter", "Segoe UI", sans-serif');
          return;
        }
      } catch (_) {}
    }

    if (customStyle) customStyle.textContent = "";
    document.documentElement.style.setProperty("--font-ui", builtinMap[fid] || builtinMap.inter);
  }

  async function refreshFonts(showMsg = false, force = false) {
    if (!api()) return;
    const res = await api().get_fonts();
    const newSig = res?.sig || "";
    if (!force && newSig === state.fontsSig && state.fonts?.custom_fonts?.length === res?.custom_fonts?.length) {
      return;
    }
    state.fontsSig = newSig;
    state.fonts = res || { custom_fonts: [], dir: "" };
    const cur = state.settings?.ui_font || "inter";
    state.cselects.get("set-font-cselect")?.setOptions(buildFontOptions(), cur);
    if (cur.startsWith("file:")) {
      state.activeFontId = "";
      await applyFont(cur);
    }
    if (showMsg) showToast(t("set.font_refreshed", "Список шрифтов обновлён"));
  }

  function renderSwarmAdvisory() {
    const box = $("#swarm-advisory-box");
    if (!box) return;
    const s = state.settings || {};
    const tokens = ($("#set-swarm-tokens")?.value || "").split(/\r?\n/).map((x) => x.trim()).filter((x) => x.includes(":"));
    const nBots = Math.max(1, Number($("#set-swarm-count")?.value || s.swarm_bot_count || tokens.length || 2));
    const cpu = Number(state.sysInfo?.cpu_count || 4);
    const ram = Number(state.sysInfo?.ram_gb || 8);
    const diskMbs = Number(state.sysInfo?.disk_mb_s || 0);
    const netMbps = Number(state.lastBotRec?.p90_mbps || state.lastBench?.measured_mbps || 0);
    const netMbs = netMbps > 0 ? +(netMbps / 8).toFixed(1) : 0;
    const recBots = Number(state.lastBotRec?.recommended_bots || Math.max(2, Math.min(cpu * 2, Math.floor(ram))));
    const maxBots = Number(state.lastBotRec?.max_bots || Math.max(recBots + 2, Math.min(cpu * 3, 12)));

    const warns = [];
    if (tokens.length < 2) {
      warns.push(t("swarm.warn_need2", "Добавьте минимум 2 токена ботов в список — один бот работает не быстрее обычной закачки."));
    }
    if (nBots > maxBots) {
      warns.push(tf("swarm.warn_lag_many", { n: nBots, max: maxBots }, `Ботов слишком много (${nBots} при макс. ${maxBots}) — возможны лаги интернета и высокий пинг. Закройте Discord и онлайн-игры.`));
    } else if (netMbps > 0 && nBots > recBots + 1) {
      warns.push(tf("swarm.warn_net_low", { mbps: netMbps, mbs: netMbs, n: nBots, rec: recBots }));
    }
    if (nBots > cpu * 3 && ram <= 8) {
      warns.push(tf("swarm.warn_cpu_ram", { cpu, ram, n: nBots, rec: Math.max(3, cpu * 2) }));
    }
    if (diskMbs > 0 && diskMbs < 35 && nBots > 5) {
      warns.push(tf("swarm.warn_disk_slow", { disk: diskMbs, n: nBots }));
    }
    if (nBots > 10) {
      warns.push(tf("swarm.warn_flood", { n: nBots }));
    }

    box.classList.remove("hidden", "ok", "warn");
    if (warns.length > 0) {
      box.classList.add("warn");
      box.innerHTML = warns.map((w) => `<div>⚠ ${escapeHtml(w)}</div>`).join("");
    } else {
      box.classList.add("ok");
      const mbpsU = isRuLang() ? "Мбит/с" : "Mbps";
      const netTxt = netMbps > 0 ? `${netMbps} ${mbpsU}` : t("set.bench_unmeasured", "не измерен");
      const diskTxt = diskMbs > 0 ? `${diskMbs}` : "—";
      box.textContent = `✓ ${tf("swarm.adv_ok", { n: nBots, net: netTxt, disk: diskTxt, cpu, ram })}`;
    }
  }

  // ==================== INITIALIZATION ====================
  async function init() {
    if (!api()) return;
    const data = await api().get_init_state();
    state.settings = data.settings;
    state.presets = data.presets;
    state.history = data.history || [];
    state.sysInfo = data.sys_info || state.sysInfo;
    state.i18n = data.i18n || { languages: [], dicts: {} };
    state.fonts = data.fonts || { custom_fonts: [], dir: "" };
    state.langsSig = data.i18n?.sig || "";
    state.fontsSig = data.fonts?.sig || "";

    $("#tdl-error-pill").classList.toggle("hidden", !!data.tdl_exists);

    initCustomSelect("recent-folders-cselect", [], (val) => patchSettings({ download_dir: val }));
    initCustomSelect(
      "set-lang-cselect",
      buildLangOptions(),
      (val) => patchSettings({ language: val }),
      () => refreshLanguages(false)
    );
    initCustomSelect(
      "set-session-cselect",
      getSessionOptions(),
      async (val) => {
        state.sessionStatus = {
          checked: false,
          checking: false,
          ok: false,
          broken: false,
          session_ns: val,
          error: "",
          detail: "",
        };
        await patchSettings({ session_ns: val });
        checkSessionAccount(true);
      }
    );
    initCustomSelect(
      "set-proxy-mode-cselect",
      getProxyModeOptions(),
      (val) => patchSettings({ proxy_mode: val })
    );
    initCustomSelect(
      "set-accent-cselect",
      getAccentOptions(),
      (val) => patchSettings({ accent_theme: val })
    );
    initCustomSelect(
      "set-scale-cselect",
      [
        { value: 0.85, label: "85%" },
        { value: 0.95, label: "95%" },
        { value: 1, label: "100%" },
        { value: 1.1, label: "110%" },
        { value: 1.25, label: "125%" },
        { value: 1.4, label: "140%" },
      ],
      (val) => patchSettings({ ui_scale: Number(val) })
    );
    initCustomSelect(
      "set-font-cselect",
      buildFontOptions(),
      (val) => patchSettings({ ui_font: val }),
      () => refreshFonts(false)
    );

    applySettingsToUI();
    renderHistory();
    renderSpeedSparkline();
    if ($("#upd-current-ver")) $("#upd-current-ver").textContent = `v${data.app_version || "1.1.2"}`;
    setTimeout(() => checkAppUpdates(true), 2500);
    setTimeout(() => checkSessionAccount(true), 320);
    bindEvents();
    if (!state.settings?.onboarding_dismissed) {
      setTimeout(() => openTourWelcome(), 420);
    }
  }

  async function runSwarmRecommend() {
    if (!api() || state.isDownloading) return;
    const btn = $("#btn-swarm-recommend");
    const box = $("#swarm-rec-box");
    const lbl = btn?.querySelector("span");
    const oldTxt = lbl?.textContent || "";
    if (btn) btn.disabled = true;
    if (lbl) lbl.textContent = t("swarm.set_rec_running", "Замеряем канал (~9 с)...");
    if (box) {
      box.classList.remove("hidden");
      box.textContent = t("swarm.set_rec_running", "Замеряем канал (~9 с)...");
    }
    try {
      const res = await api().recommend_swarm_bot_count();
      if (!res || !res.ok) {
        if (box) box.textContent = t("status.error", "Ошибка");
        return;
      }
      state.lastBench = res;
      state.lastBotRec = res;
      state.sysInfo = res.sys_info || state.sysInfo;
      renderSwarmAdvisory();

      const mbpsU = isRuLang() ? "Мбит/с" : "Mbps";
      const netStr = res.p90_mbps ? `${res.p90_mbps} ${mbpsU} (~${res.chan_mbs} ${isRuLang() ? "МБ/с" : "MB/s"})` : t("set.bench_unmeasured", "не измерен");
      const diskStr = res.disk_mb_s ? `~${res.disk_mb_s} ${isRuLang() ? "МБ/с" : "MB/s"}` : "—";
      if (box) {
        box.innerHTML = `
          <div class="swarm-rec-grid">
            <button type="button" class="swarm-rec-pill rec hover-spot" data-pick-bot-n="${res.recommended_bots}">
              <span>✓ ${escapeHtml(t("swarm.rec_label", "Рекомендовано"))}:</span>
              <strong class="mono">${res.recommended_bots} ${escapeHtml(t("swarm.bots_unit", "бот."))}</strong>
            </button>
            <button type="button" class="swarm-rec-pill hover-spot" data-pick-bot-n="${res.max_bots}">
              <span>⚡ ${escapeHtml(t("swarm.max_label", "Максимально"))}:</span>
              <strong class="mono">${res.max_bots} ${escapeHtml(t("swarm.bots_unit", "бот."))}</strong>
            </button>
          </div>
          <div class="muted-text mono" style="font-size:11px;">
            ${escapeHtml(isRuLang() ? "Канал (почти пик)" : "Near-peak net")}: ${escapeHtml(netStr)} • ${escapeHtml(isRuLang() ? "Диск" : "Disk")}: ${escapeHtml(diskStr)} • ${res.cpu_count} CPU / ${res.ram_gb} GB RAM
          </div>
        `;
        box.querySelectorAll("[data-pick-bot-n]").forEach((pBtn) => {
          pBtn.addEventListener("click", () => {
            const val = Number(pBtn.dataset.pickBotN) || 2;
            const tokens = ($("#set-swarm-tokens")?.value || "").split(/\r?\n/).map((x) => x.trim()).filter((x) => x.includes(":"));
            const clamped = tokens.length > 0 ? Math.min(tokens.length, Math.max(2, val)) : Math.max(2, val);
            if ($("#set-swarm-count")) $("#set-swarm-count").value = clamped;
            patchSettings({ swarm_bot_count: clamped });
            renderSwarmAdvisory();
          });
        });
      }
      showToast(t("set.bench_done_toast", "Замер скорости обновлён"));
    } finally {
      if (btn) btn.disabled = false;
      if (lbl && oldTxt) lbl.textContent = oldTxt;
    }
  }

  function markSessionBroken(reason = "") {
    const ns = state.settings?.session_ns || "default";
    state.sessionStatus = {
      checked: true,
      checking: false,
      ok: false,
      broken: true,
      session_ns: ns,
      error: t("set.sess_none", "Нет активной сессии"),
      detail: reason || "",
    };
    updateSessionStatusUI();
    refreshTourState();
  }

  async function checkSessionAccount(silent = false) {
    if (!api()) return;
    const ns = state.settings?.session_ns || "default";
    state.sessionStatus = {
      ...state.sessionStatus,
      checking: true,
      session_ns: ns,
    };
    updateSessionStatusUI();
    try {
      const res = await api().check_session_auth(ns);
      if (res?.sys_info) state.sysInfo = res.sys_info;
      const isOk = !!(res && res.ok && res.authorized);
      state.sessionStatus = {
        checked: true,
        checking: false,
        ok: isOk,
        broken: !!(res && res.broken),
        session_ns: res?.session_ns || ns,
        error: res?.error || "",
        detail: res?.detail || res?.message || "",
      };
      updateSessionStatusUI();
      refreshTourState();
      if (!silent) {
        if (isOk) {
          showToast(res.message || t("set.check_account_ok", "Доступ к аккаунту подтверждён"));
        } else {
          showToast(res?.error || t("set.sess_none", "Нет активной сессии"));
        }
      }
    } catch (_) {
      state.sessionStatus = {
        checked: true,
        checking: false,
        ok: false,
        broken: true,
        session_ns: ns,
        error: t("set.sess_none", "Нет активной сессии"),
        detail: "",
      };
      updateSessionStatusUI();
      if (!silent) showToast(t("set.sess_none", "Нет активной сессии"));
    }
  }

  function updateSessionStatusUI() {
    const s = state.settings;
    if (!s) return;
    const ns = s.session_ns || "default";
    const isIndep = ns === "martg";
    const hasIndep = !!state.sysInfo?.has_independent_session;
    const hasShared = !!state.sysInfo?.has_default_session;
    const hasDb = isIndep ? hasIndep : hasShared;
    const st = state.sessionStatus || {};
    const stForCurrent = (st.session_ns || ns) === ns;

    const pill = $("#session-state-pill");
    const desc = $("#session-status-desc");
    const qrBtn = $("#btn-qr-login");
    const checkBtn = $("#btn-check-account");

    // In shared mode: hide login button, show only "Проверить аккаунт".
    // In independent mode: show "Вход по QR" and "Проверить аккаунт".
    if (qrBtn) qrBtn.classList.toggle("hidden", !isIndep);
    if (checkBtn) {
      checkBtn.disabled = !!(st.checking && stForCurrent) || !!state.isDownloading;
      const lbl = checkBtn.querySelector("span");
      if (lbl) {
        lbl.textContent = (st.checking && stForCurrent)
          ? t("set.check_account_running", "Проверяем...")
          : t("set.check_account_btn", "Проверить аккаунт");
      }
    }

    const isChecking = !!(st.checking && stForCurrent);
    const isVerifiedOk = stForCurrent && st.checked ? !!st.ok : hasDb;

    if (pill) {
      if (isChecking) {
        pill.textContent = t("set.sess_checking", "Проверяем сессию...");
        pill.className = "status-pill";
      } else if (!isVerifiedOk || !hasDb) {
        pill.textContent = t("set.sess_none", "Нет активной сессии");
        pill.className = "status-pill err";
      } else if (isIndep) {
        pill.textContent = t("set.sess_active_indep", "Сессия активна • Отдельная (MarTg)");
        pill.className = "status-pill ok";
      } else {
        pill.textContent = t("set.sess_active_shared", "Сессия активна • Прямая (общая)");
        pill.className = "status-pill ok";
      }
    }

    if (desc) {
      if (isChecking) {
        desc.textContent = t("set.sess_desc_checking", "Проверяем доступ к серверам Telegram...");
      } else if (!hasDb || !isVerifiedOk) {
        if (stForCurrent && st.broken && st.detail) {
          desc.textContent = st.detail;
        } else if (isIndep) {
          desc.textContent = t("set.sess_desc_missing_indep", "Отдельная сессия MarTg не подключена или сброшена. Нажмите «Вход по QR» для авторизации.");
        } else {
          desc.textContent = t("set.sess_desc_missing_shared", "Общая сессия Telegram (tdl) не найдена или сброшена. Проверьте аккаунт или переключитесь на «Отдельную» для входа по QR.");
        }
      } else if (isIndep) {
        desc.textContent = t("set.sess_desc_active_indep", "Используется отдельная сессия MarTg — без конфликтов с открытым Telegram Desktop.");
      } else {
        desc.textContent = t("set.sess_desc_active_shared", "Используется прямая (общая) сессия Telegram. При одновременной работе в Desktop возможны блокировки файла.");
      }
    }
  }

  function applySettingsToUI() {
    const s = state.settings;
    if (!s) return;

    document.body.classList.toggle("gfx-simple", s.graphics_mode === "simple");
    document.body.classList.toggle("gfx-full", s.graphics_mode !== "simple");
    document.body.classList.remove("accent-coral", "accent-ice", "accent-emerald", "accent-violet", "accent-amber", "accent-mono", "accent-cyan", "accent-rose", "accent-lime", "accent-mint");
    document.body.classList.add(`accent-${s.accent_theme || "coral"}`);

    document.documentElement.style.zoom = String(s.ui_scale || 1);

    $("#current-folder-label").textContent = folderTail(s.download_dir);
    $("#current-folder-label").title = s.download_dir;

    const recOpts = (s.recent_dirs || [s.download_dir]).map((d) => ({
      value: d,
      label: folderTail(d),
    }));
    state.cselects.get("recent-folders-cselect")?.setOptions(recOpts, s.download_dir);
    state.cselects.get("set-lang-cselect")?.setOptions(buildLangOptions(), s.language || "ru");
    state.cselects.get("set-session-cselect")?.setValue(s.session_ns || "default");
    state.cselects.get("set-proxy-mode-cselect")?.setValue(s.proxy_mode || "none");
    state.cselects.get("set-accent-cselect")?.setValue(s.accent_theme || "coral");
    state.cselects.get("set-scale-cselect")?.setValue(Number(s.ui_scale || 1));
    state.cselects.get("set-font-cselect")?.setOptions(buildFontOptions(), s.ui_font || "inter");
    applyFont(s.ui_font || "inter");

    applyLanguage(s.language || "ru");

    setSourceMode(s.last_source_mode || "saved", false);
    $("#chat-id-input").value = s.last_chat_id || "";
    $("#custom-count-input").value = s.last_export_count || 50;
    syncCountPresetButtons(s.last_export_count || 50);
    $("#chk-group-links").checked = !!s.group_links;

    updateSessionStatusUI();

    // Proxy fields visibility
    const pm = s.proxy_mode || "none";
    $("#proxy-fields-wrap").classList.toggle("hidden", pm === "none");
    $("#set-proxy-host").value = s.proxy_host || "127.0.0.1";
    $("#set-proxy-port").value = s.proxy_port || 1080;
    $("#set-proxy-user").value = s.proxy_user || "";
    $("#set-proxy-pass").value = s.proxy_pass || "";
    $("#set-proxy-secret").value = s.proxy_secret || "";
    $("#proxy-auth-wrap").classList.toggle("hidden", pm === "tgws" || pm === "mtproto");
    $("#proxy-pass-wrap").classList.toggle("hidden", pm === "tgws" || pm === "mtproto");
    $("#proxy-secret-wrap").classList.toggle("hidden", pm !== "mtproto");

    $("#set-download-dir").value = s.download_dir;
    $("#set-auto-heal").checked = !!s.auto_heal_stall;
    if ($("#set-realtime-opt")) $("#set-realtime-opt").checked = s.realtime_speed_opt !== false;
    if ($("#set-swarm-enabled")) $("#set-swarm-enabled").checked = s.swarm_enabled !== false;
    try { localStorage.setItem("martg_accent", s.accent_theme || "coral"); } catch (_) {}
    const swMode = s.swarm_mode || "spread";
    $$("[data-swarm-mode]").forEach((b) => {
      b.classList.toggle("active", b.dataset.swarmMode === swMode);
    });
    const botTokens = s.swarm_bots || [];
    const swarmCnt = Number(s.swarm_bot_count || 0) || Math.max(2, botTokens.length);
    if ($("#set-swarm-count")) $("#set-swarm-count").value = Math.max(2, swarmCnt);
    if ($("#btn-swarm-use-all")) {
      const allLbl = t("swarm.set_use_all", "Все");
      $("#btn-swarm-use-all").textContent = botTokens.length > 0 ? `${allLbl} (${botTokens.length})` : allLbl;
    }
    if ($("#set-swarm-group")) $("#set-swarm-group").value = s.swarm_group_invite || s.swarm_group_id || "";
    if ($("#set-swarm-clean")) $("#set-swarm-clean").checked = s.swarm_auto_clean !== false;
    if ($("#set-swarm-tokens")) $("#set-swarm-tokens").value = botTokens.join("\n");
    renderSwarmAdvisory();
    renderHotkeysCheatSheet();
    $("#set-subfolder").checked = !!s.subfolder_by_source;
    $("#set-skip-same").checked = !!s.skip_same;
    $("#set-auto-continue").checked = !!s.auto_continue;
    $("#set-takeout").checked = !!s.takeout;
    $("#set-open-finish").checked = !!s.open_folder_on_finish;
    $("#set-sound-finish").checked = !!s.sound_on_finish;

    $$(".gfx-card").forEach((b) => {
      b.classList.toggle("active", b.dataset.gfx === (s.graphics_mode || "full"));
    });
    updateDownloadLockUI();
  }

  function updateDownloadLockUI() {
    const locked = state.isDownloading;
    $("#sec-network")?.classList.toggle("section-locked", locked);
  }

  async function patchSettings(patch) {
    if (!api()) return;
    if (state.isDownloading) {
      const blocked = ["proxy_mode", "proxy_host", "proxy_port", "proxy_secret", "session_ns"];
      if (blocked.some((k) => k in patch)) {
        showToast(t("dock.stop_first", "Сначала остановите текущую загрузку"));
        return;
      }
    }
    const netChanged = ["proxy_mode", "proxy_host", "proxy_port", "proxy_user", "proxy_pass", "proxy_secret", "session_ns"]
      .some((k) => k in patch);
    state.settings = await api().save_settings_data(patch);
    if ("session_ns" in patch) {
      try { state.sysInfo = await api().get_system_info(); } catch (_) {}
    }
    applySettingsToUI();
    if (netChanged) {
      state.chatsCache = [];
      const pm = state.settings?.proxy_mode || "none";
      if (!state.isDownloading) {
        if (pm !== "none" && state.settings?.proxy_host) {
          $("#proxy-test-status").textContent = t("set.proxy_checking", "Проверяем пинг до Telegram...");
          api().test_proxy_connection().then((r) => {
            $("#proxy-test-status").textContent = r?.ok ? r.message : `${t("status.error", "Ошибка")}: ${r?.error || ""}`;
          }).catch(() => {});
        } else {
          $("#proxy-test-status").textContent = "";
        }
        renderSwarmAdvisory();
      }
    }
  }

  // ==================== TABS & ZEN SCROLL ====================
  function switchTab(tabName) {
    if (state.currentTab === tabName) return;
    const prevIdx = TAB_ORDER.indexOf(state.currentTab);
    const nextIdx = TAB_ORDER.indexOf(tabName);
    const dirClass = nextIdx >= prevIdx ? "enter-right" : "enter-left";
    state.currentTab = tabName;

    if (tabName !== "downloads" && tabName !== "details") {
      document.body.classList.remove("zen-mode", "zen-details");
    } else {
      updateZenMode();
    }

    $$(".nav-pill").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
    $$(".tab-pane").forEach((p) => {
      p.classList.remove("active", "enter-left", "enter-right");
      if (p.id === `tab-${tabName}`) {
        p.classList.add("active");
        if (!document.body.classList.contains("gfx-simple")) {
          void p.offsetWidth;
          p.classList.add(dirClass);
        }
      }
    });
    if (tabName === "details") renderSpeedSparkline();
    if (tabName === "settings") {
      refreshFonts(false);
      refreshLanguages(false);
    }
  }

  function updateZenMode() {
    if (state.currentTab === "downloads") {
      document.body.classList.remove("zen-details");
      document.body.classList.toggle("zen-mode", $("#tab-downloads").scrollTop > 130);
      return;
    }
    if (state.currentTab === "details") {
      const det = $("#tab-details");
      const collapseTop = det.scrollTop > 130;
      const inSpacer = det.scrollHeight - det.clientHeight > 80 &&
        det.scrollTop > Math.max(180, det.scrollHeight - det.clientHeight * 1.45);
      document.body.classList.toggle("zen-details", collapseTop && !inSpacer);
      document.body.classList.toggle("zen-mode", inSpacer);
      return;
    }
    document.body.classList.remove("zen-mode", "zen-details");
  }

  function setSourceMode(mode, save = true) {
    $$(".seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
    const isLinks = mode === "links";
    const isChat = mode === "chat";
    $("#chat-controls").classList.toggle("hidden", isLinks);
    $("#links-controls").classList.toggle("hidden", !isLinks);
    $("#files-card").classList.toggle("hidden", isLinks);
    $("#saved-hint").classList.toggle("hidden", mode !== "saved");
    $("#chat-id-wrap").classList.toggle("hidden", !isChat);

    updateActionButtonLabel();
    if (save && state.settings) {
      state.settings.last_source_mode = mode;
      api().save_settings_data({ last_source_mode: mode });
    }
  }

  function syncCountPresetButtons(val) {
    $$(".count-presets .chip-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.count) === Number(val));
    });
  }

  // ==================== FILES & ARCHIVE GROUPING ====================
  function isArchive(name) {
    return /\.(zip|rar|7z|tar|gz|xz|z\d{2,3}|r\d{2,3}|\d{3})$/i.test(name);
  }

  function isVideo(name) {
    return /\.(mp4|mkv|avi|mov|webm)$/i.test(name);
  }

  function getFilteredItems() {
    const tokens = $("#file-search").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const list = state.items.filter((it) => {
      if (state.activeFilter === "archive" && !isArchive(it.file)) return false;
      if (state.activeFilter === "video" && !isVideo(it.file)) return false;
      if (state.activeFilter === "missing" && it.on_disk) return false;
      if (tokens.length > 0) {
        const hay = `${it.file} ${it.group || ""} ${it.text || ""}`.toLowerCase();
        for (const tok of tokens) {
          if (!hay.includes(tok)) return false;
        }
      }
      return true;
    });

    if (tokens.length > 0) {
      return [...list].sort((a, b) =>
        a.file.localeCompare(b.file, undefined, { numeric: true, sensitivity: "base" })
      );
    }
    return list;
  }

  function renderFiles() {
    const visible = getFilteredItems();
    const container = $("#files-container");
    const empty = $("#files-empty");

    if (state.items.length === 0) {
      empty.classList.remove("hidden");
      container.innerHTML = "";
      updateSummaryAndWarnings();
      return;
    }

    empty.classList.add("hidden");
    const frag = document.createDocumentFragment();

    visible.forEach((it) => {
      const checked = state.checkedIds.has(it.id);
      const row = document.createElement("div");
      row.className = `file-row${checked ? " checked" : ""}`;
      row.innerHTML = `
        <span class="custom-chk">${CHECK_SVG}</span>
        <div class="file-name-wrap">
          <div class="file-name" title="${escapeHtml(it.file)}">${escapeHtml(it.file)}</div>
          ${it.text ? `<div class="file-caption">${escapeHtml(it.text)}</div>` : ""}
        </div>
        ${it.group ? `<button type="button" class="group-tag hover-spot" data-group="${escapeHtml(it.group)}" title="${escapeHtml(t("files.group_tip", "Выбрать всю группу архива / альбома"))}">${escapeHtml(it.group)}</button>` : "<span></span>"}
        <span class="file-size mono">${it.size > 0 ? formatSize(it.size) : "—"}</span>
        <span class="disk-badge ${it.on_disk ? "done" : "ready"}">${it.on_disk ? escapeHtml(t("files.on_disk", "На диске")) : escapeHtml(t("files.ready", "К загрузке"))}</span>
      `;

      row.addEventListener("click", (e) => {
        if (e.target.closest(".group-tag")) return;
        if (state.checkedIds.has(it.id)) {
          state.checkedIds.delete(it.id);
          row.classList.remove("checked");
        } else {
          state.checkedIds.add(it.id);
          row.classList.add("checked");
        }
        updateSummaryAndWarnings();
      });

      const grpBtn = row.querySelector(".group-tag");
      if (grpBtn) {
        grpBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          const gName = grpBtn.dataset.group;
          const mates = state.items.filter((x) => x.group === gName);
          const allChecked = mates.every((x) => state.checkedIds.has(x.id));
          mates.forEach((x) => {
            if (allChecked) state.checkedIds.delete(x.id);
            else state.checkedIds.add(x.id);
          });
          renderFiles();
        });
      }

      frag.appendChild(row);
    });

    container.innerHTML = "";
    container.appendChild(frag);
    updateSummaryAndWarnings();
  }

  function updateSummaryAndWarnings() {
    const selected = state.items.filter((i) => state.checkedIds.has(i.id));
    const selBytes = selected.reduce((acc, i) => acc + (i.size || 0), 0);

    $("#files-summary").textContent = tf("files.summary_fmt", {
      tot: state.items.length,
      sel: selected.length,
      size: formatSize(selBytes),
    });

    const selectedGroups = new Set(selected.filter((x) => x.group_type === "archive" && x.group).map((x) => x.group));
    const missingNames = [];
    selectedGroups.forEach((g) => {
      state.items.forEach((x) => {
        if (x.group === g && !state.checkedIds.has(x.id)) {
          missingNames.push(x.file);
        }
      });
    });

    const warnEl = $("#archive-warning");
    if (missingNames.length > 0) {
      warnEl.textContent = tf("files.missing_parts_fmt", {
        n: missingNames.length,
        names: missingNames.slice(0, 4).join(", "),
        more: missingNames.length > 4 ? "…" : "",
      });
      warnEl.classList.remove("hidden");
    } else {
      warnEl.classList.add("hidden");
    }

    updateActionButtonLabel();
  }

  function updateActionButtonLabel() {
    const mode = state.settings?.last_source_mode || "saved";
    if (mode === "links") {
      $("#btn-start-label").textContent = t("dock.download_links", "Скачать по ссылкам");
      if (!state.isDownloading) {
        $("#dock-status-text").textContent = t("dock.ready_links", "Готово к загрузке по ссылкам");
        $("#dock-sub-text").textContent = t("dock.sub_links", "Вставьте ссылки на посты и нажмите «Скачать по ссылкам»");
        $("#dock-progress-fill").style.width = "0%";
        $("#dock-eta-pill").classList.add("hidden");
        $("#dock-anomaly-pill").classList.add("hidden");
      }
    } else {
      const selected = state.items.filter((i) => state.checkedIds.has(i.id));
      const selBytes = selected.reduce((acc, i) => acc + (i.size || 0), 0);
      const weightText = selBytes > 0 ? ` • ${formatSize(selBytes)}` : "";
      $("#btn-start-label").textContent = tf("dock.download_count_fmt", { n: selected.length, weight: weightText });

      if (!state.isDownloading) {
        $("#dock-progress-fill").style.width = "0%";
        $("#dock-eta-pill").classList.add("hidden");
        $("#dock-anomaly-pill").classList.add("hidden");
        if (selected.length > 0) {
          $("#dock-status-text").textContent = tf("dock.selected_fmt", { n: selected.length });
          $("#dock-sub-text").textContent = tf("dock.to_dl_fmt", { size: formatSize(selBytes) });
        } else if (state.items.length > 0) {
          $("#dock-status-text").textContent = t("dock.ready", "Готово к загрузке");
          $("#dock-sub-text").textContent = tf("dock.sub_list_fmt", { n: state.items.length });
        } else {
          $("#dock-status-text").textContent = t("dock.ready", "Готово к загрузке");
          $("#dock-sub-text").textContent = t("dock.sub_default", "Выберите файлы и нажмите «Скачать»");
        }
      }
    }
  }

  // ==================== FETCH & CHAT PICKER ====================
  async function fetchFiles() {
    const mode = state.settings?.last_source_mode || "saved";
    const chatId = $("#chat-id-input").value.trim();
    const count = Math.max(1, Math.min(5000, Number($("#custom-count-input").value) || 50));
    $("#custom-count-input").value = count;
    syncCountPresetButtons(count);

    const btn = $("#btn-fetch");
    btn.disabled = true;
    btn.querySelector(".btn-label").textContent = t("src.fetching", "Загрузка...");
    $("#files-summary").textContent = t("files.fetching_summary", "Получаем список файлов и размеры из Telegram...");

    try {
      const res = await api().export_messages(mode, chatId, count);
      if (!res.ok) {
        if (res.session_broken) markSessionBroken(res.error);
        showToast(res.error || t("files.fetch_err", "Ошибка получения списка"));
        $("#files-summary").textContent = res.error || t("files.fetch_fail", "Не удалось загрузить список");
        return;
      }
      state.items = res.items || [];
      state.checkedIds.clear();
      renderFiles();
      showToast(tf("files.loaded_toast", { n: state.items.length }));
      refreshTourState();
    } finally {
      btn.disabled = false;
      btn.querySelector(".btn-label").textContent = t("src.fetch", "Загрузить список");
    }
  }

  async function openChatsModal(pickerMode = "chat") {
    state.chatPickerMode = pickerMode === "swarm" ? "swarm" : "chat";
    const titleEl = $("#modal-chats .modal-head h3");
    if (titleEl) {
      titleEl.textContent = state.chatPickerMode === "swarm"
        ? t("modal.swarm_groups_title", "Выбор группы-буфера")
        : t("modal.chats_title", "Выбор чата или канала");
    }
    $("#modal-chats").classList.remove("hidden");
    $("#chat-modal-search").value = "";
    $("#chat-modal-search").focus();
    if (state.chatsCache.length === 0) {
      await loadChatsList();
    } else {
      renderChatsModal();
    }
  }

  async function loadChatsList() {
    $("#chat-modal-status").textContent = t("modal.chats_loading", "Загрузка ваших чатов и каналов...");
    $("#chat-modal-list").innerHTML = "";
    const res = await api().list_chats();
    if (!res.ok) {
      if (res.session_broken) markSessionBroken(res.error);
      $("#chat-modal-status").textContent = res.error || t("modal.chats_err", "Ошибка загрузки чатов");
      return;
    }
    state.chatsCache = res.chats || [];
    $("#chat-modal-status").textContent = tf("modal.chats_found", { n: state.chatsCache.length });
    renderChatsModal();
  }

  function formatSwarmChatId(c) {
    const raw = String(c.id || "").trim();
    if (!raw || raw.startsWith("-")) return raw;
    const tp = String(c.type || "").toLowerCase();
    if (tp.includes("group") && !tp.includes("super")) return `-${raw}`;
    return `-100${raw}`;
  }

  function renderChatsModal() {
    const q = $("#chat-modal-search").value.trim().toLowerCase();
    const listEl = $("#chat-modal-list");
    listEl.innerHTML = "";
    let filtered = state.chatsCache.filter((c) => {
      if (state.chatPickerMode === "swarm") {
        const tp = String(c.type || "").toLowerCase();
        if (!tp.includes("group") && !tp.includes("channel")) return false;
      }
      if (!q) return true;
      return `${c.name} ${c.id} ${c.username} ${c.type}`.toLowerCase().includes(q);
    });

    filtered.forEach((c) => {
      const row = document.createElement("div");
      row.className = "chat-pick-row hover-spot";
      row.innerHTML = `
        <div class="chat-pick-main">
          <div class="chat-pick-name" title="${escapeHtml(c.name)}">${escapeHtml(c.name)}</div>
          <div class="chat-pick-sub muted-text mono">${escapeHtml(c.type)} ${c.username ? "• @" + escapeHtml(c.username) : ""}</div>
        </div>
        <span class="chat-pick-id mono muted-text">${escapeHtml(c.id)}</span>
      `;
      row.addEventListener("click", async () => {
        if (state.chatPickerMode === "swarm") {
          const gid = formatSwarmChatId(c);
          if ($("#set-swarm-group")) $("#set-swarm-group").value = gid;
          await patchSettings({ swarm_group_invite: gid, swarm_group_id: gid });
          $("#modal-chats").classList.add("hidden");
          showToast(tf("modal.swarm_group_picked", { name: c.name }, `Выбрана группа для роя: ${c.name}`));
          refreshTourState();
          return;
        }
        $("#chat-id-input").value = c.id;
        await patchSettings({ last_chat_id: c.id, last_chat_name: c.name });
        $("#modal-chats").classList.add("hidden");
        showToast(tf("modal.chat_picked", { name: c.name }));
        refreshTourState();
      });
      listEl.appendChild(row);
    });
  }

  // ==================== QR LOGIN & DESKTOP BYPASS ====================
  async function importDesktopSession(userId = "") {
    const passEl = $("#desktop-passcode-input");
    const passcode = passEl ? passEl.value : "";
    const accRow = $("#desktop-accounts-row");
    const accList = $("#desktop-accounts-list");
    if (accRow && !userId) accRow.classList.add("hidden");
    showToast(t("set.desktop_importing", "Импортируем сессию из Telegram Desktop..."));
    $("#qr-status-text").textContent = t("set.desktop_importing", "Импортируем сессию из Telegram Desktop...");
    const res = await api().import_desktop_session(passcode, userId || "");
    if (res.ok) {
      clearInterval(state.qrPollTimer);
      state.sysInfo = res.sys_info || state.sysInfo;
      state.sessionStatus = {
        checked: true,
        checking: false,
        ok: true,
        broken: false,
        session_ns: "martg",
        error: "",
        detail: "",
      };
      state.settings = (await api().get_init_state()).settings;
      state.chatsCache = [];
      if (accRow) accRow.classList.add("hidden");
      applySettingsToUI();
      $("#modal-qr").classList.add("hidden");
      showToast(t("set.desktop_done", "Сессия успешно импортирована из Telegram Desktop!"));
      refreshTourState();
      return;
    }
    if (res.needs_user_choice && Array.isArray(res.accounts) && res.accounts.length > 0) {
      $("#modal-qr").classList.remove("hidden");
      if (accRow && accList) {
        accList.innerHTML = "";
        res.accounts.forEach((uid) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "chip-btn hover-spot mono";
          btn.textContent = `ID: ${uid}`;
          btn.addEventListener("click", () => importDesktopSession(uid));
          accList.appendChild(btn);
        });
        accRow.classList.remove("hidden");
      }
    }
    if (res.needs_passcode) {
      $("#modal-qr").classList.remove("hidden");
      $("#desktop-passcode-row").classList.remove("hidden");
      $("#desktop-passcode-input").focus();
    }
    $("#qr-status-text").textContent = res.error || t("status.error", "Ошибка");
    showToast(res.error || t("status.error", "Ошибка"));
  }

  let lastQrSig = "";
  function renderQrSvg(matrix) {
    if (!matrix || !matrix.length) return;
    const h = matrix.length;
    const w = matrix[0].length;
    const sig = `${w}x${h}:${matrix.map((r) => r.join("")).join("")}`;
    if (sig === lastQrSig) return;
    lastQrSig = sig;

    // 7x7 finder corners + format info + timing lines sit inside 2-module quiet zone (coords [2..])
    const m = 2;
    const isInFinderEye = (r, c) =>
      (r >= m + 2 && r <= m + 4 && c >= m + 2 && c <= m + 4) ||
      (r >= m + 2 && r <= m + 4 && c >= w - m - 5 && c <= w - m - 3) ||
      (r >= h - m - 5 && r <= h - m - 3 && c >= m + 2 && c <= m + 4);
    const isStructuralZone = (r, c) => {
      if (r <= m + 8 && c <= m + 8) return true; // Top-left finder + format
      if (r <= m + 8 && c >= w - m - 9) return true; // Top-right finder + format
      if (r >= h - m - 9 && c <= m + 8) return true; // Bottom-left finder + format
      if (r === m + 6 || c === m + 6) return true; // Timing patterns
      if (w >= 29 && r >= h - m - 9 && r <= h - m - 5 && c >= w - m - 9 && c <= w - m - 5) return true; // Alignment pattern
      return false;
    };
    const isAccentDataPixel = (r, c) => {
      if (isStructuralZone(r, c)) return false;
      const hash = (((r * 131) + (c * 977) + ((r ^ c) * 53) + (w * 17)) >>> 0) % 100;
      return hash < 24;
    };

    let accentRects = "";
    let lightRects = "";
    for (let r = 0; r < h; r++) {
      for (let c = 0; c < w; c++) {
        if (!matrix[r][c]) continue;
        const tag = `<rect x="${(c + 0.05).toFixed(2)}" y="${(r + 0.05).toFixed(2)}" width="0.90" height="0.90" rx="0.26"/>`;
        if (isInFinderEye(r, c) || isAccentDataPixel(r, c)) {
          accentRects += tag;
        } else {
          lightRects += tag;
        }
      }
    }

    $("#qr-svg-wrap").innerHTML = `
      <svg class="qr-svg" viewBox="0 0 ${w} ${h}" shape-rendering="geometricPrecision" aria-label="Telegram QR">
        <g fill="#f4f7fc">${lightRects}</g>
        <g fill="var(--accent)">${accentRects}</g>
      </svg>
    `;
  }

  async function openQrModal() {
    $("#modal-qr").classList.remove("hidden");
    lastQrSig = "";
    $("#qr-svg-wrap").innerHTML = `<span class="muted-text">•••</span>`;
    $("#qr-2fa-row").classList.add("hidden");
    $("#desktop-passcode-row").classList.add("hidden");
    $("#qr-status-text").textContent = t("modal.qr_gen", "Генерируем QR-код...");
    const res = await api().start_qr_login();
    if (!res.ok) {
      $("#qr-status-text").textContent = res.error || t("status.error", "Ошибка");
      return;
    }
    clearInterval(state.qrPollTimer);
    state.qrPollTimer = setInterval(pollQrLogin, 350);
  }

  async function pollQrLogin() {
    const st = await api().get_qr_login_state();
    $("#qr-status-text").textContent = st.status || t("modal.qr_wait", "Ожидание...");
    if (st.qr_matrix) {
      renderQrSvg(st.qr_matrix);
    }
    const wasHidden = $("#qr-2fa-row").classList.contains("hidden");
    $("#qr-2fa-row").classList.toggle("hidden", !st.needs_2fa);
    if (st.needs_2fa && wasHidden) {
      setTimeout(() => $("#qr-2fa-input")?.focus(), 40);
    }
    if (st.done) {
      clearInterval(state.qrPollTimer);
      state.sysInfo.has_independent_session = true;
      state.sessionStatus = {
        checked: true,
        checking: false,
        ok: true,
        broken: false,
        session_ns: "martg",
        error: "",
        detail: "",
      };
      state.settings = (await api().get_init_state()).settings;
      state.chatsCache = [];
      applySettingsToUI();
      $("#modal-qr").classList.add("hidden");
      showToast(t("modal.qr_done", "Независимая сессия Telegram подключена"));
      refreshTourState();
    } else if (st.error) {
      clearInterval(state.qrPollTimer);
      $("#qr-status-text").textContent = `${t("status.error", "Ошибка")}: ${st.error}`;
    }
  }

  // ==================== DOWNLOAD, ARCHIVE CHECK MODAL, SPARKLINE & PULSE ====================
  function openArchivePromptModal(payload, check) {
    state.pendingArchivePayload = payload;
    const groupsEl = $("#archive-prompt-groups");
    groupsEl.innerHTML = "";
    (check.groups || []).forEach((g) => {
      const pill = document.createElement("div");
      pill.className = `archive-group-pill${g.complete ? "" : " incomplete"}`;
      const statusTxt = g.complete
        ? t("arc.complete_badge", "Комплект полный")
        : t("arc.incomplete_badge", "Не хватает частей");
      pill.innerHTML = `
        <div style="min-width:0;flex:1;">
          <div style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(g.stem)} <span class="muted-text mono">(${escapeHtml(g.kind)})</span></div>
          <div class="muted-text mono" style="font-size:11px;">${escapeHtml(tf("hist.files_count", { n: g.count }))} • ${escapeHtml(formatSize(g.total_bytes))}</div>
        </div>
        <span class="task-status ${g.complete ? "done" : "paused"}">${escapeHtml(statusTxt)}</span>
      `;
      groupsEl.appendChild(pill);
    });

    const warnBox = $("#archive-prompt-warnings");
    const warns = check.warnings || [];
    if (warns.length > 0) {
      warnBox.textContent = "⚠ " + warns.join("  •  ");
      warnBox.classList.remove("hidden");
    } else {
      warnBox.classList.add("hidden");
    }

    $("#archive-extractor-info").textContent = check.extractor_label
      ? `${t("arc.extractor_used", "Распаковщик")}: ${check.extractor_label}`
      : "";

    const chkUnpack = $("#chk-arc-unpack");
    const chkDel = $("#chk-arc-delete");
    chkUnpack.checked = !!check.can_extract;
    chkDel.checked = false;
    chkDel.disabled = !chkUnpack.checked;
    $("#arc-delete-row").style.opacity = chkUnpack.checked ? "1" : "0.45";
    $("#arc-dest-input").value = "";
    $("#btn-arc-reset-dest").classList.add("hidden");
    $("#btn-arc-pick-dest").disabled = !chkUnpack.checked;
    $("#arc-dest-wrap").style.opacity = chkUnpack.checked ? "1" : "0.45";
    if ($("#arc-password-input")) {
      $("#arc-password-input").value = "";
      $("#arc-password-input").disabled = !chkUnpack.checked;
    }
    if ($("#arc-pass-wrap")) $("#arc-pass-wrap").style.opacity = chkUnpack.checked ? "1" : "0.45";

    $("#modal-archive-prompt").classList.remove("hidden");
  }

  async function launchDownloadPayload(payload) {
    const s = state.settings || {};
    if (s.swarm_enabled) {
      const nBots = Math.max(1, Number(s.swarm_bot_count || 1));
      const cpu = Number(state.sysInfo?.cpu_count || 4);
      const maxBots = Number(state.lastBotRec?.max_bots || Math.max(6, Math.min(cpu * 3, 12)));
      if (nBots > maxBots) {
        showToast(tf("swarm.warn_lag_many", { n: nBots, max: maxBots }, `Ботов слишком много (${nBots} при макс. ${maxBots}) — возможны лаги интернета и высокий пинг. Закройте Discord и онлайн-игры.`));
      }
    }
    const res = await api().start_download(payload);
    if (!res.ok) {
      showToast(res.error || t("dock.start_err", "Не удалось запустить загрузку"));
      return;
    }
    beginDownloadTracking();
  }

  async function startDownload() {
    if (state.isDownloading) {
      showToast(t("dock.stop_first", "Сначала остановите текущую загрузку"));
      return;
    }

    const mode = state.settings?.last_source_mode || "saved";
    let payload = null;
    if (mode === "links") {
      const links = $("#links-input").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      if (links.length === 0) {
        showToast(t("dock.need_links", "Вставьте хотя бы одну ссылку t.me/..."));
        return;
      }
      payload = { mode: "links", links };
    } else {
      const selectedIds = Array.from(state.checkedIds);
      if (selectedIds.length === 0) {
        showToast(t("dock.need_files", "Отметьте файлы для скачивания"));
        return;
      }
      payload = { mode, chat_id: $("#chat-id-input").value.trim(), selected_ids: selectedIds };

      const check = await api().inspect_selected_archives(mode, payload.chat_id, selectedIds);
      if (check && check.has_archives) {
        openArchivePromptModal(payload, check);
        return;
      }
    }

    await launchDownloadPayload(payload);
  }

  function renderSpeedSparkline() {
    const linePath = $("#spark-line-path");
    const fillPath = $("#spark-fill-path");
    const peakEl = $("#sparkline-peak");
    if (!linePath || !fillPath) return;

    const pts = state.speedHistory;
    if (pts.length < 2) {
      linePath.setAttribute("d", "M0,44 L360,44");
      fillPath.setAttribute("d", "M0,44 L360,44 L360,48 L0,48 Z");
      if (peakEl) peakEl.textContent = `${t("det.spark_peak", "Пик")}: —`;
      state.lastSparkPts = [];
      hideSparkHover();
      return;
    }
    const w = 360;
    const h = 44;
    const winPeak = Math.max(1024, ...pts.map((p) => p.spd || 0));
    const absPeak = Math.max(Number(state.sessionPeakBps || 0), winPeak);
    if (peakEl) peakEl.textContent = `${t("det.spark_peak", "Пик")}: ${formatSpeed(absPeak)}`;
    const coords = pts.map((p, i) => {
      const x = (i / (pts.length - 1)) * w;
      const y = h - 4 - ((p.spd || 0) / winPeak) * (h - 9);
      return { x, y, spd: p.spd || 0, ts: p.ts || Date.now() };
    });
    state.lastSparkPts = coords;
    const d = coords.map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(" ");
    linePath.setAttribute("d", d);
    fillPath.setAttribute("d", `${d} L${w},48 L0,48 Z`);
  }

  function hideSparkHover() {
    $("#spark-hover-line")?.classList.add("hidden");
    $("#spark-hover-dot")?.classList.add("hidden");
    $("#spark-hover-tip")?.classList.add("hidden");
  }

  function updateSparkHover(clientX) {
    const svg = $("#speed-sparkline-svg");
    const pts = state.lastSparkPts || [];
    if (!svg || pts.length < 2) {
      hideSparkHover();
      return;
    }
    const rect = svg.getBoundingClientRect();
    if (!rect.width) return;
    const relX = Math.max(0, Math.min(rect.width, clientX - rect.left));
    const viewX = (relX / rect.width) * 360;
    let best = pts[0];
    let bestDist = Infinity;
    for (const pt of pts) {
      const d = Math.abs(pt.x - viewX);
      if (d < bestDist) {
        bestDist = d;
        best = pt;
      }
    }
    const line = $("#spark-hover-line");
    const dot = $("#spark-hover-dot");
    const tip = $("#spark-hover-tip");
    if (!line || !dot || !tip) return;
    line.setAttribute("x1", best.x.toFixed(1));
    line.setAttribute("x2", best.x.toFixed(1));
    line.classList.remove("hidden");
    dot.setAttribute("cx", best.x.toFixed(1));
    dot.setAttribute("cy", best.y.toFixed(1));
    dot.classList.remove("hidden");

    const secAgo = Math.max(0, Math.round((Date.now() - (best.ts || Date.now())) / 1000));
    const timeLbl = secAgo <= 1 ? t("det.spark_now", "сейчас") : tf("det.spark_ago_fmt", { sec: secAgo });
    tip.textContent = `${formatSpeed(best.spd)} • ${timeLbl}`;
    const pctLeft = Math.max(12, Math.min(88, (best.x / 360) * 100));
    tip.style.left = `${pctLeft.toFixed(1)}%`;
    tip.classList.remove("hidden");
  }

  function beginDownloadTracking(isUnpackOnly = false) {
    state.isDownloading = true;
    if (!isUnpackOnly) {
      state.speedHistory = [];
      state.sessionPeakBps = 0;
      renderSpeedSparkline();
      state.taskDomMap.clear();
      state.lastTaskKeysSig = "";
      $("#details-tasks-list").innerHTML = "";
    }
    document.body.classList.add("is-downloading");
    updateDownloadLockUI();
    $("#btn-start-dl").disabled = true;
    $("#btn-fetch").disabled = true;
    $("#btn-stop").classList.toggle("hidden", !!isUnpackOnly);
    $("#dock-eta-pill").classList.remove("hidden");

    startPollingDownload();
  }

  function startPollingDownload() {
    clearInterval(state.dlPollTimer);
    pollDownloadState();
    const intervalMs = state.isSleeping ? 1500 : 250;
    state.dlPollTimer = setInterval(pollDownloadState, intervalMs);
  }

  async function pollDownloadState() {
    if (!api()) return;
    const needLogs = state.currentTab === "details" && !$("#raw-log-box").classList.contains("hidden");
    const st = await api().get_download_state(needLogs);
    renderDownloadProgress(st);

    if (!st.active && st.finished) {
      clearInterval(state.dlPollTimer);
      state.isDownloading = false;
      document.body.classList.remove("is-downloading");
      updateDownloadLockUI();
      $("#btn-start-dl").disabled = false;
      $("#btn-fetch").disabled = false;
      $("#btn-stop").classList.add("hidden");

      state.history = await api().get_history();
      renderHistory();
      if (state.items.length > 0) {
        state.items = await api().refresh_disk_status(
          state.settings?.last_source_mode || "saved",
          $("#chat-id-input").value.trim()
        );
        renderFiles();
      }
      if (st.stopped) {
        $("#details-badge").classList.add("hidden");
        updateActionButtonLabel();
      }
      if (st.session_broken) {
        markSessionBroken(st.message);
      }
      showToast(st.message);
    }
  }

  function getStatusLabel(stKey) {
    return t(`status.${stKey}`, stKey);
  }

  function translateHistStatus(raw) {
    if (raw === "Завершено") return t("status.completed", "Завершено");
    if (raw === "Остановлено") return t("status.paused", "Остановлено");
    if (raw === "Ошибка") return t("status.error", "Ошибка");
    return raw;
  }

  function renderDownloadProgress(st) {
    state.lastDlState = st;
    const isUnpacking = !!(st.unpack_active || st.phase === "unpacking");
    if (st.active && !isUnpacking) {
      const nowMs = Date.now();
      const curSpd = Number(st.speed_bps || 0);
      if (curSpd > (state.sessionPeakBps || 0)) state.sessionPeakBps = curSpd;
      state.speedHistory.push({ spd: curSpd, ts: nowMs });
      state.speedHistory = state.speedHistory.filter((s) => nowMs - s.ts <= 90000);
      if (state.currentTab === "details") renderSpeedSparkline();
    }
    const pct = Math.min(100, Math.max(0, st.percent || 0));

    if (isUnpacking) {
      $("#btn-stop").classList.add("hidden");
    }

    // Anomaly alerts
    const anomaly = st.anomaly_alert || "";
    const detAlert = $("#det-anomaly-alert");
    const dockAlert = $("#dock-anomaly-pill");
    if (anomaly && st.active && !isUnpacking) {
      detAlert.textContent = anomaly;
      detAlert.classList.remove("hidden");
      dockAlert.textContent = t("det.speed_drop_pill", "Просадка скорости");
      dockAlert.title = anomaly;
      dockAlert.classList.remove("hidden");
    } else {
      detAlert.classList.add("hidden");
      dockAlert.classList.add("hidden");
    }

    // Live Bot Swarm Cards inside Details
    renderSwarmTelemetry(st);

    // Live Unpack Card inside Details
    const unpackCard = $("#details-unpack-card");
    const showUnpackCard = !!(isUnpacking || st.unpack_error || (st.finished && Number(st.unpack_percent || 0) > 0));
    if (unpackCard) {
      unpackCard.classList.toggle("hidden", !showUnpackCard);
      if (showUnpackCard) {
        const uPct = Math.min(100, Math.max(0, Number(st.unpack_percent || 0)));
        const uErr = st.unpack_error || "";
        $("#det-unpack-stage").textContent = st.unpack_stage || t("det.unpack_preparing", "Подготовка к распаковке...");
        $("#det-unpack-pct").textContent = `${uPct.toFixed(0)}%`;
        const uFill = $("#det-unpack-fill");
        uFill.style.width = `${uPct}%`;
        uFill.classList.toggle("err", !!uErr);
        uFill.classList.toggle("ok", !isUnpacking && !uErr && uPct >= 100);
        $("#det-unpack-file").textContent = st.unpack_file
          ? tf("det.unpack_file_fmt", { name: st.unpack_file })
          : (uErr ? t("det.unpack_err_title", "Ошибка распаковки") : t("det.unpack_done", "Распаковано"));
        $("#det-unpack-dest").textContent = st.unpack_dest ? `${t("det.unpack_dest", "Папка распаковки")}: ${st.unpack_dest}` : "";
        $("#det-unpack-dest").title = st.unpack_dest || "";
        const errBox = $("#det-unpack-error");
        errBox.textContent = uErr;
        errBox.classList.toggle("hidden", !uErr);
        const passRow = $("#det-unpack-pass-row");
        if (passRow) {
          const needPwd = !!st.unpack_needs_password && !isUnpacking;
          const wasHidden = passRow.classList.contains("hidden");
          passRow.classList.toggle("hidden", !needPwd);
          if (needPwd && wasHidden) {
            setTimeout(() => $("#det-unpack-pass-input")?.focus(), 40);
          }
        }
      }
    }

    if (isUnpacking) {
      const uPct = Math.min(100, Math.max(0, Number(st.unpack_percent || 0)));
      $("#dock-progress-fill").style.width = `${uPct}%`;
      $("#dock-status-text").textContent = st.unpack_stage || t("dock.unpacking", "Распаковка архивов...");
      const etaPill = $("#dock-eta-pill");
      etaPill.textContent = `${uPct.toFixed(0)}%`;
      etaPill.classList.remove("hidden");
      $("#dock-sub-text").textContent = st.unpack_file
        ? tf("det.unpack_file_fmt", { name: st.unpack_file })
        : (st.unpack_dest || t("dock.unpacking", "Распаковка архивов..."));
    } else if (st.active || st.ok || st.unpack_error) {
      $("#dock-progress-fill").style.width = `${pct}%`;
      $("#dock-status-text").textContent = st.message || t("dock.ready", "Готово к загрузке");

      const etaPill = $("#dock-eta-pill");
      if (st.active) {
        etaPill.textContent = tf("det.eta_short", { eta: formatEta(st.eta_sec) });
        etaPill.classList.remove("hidden");
      } else if (st.finished && st.ok) {
        etaPill.textContent = tf("det.for_time", { time: formatEta(st.elapsed_sec).replace("~", "") });
      }

      const speedTxt = formatSpeed(st.speed_bps);
      const subParts = [];
      if (st.total_bytes > 0) {
        subParts.push(`${formatSize(st.downloaded_bytes)} / ${formatSize(st.total_bytes)} (${pct.toFixed(1)}%)`);
      } else if (st.total_count > 0) {
        subParts.push(tf("det.progress_fmt", { pct: pct.toFixed(1) }));
      }
      if (st.speed_bps > 0) subParts.push(speedTxt);
      $("#dock-sub-text").textContent = subParts.join("  •  ") || st.unpack_error || t("dock.loading", "Загрузка...");
    }

    const badge = $("#details-badge");
    if (st.total_count > 0) {
      badge.textContent = `${st.done_count}/${st.total_count}`;
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }

    $("#det-bytes").textContent = `${formatSize(st.downloaded_bytes)} / ${formatSize(st.total_bytes)}`;
    $("#det-remaining").textContent = formatSize(st.remaining_bytes);
    $("#det-speed").textContent = formatSpeed(st.speed_bps);
    $("#det-eta").textContent = st.active ? formatEta(st.eta_sec) : (st.ok ? t("det.eta_done", "Завершено") : "—");

    const tasks = st.tasks || [];
    const emptyEl = $("#details-empty");
    const listEl = $("#details-tasks-list");

    if (tasks.length === 0) {
      emptyEl.classList.remove("hidden");
      listEl.innerHTML = "";
      state.taskDomMap.clear();
      state.lastTaskKeysSig = "";
    } else {
      emptyEl.classList.add("hidden");
      const sig = tasks.map((t) => t.key).join("|");
      if (sig !== state.lastTaskKeysSig) {
        state.lastTaskKeysSig = sig;
        tasks.forEach((t) => {
          if (!state.taskDomMap.has(t.key)) {
            const card = createTaskCardElement(t);
            state.taskDomMap.set(t.key, card);
            listEl.appendChild(card);
          }
        });
      }
      tasks.forEach((t) => {
        const card = state.taskDomMap.get(t.key);
        if (card) updateTaskCardElement(card, t);
      });
    }

    const logBox = $("#raw-log-box");
    if (!logBox.classList.contains("hidden") && st.logs) {
      const atBottom = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 36;
      logBox.textContent = st.logs.join("\n");
      if (atBottom) logBox.scrollTop = logBox.scrollHeight;
    }
  }

  function renderSwarmTelemetry(st) {
    const card = $("#details-swarm-card");
    if (!card) return;
    const bots = st.swarm_bots || [];
    const show = !!(st.swarm_active || bots.length > 0);
    card.classList.toggle("hidden", !show);
    if (!show) return;

    $("#det-swarm-group").textContent = st.swarm_group_title ? `• ${st.swarm_group_title}` : "";
    const activeCnt = bots.filter((b) => b.status === "downloading").length;
    $("#det-swarm-summary").textContent = tf("swarm.det_active_fmt", { n: activeCnt, tot: bots.length });

    const grid = $("#det-swarm-grid");
    grid.innerHTML = "";
    bots.forEach((b) => {
      const isDl = b.status === "downloading";
      const isHelp = isDl && !!b.helping;
      const isWarn = b.status === "reconnect" || b.status === "error";
      const chip = document.createElement("div");
      chip.className = `swarm-bot-chip${isDl ? " downloading" : ""}${isHelp ? " helping" : ""}`;
      let subText = t("swarm.det_idle", "ожидание");
      let subTip = "";
      if (isDl && b.current_file) {
        if (isHelp) {
          subText = tf("swarm.det_help_fmt", { file: b.current_file, n: b.slice_idx || 1 });
          subTip = b.finished_file
            ? tf("swarm.det_help_from", { done: b.finished_file, cur: b.current_file })
            : subText;
        } else {
          subText = tf("swarm.det_slice_fmt", { file: b.current_file, n: b.slice_idx || 1 });
          subTip = subText;
        }
      } else if (b.status === "connecting") {
        subText = t("swarm.det_conn", "подключение...");
      } else if (b.status === "reconnect") {
        subText = t("swarm.det_reconn", "переподключение...");
      } else if (b.status === "error" && b.error) {
        subText = b.error;
      }
      const dotCls = isDl ? "pulse-dot ok" : (isWarn ? "pulse-dot warn" : (b.status === "idle" ? "pulse-dot ok" : "pulse-dot"));
      chip.innerHTML = `
        <div class="swarm-bot-top">
          <span class="swarm-bot-name">
            <span class="${dotCls}"></span>
            <span class="mono">B${b.idx}</span>
            <span>@${escapeHtml(b.username || `bot_${b.idx}`)}</span>
          </span>
          <span class="swarm-bot-speed mono">${isDl ? escapeHtml(formatSpeed(b.speed_bps)) : "—"}</span>
        </div>
        <div class="swarm-bot-sub mono">
          <span title="${escapeHtml(subTip || subText)}">${escapeHtml(subText)}</span>
          <span>${escapeHtml(formatSize(b.downloaded_bytes || 0))}</span>
        </div>
      `;
      grid.appendChild(chip);
    });
  }

  function createTaskCardElement(tItem) {
    const card = document.createElement("div");
    card.className = "task-card";
    card.innerHTML = `
      <div class="task-top">
        <div class="task-name" title="${escapeHtml(tItem.name)}">${escapeHtml(tItem.name)}</div>
        <div style="display:flex;align-items:center;flex-shrink:0;">
          <span class="task-bots-badges"></span>
          <span class="task-status queued">${escapeHtml(getStatusLabel("queued"))}</span>
        </div>
      </div>
      <div class="task-bar-track">
        <div class="task-bar-fill" style="width:0%;"></div>
      </div>
      <div class="task-metrics mono">
        <span class="t-bytes"></span>
        <span class="t-rem"></span>
        <span class="t-speed">—</span>
        <span class="t-eta">—</span>
      </div>
    `;
    return card;
  }

  function updateTaskCardElement(card, tItem) {
    card.classList.toggle("is-done", tItem.status === "done");
    const activeBotsCount = tItem.status === "downloading" ? (tItem.active_bots || []).length : 0;
    const botsWrap = card.querySelector(".task-bots-badges");
    if (botsWrap) {
      const ab = tItem.status === "downloading" ? (tItem.active_bots || []) : [];
      botsWrap.innerHTML = ab.length
        ? ab.map((bNum) => `<span class="task-bot-pill mono">B${bNum}</span>`).join("")
        : "";
    }
    const statusEl = card.querySelector(".task-status");
    statusEl.className = `task-status ${tItem.status}`;
    const showPct = tItem.status === "downloading" || tItem.status === "writing";
    statusEl.textContent = `${getStatusLabel(tItem.status)}${showPct ? ` • ${(tItem.percent || 0).toFixed(1)}%` : ""}`;

    card.querySelector(".task-bar-fill").style.width = `${Math.min(100, Math.max(0, tItem.percent || 0))}%`;

    const bytesEl = card.querySelector(".t-bytes");
    const remEl = card.querySelector(".t-rem");
    if (tItem.total_bytes > 0) {
      bytesEl.textContent = tf("det.bytes_fmt", { done: formatSize(tItem.downloaded_bytes), total: formatSize(tItem.total_bytes) });
      remEl.textContent = tf("det.rem_fmt", { rem: formatSize(tItem.remaining_bytes) });
    } else {
      bytesEl.textContent = tf("det.progress_fmt", { pct: (tItem.percent || 0).toFixed(1) });
      remEl.textContent = t("det.size_auto", "Размер: авто");
    }

    card.querySelector(".t-speed").textContent = tItem.status === "downloading"
      ? (activeBotsCount > 0 ? `Рой: ${activeBotsCount} бот.` : tf("det.speed_fmt", { spd: formatSpeed(tItem.speed_bps) }))
      : (tItem.status === "writing" ? t("status.writing", "Запись на диск") : t("det.speed_none", "Скорость: —"));
    card.querySelector(".t-eta").textContent = tItem.status === "downloading"
      ? (activeBotsCount > 0 ? `${(tItem.percent || 0).toFixed(1)}%` : tf("det.eta_left", { eta: formatEta(tItem.eta_sec) }))
      : (tItem.status === "done" ? t("det.task_done", "Готово") : (tItem.status === "writing" ? `${(tItem.percent || 0).toFixed(1)}%` : "—"));
  }

  // ==================== HISTORY (RESUME + 3 DOTS + PER-FILE CLEANUP) ====================
  function renderHistory() {
    const q = $("#history-search").value.trim().toLowerCase();
    const filtered = state.history.filter((h) => {
      if (state.historyFilter !== "all" && h.status !== state.historyFilter) return false;
      if (q) {
        const hay = `${h.timestamp} ${h.source_type} ${h.source_label} ${(h.files || []).join(" ")}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const listEl = $("#history-list");
    const emptyEl = $("#history-empty");
    if (filtered.length === 0) {
      emptyEl.classList.remove("hidden");
      listEl.innerHTML = "";
      return;
    }

    emptyEl.classList.add("hidden");
    listEl.innerHTML = "";
    filtered.forEach((h) => {
      const card = document.createElement("div");
      card.className = "hist-item";
      const badgeCls = h.status === "Завершено" ? "done" : (h.status === "Ошибка" ? "error" : "paused");
      const files = h.files || [];
      const previewFiles = files.length > 0
        ? files.slice(0, 3).join(", ") + (files.length > 3 ? ` … (+${files.length - 3})` : "")
        : t("hist.files_cleaned", "Файлы очищены");
      const isExpanded = state.expandedHistoryIds.has(h.id);
      const showResumeBtn = !!h.can_resume && h.status !== "Завершено" && files.length > 0;

      const showUnpack = h.status === "Завершено" && files.length > 0 && files.some((fn) => /\.(zip|rar|7z|z\d{2,4}|part\d+\.rar|7z\.\d{3,4}|tar|tgz)$/i.test(fn));
      const showCleanAll = files.length > 0;
      card.innerHTML = `
        <div class="hist-row-main">
          <div class="hist-info">
            <div class="hist-title">${escapeHtml(h.source_type)}: ${escapeHtml(h.source_label)}</div>
            <div class="hist-meta mono">
              <span>${escapeHtml(h.timestamp)}</span>
              <span>•</span>
              <span>${escapeHtml(tf("hist.files_count", { n: files.length }))}</span>
              <span>•</span>
              <span>${h.total_size_bytes > 0 ? formatSize(h.total_size_bytes) : "—"}</span>
              ${h.duration_sec > 0 ? `<span>• ${formatEta(h.duration_sec).replace("~", "")}</span>` : ""}
            </div>
            <div class="hist-files-preview">${escapeHtml(previewFiles)}</div>
          </div>
          <div class="hist-actions">
            <span class="task-status ${badgeCls}">${escapeHtml(translateHistStatus(h.status))}</span>
            ${showResumeBtn ? `<button type="button" class="btn btn-resume-hist hover-spot"><span>${escapeHtml(t("hist.resume", "Продолжить"))}</span></button>` : ""}
            ${files.length > 0 ? `<button type="button" class="btn btn-subtle hover-spot btn-toggle-files"><span>${escapeHtml(isExpanded ? t("hist.hide_btn", "Скрыть") : t("hist.files_btn", "Файлы"))}</span></button>` : ""}
            <div class="hist-dots-wrap">
              <button type="button" class="btn-dots hover-spot" title="${escapeHtml(t("hist.actions_tip", "Действия"))}">${DOTS_SVG}</button>
              <div class="hist-menu hidden">
                ${showUnpack ? `<button type="button" class="hist-menu-item hover-spot act-unpack"><span>${escapeHtml(t("hist.unpack", "Распаковать архив(ы)"))}</span></button>` : ""}
                ${h.can_resume ? `<button type="button" class="hist-menu-item hover-spot act-resume"><span>${escapeHtml(t("hist.resume_full", "Продолжить / Докачать"))}</span></button>` : ""}
                <button type="button" class="hist-menu-item hover-spot act-open-dir"><span>${escapeHtml(t("hist.open_dir", "Открыть папку"))}</span></button>
                ${showCleanAll ? `<button type="button" class="hist-menu-item danger hover-spot act-clean-all"><span>${escapeHtml(t("hist.clean_all", "Очистить файлы с диска"))}</span></button>` : ""}
                <button type="button" class="hist-menu-item danger hover-spot act-del-entry"><span>${escapeHtml(t("hist.del_entry", "Удалить запись"))}</span></button>
              </div>
            </div>
          </div>
        </div>
      `;

      if (isExpanded && files.length > 0) {
        const drawer = document.createElement("div");
        drawer.className = "hist-files-drawer";
        files.forEach((fname) => {
          const line = document.createElement("div");
          line.className = "hist-file-line";
          line.innerHTML = `
            <span class="hist-file-name mono" title="${escapeHtml(fname)}">${escapeHtml(fname)}</span>
            <button type="button" class="btn-clean-file hover-spot"><span>${escapeHtml(t("hist.clean_file", "Очистить файл"))}</span></button>
          `;
          line.querySelector(".btn-clean-file").addEventListener("click", async () => {
            const res = await api().delete_history_file(h.id, fname);
            state.history = res.history;
            renderHistory();
            showToast(res.deleted > 0 ? tf("hist.deleted_one", { name: fname }) : tf("hist.removed_one", { name: fname }));
          });
          drawer.appendChild(line);
        });
        card.appendChild(drawer);
      }

      const resumeBtn = card.querySelector(".btn-resume-hist");
      const doResume = async () => {
        closeAllMenus();
        const res = await api().resume_history_item(h.id);
        if (!res.ok) {
          showToast(res.error || t("hist.resume_err", "Не удалось продолжить"));
          return;
        }
        switchTab("details");
        beginDownloadTracking();
        showToast(t("hist.resume_started", "Докачка запущена (скачанные файлы пропускаются)"));
      };
      if (resumeBtn) resumeBtn.addEventListener("click", doResume);
      const actResume = card.querySelector(".act-resume");
      if (actResume) actResume.addEventListener("click", doResume);

      const toggleBtn = card.querySelector(".btn-toggle-files");
      if (toggleBtn) {
        toggleBtn.addEventListener("click", () => {
          if (state.expandedHistoryIds.has(h.id)) state.expandedHistoryIds.delete(h.id);
          else state.expandedHistoryIds.add(h.id);
          renderHistory();
        });
      }

      const dotsBtn = card.querySelector(".btn-dots");
      const menu = card.querySelector(".hist-menu");
      dotsBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const wasHidden = menu.classList.contains("hidden");
        closeAllMenus();
        if (wasHidden) {
          card.classList.add("menu-open");
          portalMenu(menu, dotsBtn);
        }
      });

      card.querySelector(".act-open-dir").addEventListener("click", () => {
        closeAllMenus();
        api().open_folder(h.download_dir);
      });
      const actUnpack = card.querySelector(".act-unpack");
      if (actUnpack) {
        actUnpack.addEventListener("click", () => {
          closeAllMenus();
          openUnpackOptionsModal(h);
        });
      }
      card.querySelector(".act-clean-all")?.addEventListener("click", async () => {
        closeAllMenus();
        const res = await api().delete_history_all_files(h.id);
        state.history = res.history;
        renderHistory();
        showToast(res.deleted > 0 ? tf("hist.deleted_many", { n: res.deleted }) : t("hist.cleaned_entry", "Файлы очищены из записи"));
      });
      card.querySelector(".act-del-entry").addEventListener("click", async () => {
        closeAllMenus();
        state.history = await api().delete_history_item(h.id);
        renderHistory();
      });

      listEl.appendChild(card);
    });
  }

  // ==================== HISTORY UNPACK MODAL ====================
  function openUnpackOptionsModal(h) {
    state.pendingUnpackItem = h;
    $("#unpack-opt-label").textContent = `${h.source_type}: ${h.source_label} (${(h.files || []).length})`;
    if ($("#unpack-opt-password")) $("#unpack-opt-password").value = "";
    $("#unpack-opt-dest").value = "";
    $("#btn-unpack-opt-reset").classList.add("hidden");
    $("#chk-unpack-opt-delete").checked = false;
    $("#modal-unpack-options").classList.remove("hidden");
  }

  // ==================== COMMAND PALETTE & DYNAMIC SHORTCUTS ====================
  const PENCIL_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>`;
  const EYE_OPEN_SVG = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>`;
  const EYE_OFF_SVG = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`;

  const DEFAULT_HOTKEYS = {
    cmd_palette: "Ctrl+K",
    tab_downloads: "Ctrl+1",
    tab_details: "Ctrl+2",
    tab_history: "Ctrl+3",
    tab_settings: "Ctrl+4",
    refresh_files: "Ctrl+R",
    focus_search: "Ctrl+F",
    select_all: "Ctrl+A",
    start_dl: "Ctrl+Enter",
    stop_dl: "Ctrl+Shift+X",
    open_folder: "Ctrl+O",
    scale_up: "Ctrl+=",
    scale_down: "Ctrl+-",
    scale_reset: "Ctrl+0",
    pick_folder: "",
    src_saved: "",
    src_chat: "",
    src_links: "",
    my_chats: "",
    rec_bots: "",
    detect_proxy: "",
    desktop_import: "",
    gfx_full: "",
    gfx_simple: "",
  };

  function getCommandHotkey(id) {
    const custom = state.settings?.hotkeys || {};
    if (Object.prototype.hasOwnProperty.call(custom, id)) return custom[id] || "";
    return DEFAULT_HOTKEYS[id] || "";
  }

  function getCommands() {
    return [
      { id: "cmd_palette", label: t("hk.cmd", "Командная палитра"), run: openCmdPalette },
      { id: "tab_downloads", label: t("cmd.tab_downloads", "Перейти во вкладку «Загрузки»"), run: () => switchTab("downloads") },
      { id: "tab_details", label: t("cmd.tab_details", "Перейти во вкладку «Подробнее»"), run: () => switchTab("details") },
      { id: "tab_history", label: t("cmd.tab_history", "Перейти в «История»"), run: () => switchTab("history") },
      { id: "tab_settings", label: t("cmd.tab_settings", "Перейти в «Настройки»"), run: () => switchTab("settings") },
      { id: "refresh_files", label: t("hk.refresh", "Обновить список"), run: () => { switchTab("downloads"); if (state.settings?.last_source_mode !== "links") fetchFiles(); } },
      { id: "focus_search", label: t("hk.search", "Поиск файлов"), run: () => { switchTab("downloads"); $("#file-search")?.focus(); } },
      { id: "select_all", label: t("hk.select_all", "Выбрать все файлы"), run: () => { switchTab("downloads"); getFilteredItems().forEach((i) => state.checkedIds.add(i.id)); renderFiles(); } },
      { id: "start_dl", label: t("hk.start", "Начать скачивание"), run: startDownload },
      { id: "stop_dl", label: t("cmd.stop_dl", "Остановить текущую загрузку"), run: () => api().stop_download() },
      { id: "open_folder", label: t("hk.folder", "Открыть папку"), run: () => api().open_folder() },
      { id: "pick_folder", label: t("cmd.pick_folder", "Выбрать папку сохранения..."), run: pickFolder },
      { id: "src_saved", label: t("cmd.src_saved", "Источник: Избранное"), run: () => { switchTab("downloads"); setSourceMode("saved"); } },
      { id: "src_chat", label: t("cmd.src_chat", "Источник: Чат / Канал по ID"), run: () => { switchTab("downloads"); setSourceMode("chat"); } },
      { id: "src_links", label: t("cmd.src_links", "Источник: По ссылкам"), run: () => { switchTab("downloads"); setSourceMode("links"); } },
      { id: "my_chats", label: t("cmd.my_chats", "Выбрать чат из списка «Мои чаты»"), run: () => { switchTab("downloads"); setSourceMode("chat"); openChatsModal(); } },
      { id: "rec_bots", label: t("swarm.set_rec_btn", "Сколько ботов выбрать?"), run: () => { switchTab("settings"); runSwarmRecommend(); } },
      { id: "detect_proxy", label: t("cmd.detect_proxy", "Найти локальный прокси автоматически"), run: autoDetectTgWs },
      { id: "desktop_import", label: t("cmd.desktop_import", "Войти через Telegram Desktop (без QR)"), run: importDesktopSession },
      { id: "scale_up", label: t("cmd.scale_up", "Увеличить масштаб"), run: () => stepScale(1) },
      { id: "scale_down", label: t("cmd.scale_down", "Уменьшить масштаб"), run: () => stepScale(-1) },
      { id: "scale_reset", label: t("cmd.scale_reset", "Сбросить масштаб (100%)"), run: () => patchSettings({ ui_scale: 1 }) },
      { id: "gfx_full", label: t("cmd.gfx_full", "Графика: Полная"), run: () => patchSettings({ graphics_mode: "full" }) },
      { id: "gfx_simple", label: t("cmd.gfx_simple", "Графика: Упрощённый стиль"), run: () => patchSettings({ graphics_mode: "simple" }) },
    ].map((c) => ({ ...c, kbd: getCommandHotkey(c.id) }));
  }

  function stepScale(dir) {
    const steps = [0.85, 0.95, 1, 1.1, 1.25, 1.4];
    const cur = Number(state.settings?.ui_scale || 1);
    const next = dir > 0
      ? (steps.find((v) => v > cur + 0.01) || 1.4)
      : ([...steps].reverse().find((v) => v < cur - 0.01) || 0.85);
    patchSettings({ ui_scale: next });
  }

  function codeToKeyLabel(code) {
    if (!code) return "";
    if (code.startsWith("Key")) return code.slice(3);
    if (code.startsWith("Digit")) return code.slice(5);
    if (code.startsWith("Numpad")) {
      const sub = code.slice(6);
      if (sub === "Add") return "+";
      if (sub === "Subtract") return "-";
      return sub;
    }
    const map = { Equal: "=", Minus: "-", Enter: "Enter", Space: "Space", Backquote: "`", BracketLeft: "[", BracketRight: "]", Semicolon: ";", Quote: "'", Comma: ",", Period: ".", Slash: "/", Backslash: "\\" };
    return map[code] || code;
  }

  function comboFromEvent(e) {
    if (["ControlLeft", "ControlRight", "ShiftLeft", "ShiftRight", "AltLeft", "AltRight", "MetaLeft", "MetaRight"].includes(e.code)) {
      return null;
    }
    const parts = [];
    if (e.ctrlKey) parts.push("Ctrl");
    if (e.altKey) parts.push("Alt");
    if (e.shiftKey) parts.push("Shift");
    const keyLbl = codeToKeyLabel(e.code);
    if (!keyLbl) return null;
    const isFn = /^F([1-9]|1[0-2])$/i.test(keyLbl);
    if (parts.length === 0 && !isFn) return null;
    parts.push(keyLbl);
    return parts.join("+");
  }

  function eventMatchesCombo(e, combo) {
    if (!combo) return false;
    const tokens = combo.split("+").map((x) => x.trim().toLowerCase()).filter(Boolean);
    if (tokens.length === 0) return false;
    const wantCtrl = tokens.includes("ctrl");
    const wantShift = tokens.includes("shift");
    const wantAlt = tokens.includes("alt");
    if (e.ctrlKey !== wantCtrl || e.shiftKey !== wantShift || e.altKey !== wantAlt) return false;
    const mainKey = tokens.filter((t) => t !== "ctrl" && t !== "shift" && t !== "alt")[0];
    if (!mainKey) return false;
    return codeToKeyLabel(e.code).toLowerCase() === mainKey;
  }

  function formatKbdBadges(combo) {
    if (!combo) return "";
    return combo.split("+").map((p) => `<kbd class="cmd-kbd mono">${escapeHtml(p)}</kbd>`).join(`<span class="muted-text" style="font-size:10px;">+</span>`);
  }

  function renderHotkeysCheatSheet() {
    const grid = $(".hotkeys-grid");
    if (!grid) return;
    const rows = getCommands().filter((c) => c.kbd);
    grid.innerHTML = rows.map((c) => `
      <div class="hk-row">
        <span>${escapeHtml(c.label)}</span>
        <div style="display:flex;align-items:center;gap:4px;">${formatKbdBadges(c.kbd)}</div>
      </div>
    `).join("");
  }

  function openCmdPalette() {
    state.capturingCmdId = null;
    $("#modal-cmd").classList.remove("hidden");
    $("#cmd-input").value = "";
    renderCmdList("");
    $("#cmd-input").focus();
  }

  function renderCmdList(query) {
    const q = query.trim().toLowerCase();
    const list = getCommands().filter((c) => !q || `${c.label} ${c.kbd}`.toLowerCase().includes(q));
    const el = $("#cmd-list");
    el.innerHTML = "";
    list.forEach((c) => {
      const isCap = state.capturingCmdId === c.id;
      const item = document.createElement("div");
      item.className = `cmd-item hover-spot${isCap ? " capturing" : ""}`;
      item.innerHTML = `
        <div class="cmd-item-main">
          <span class="cmd-label">${escapeHtml(c.label)}</span>
          <div class="cmd-right">
            ${c.kbd ? `<span style="display:inline-flex;align-items:center;gap:3px;">${formatKbdBadges(c.kbd)}</span>` : ""}
            <button type="button" class="cmd-edit-btn hover-spot" title="${escapeHtml(t("cmd.edit_hk_tip", "ПКМ или карандаш — назначить клавиши"))}">${PENCIL_SVG}</button>
          </div>
        </div>
        <div class="cmd-capture-bar">${escapeHtml(t("cmd.hk_capture", "Нажмите комбинацию клавиш... (Esc — отмена, Backspace — сброс)"))}</div>
      `;
      item.querySelector(".cmd-edit-btn").addEventListener("click", (e) => {
        e.stopPropagation();
        state.capturingCmdId = isCap ? null : c.id;
        renderCmdList($("#cmd-input").value);
      });
      item.addEventListener("contextmenu", (e) => {
        e.preventDefault();
        state.capturingCmdId = isCap ? null : c.id;
        renderCmdList($("#cmd-input").value);
      });
      item.addEventListener("click", () => {
        if (state.capturingCmdId) return;
        $("#modal-cmd").classList.add("hidden");
        c.run();
      });
      el.appendChild(item);
    });
  }

  async function checkAppUpdates(silent = false) {
    if (!api()) return;
    const stEl = $("#upd-status-text");
    const applyBtn = $("#btn-apply-update");
    if (!silent && stEl) stEl.textContent = t("upd.checking", "Проверяем обновления на GitHub...");
    try {
      const res = await api().check_for_updates();
      if (!res) return;
      if (stEl && (!silent || res.has_update)) stEl.textContent = res.message || "";
      if (applyBtn) {
        if (res.has_update) {
          applyBtn.classList.remove("hidden");
          applyBtn.dataset.url = res.download_url || "";
          applyBtn.textContent = `${t("upd.install_btn", "Обновить")} v${res.latest_version}`;
        } else {
          applyBtn.classList.add("hidden");
          applyBtn.dataset.url = "";
        }
      }
      if (res.has_update) {
        showToast(res.message);
      } else if (!silent && res.message) {
        showToast(res.message);
      }
    } catch (_) {
      if (!silent && stEl) stEl.textContent = t("status.error", "Ошибка");
    }
  }

  async function pickFolder() {
    const chosen = await api().pick_folder();
    if (chosen) {
      state.settings = await api().save_settings_data({ download_dir: chosen });
      applySettingsToUI();
      showToast(tf("set.folder_toast", { path: chosen }));
    }
  }

  function buildLangOptions() {
    const langs = state.i18n?.languages || [];
    if (langs.length === 0) return [{ value: "ru", label: "Русский" }];
    return langs.map((l) => ({ value: l.code, label: `${l.name} (${l.file})` }));
  }

  function t(key, fallback) {
    const code = state.settings?.language || "ru";
    const dicts = state.i18n?.dicts || {};
    return dicts[code]?.[key] ?? dicts["ru"]?.[key] ?? fallback ?? key;
  }

  function tf(key, vars = {}, fallback = "") {
    let str = t(key, fallback);
    for (const [k, v] of Object.entries(vars)) {
      str = str.replaceAll(`{${k}}`, String(v));
    }
    return str;
  }

  function applyLanguage(code) {
    const dicts = state.i18n?.dicts || {};
    const cur = dicts[code] || dicts["ru"] || {};
    const ru = dicts["ru"] || {};
    document.documentElement.lang = code || "ru";

    $$("[data-i18n]").forEach((el) => {
      const k = el.dataset.i18n;
      const val = cur[k] ?? ru[k];
      if (val !== undefined) el.textContent = val;
    });
    $$("[data-i18n-html]").forEach((el) => {
      const k = el.dataset.i18nHtml;
      const val = cur[k] ?? ru[k];
      if (val !== undefined) el.innerHTML = val;
    });
    $$("[data-i18n-placeholder]").forEach((el) => {
      const k = el.dataset.i18nPlaceholder;
      const val = cur[k] ?? ru[k];
      if (val !== undefined) el.placeholder = val;
    });
    $$("[data-i18n-title]").forEach((el) => {
      const k = el.dataset.i18nTitle;
      const val = cur[k] ?? ru[k];
      if (val !== undefined) {
        if (el.hasAttribute("title") || !el.hasAttribute("aria-label")) el.title = val;
        if (el.hasAttribute("aria-label")) el.setAttribute("aria-label", val);
      }
    });

    // Rebuild translated dropdowns while preserving values (never alter folder lists!)
    const s = state.settings;
    if (s) {
      state.cselects.get("set-session-cselect")?.setOptions(getSessionOptions(), s.session_ns || "default");
      state.cselects.get("set-proxy-mode-cselect")?.setOptions(getProxyModeOptions(), s.proxy_mode || "none");
      state.cselects.get("set-accent-cselect")?.setOptions(getAccentOptions(), s.accent_theme || "coral");
      state.cselects.get("set-font-cselect")?.setOptions(buildFontOptions(), s.ui_font || "inter");
      updateSessionStatusUI();
    }
    if (!state.lastDlState) {
      $("#det-bytes").textContent = `${formatSize(0)} / ${formatSize(0)}`;
      $("#det-remaining").textContent = formatSize(0);
    } else {
      renderDownloadProgress(state.lastDlState);
    }
    renderSwarmAdvisory();
    renderFiles();
    renderHistory();
    renderSpeedSparkline();
  }

  async function refreshLanguages(showMsg = false, force = false) {
    if (!api()) return;
    const res = await api().get_languages();
    const newSig = res?.sig || "";
    if (!force && newSig === state.langsSig && (state.i18n?.languages || []).length === (res?.languages || []).length) {
      return;
    }
    state.langsSig = newSig;
    state.i18n = res || { languages: [], dicts: {} };
    const cur = state.settings?.language || "ru";
    state.cselects.get("set-lang-cselect")?.setOptions(buildLangOptions(), cur);
    applyLanguage(cur);
    if (showMsg) showToast(tf("set.lang_found_toast", { n: (state.i18n.languages || []).length }));
  }

  async function autoDetectTgWs() {
    $("#proxy-test-status").textContent = t("set.proxy_searching", "Ищем локальный прокси и проверяем пинг...");
    const res = await api().detect_tg_ws_proxy();
    if (res.ok) {
      const host = res.host || "127.0.0.1";
      const mode = res.mode || "tgws";
      const patch = { proxy_mode: mode, proxy_host: host, proxy_port: res.port };
      if (res.secret) patch.proxy_secret = res.secret;
      await patchSettings(patch);
      const procPart = res.process ? ` (${res.process})` : "";
      const msU = isRuLang() ? "мс" : "ms";
      const pingPart = res.ping_ms
        ? ` • ${isRuLang() ? "пинг до Telegram" : "Telegram ping"}: ${res.ping_ms} ${msU}`
        : (res.verified_tg ? ` • ${isRuLang() ? "связь проверена" : "route verified"}` : "");
      $("#proxy-test-status").textContent = `${mode.toUpperCase()}: ${host}:${res.port}${procPart}${pingPart}`;
      showToast(tf("set.proxy_found_toast", { host, port: res.port }));
    } else {
      if (res.hint_host && res.hint_port) {
        $("#set-proxy-host").value = res.hint_host;
        $("#set-proxy-port").value = res.hint_port;
      }
      $("#proxy-test-status").textContent = res.error;
      showToast(t("set.proxy_not_found_toast", "Прокси не обнаружен"));
    }
  }

  // ==================== EVENT BINDINGS ====================
  function bindEvents() {
    $("#win-min").addEventListener("click", () => {
      if (document.body.classList.contains("gfx-simple")) {
        api().window_minimize();
        return;
      }
      document.body.classList.add("win-minimizing");
      setTimeout(() => api().window_minimize(), 170);
    });
    $("#win-max").addEventListener("click", () => api().window_toggle_maximize());
    $("#win-close").addEventListener("click", () => api().window_close());

    $$(".nav-pill").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
    $$(".seg-btn").forEach((b) => b.addEventListener("click", () => setSourceMode(b.dataset.mode, true)));

    // Tab 1 & Tab 2 Zen scroll tracking
    $("#tab-downloads").addEventListener("scroll", updateZenMode, { passive: true });
    $("#tab-details").addEventListener("scroll", updateZenMode, { passive: true });

    // Custom SVG steppers + smooth wheel support (no instant snap while typing)
    $$("[data-step-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const inp = $(`#${btn.dataset.stepTarget}`);
        if (!inp) return;
        const step = Number(btn.dataset.step || 1);
        const min = Number(inp.min || 0);
        const max = Number(inp.max || 99999);
        const next = Math.max(min, Math.min(max, (Number(inp.value) || min) + step));
        inp.value = next;
        inp.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });

    $$(".custom-stepper input[type='number']").forEach((inp) => {
      const box = inp.closest(".custom-stepper");
      let wheelT = null;
      inp.addEventListener("wheel", (e) => {
        e.preventDefault();
        const min = Number(inp.min || 0);
        const max = Number(inp.max || 99999);
        const step = inp.id === "custom-count-input" ? 10 : 1;
        const dir = e.deltaY < 0 ? 1 : -1;
        const next = Math.max(min, Math.min(max, (Number(inp.value) || min) + dir * step));
        inp.value = next;
        if (box) {
          box.classList.add("scrolling");
          clearTimeout(wheelT);
          wheelT = setTimeout(() => box.classList.remove("scrolling"), 500);
        }
        inp.dispatchEvent(new Event("change", { bubbles: true }));
      }, { passive: false });
    });

    $("#btn-pick-folder").addEventListener("click", pickFolder);
    $("#btn-set-browse").addEventListener("click", pickFolder);
    $("#btn-open-folder").addEventListener("click", () => api().open_folder());

    $$(".count-presets .chip-btn").forEach((b) => {
      b.addEventListener("click", () => {
        const val = Number(b.dataset.count);
        $("#custom-count-input").value = val;
        syncCountPresetButtons(val);
        patchSettings({ last_export_count: val });
      });
    });
    $("#custom-count-input").addEventListener("change", (e) => {
      const val = Math.max(1, Math.min(5000, Number(e.target.value) || 50));
      e.target.value = val;
      syncCountPresetButtons(val);
      patchSettings({ last_export_count: val });
    });

    $("#chat-id-input").addEventListener("change", (e) => {
      patchSettings({ last_chat_id: e.target.value.trim(), last_chat_name: "" });
    });

    $("#btn-my-chats").addEventListener("click", () => openChatsModal("chat"));
    $("#btn-pick-swarm-group")?.addEventListener("click", () => openChatsModal("swarm"));
    $("#btn-close-chats").addEventListener("click", () => $("#modal-chats").classList.add("hidden"));
    $("#btn-refresh-chats").addEventListener("click", loadChatsList);
    $("#chat-modal-search").addEventListener("input", renderChatsModal);

    $("#btn-qr-login")?.addEventListener("click", openQrModal);
    $("#btn-check-account")?.addEventListener("click", () => checkSessionAccount(false));
    $("#btn-qr-import-desktop")?.addEventListener("click", () => importDesktopSession(""));
    $("#btn-close-qr").addEventListener("click", () => {
      clearInterval(state.qrPollTimer);
      api().cancel_qr_login();
      $("#modal-qr").classList.add("hidden");
    });
    const submitQr2fa = async () => {
      const pw = $("#qr-2fa-input").value;
      if (!pw) return;
      $("#btn-qr-2fa").disabled = true;
      try {
        const r = await api().submit_qr_2fa(pw);
        $("#qr-2fa-input").value = "";
        if (!r.ok && r.error) {
          $("#qr-status-text").textContent = r.error;
          showToast(r.error);
        }
      } finally {
        $("#btn-qr-2fa").disabled = false;
      }
    };
    $("#btn-qr-2fa").addEventListener("click", submitQr2fa);
    $("#qr-2fa-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        submitQr2fa();
      }
    });

    $("#btn-fetch").addEventListener("click", fetchFiles);
    $("#file-search").addEventListener("input", renderFiles);

    $$("[data-filter]").forEach((b) => {
      b.addEventListener("click", () => {
        state.activeFilter = b.dataset.filter;
        $$("[data-filter]").forEach((x) => x.classList.toggle("active", x === b));
        renderFiles();
      });
    });

    $("#btn-sel-all").addEventListener("click", () => {
      getFilteredItems().forEach((i) => state.checkedIds.add(i.id));
      renderFiles();
    });
    $("#btn-sel-none").addEventListener("click", () => {
      getFilteredItems().forEach((i) => state.checkedIds.delete(i.id));
      renderFiles();
    });

    $("#chk-group-links").addEventListener("change", (e) => patchSettings({ group_links: e.target.checked }));
    $("#btn-paste-links").addEventListener("click", async () => {
      const txt = await api().get_clipboard_text();
      if (txt) {
        $("#links-input").value = txt;
        showToast("Ссылки вставлены из буфера");
      }
    });

    $("#btn-start-dl").addEventListener("click", startDownload);
    $("#btn-stop").addEventListener("click", () => api().stop_download());
    $("#btn-go-details").addEventListener("click", () => switchTab("details"));

    // Auto-hide scrollbars: reveal during scroll and fade out after idle
    const scrollTimers = new WeakMap();
    document.addEventListener("scroll", (e) => {
      const el = e.target;
      if (!(el instanceof Element)) return;
      el.classList.add("is-scrolling");
      const prev = scrollTimers.get(el);
      if (prev) clearTimeout(prev);
      scrollTimers.set(el, setTimeout(() => el.classList.remove("is-scrolling"), 240));
    }, true);

    const sparkSvg = $("#speed-sparkline-svg");
    sparkSvg?.addEventListener("mousemove", (e) => updateSparkHover(e.clientX));
    sparkSvg?.addEventListener("mouseleave", hideSparkHover);

    $("#chk-arc-unpack")?.addEventListener("change", (e) => {
      const on = !!e.target.checked;
      $("#chk-arc-delete").disabled = !on;
      if (!on) $("#chk-arc-delete").checked = false;
      $("#arc-delete-row").style.opacity = on ? "1" : "0.45";
      $("#btn-arc-pick-dest").disabled = !on;
      $("#arc-dest-wrap").style.opacity = on ? "1" : "0.45";
      if ($("#arc-password-input")) $("#arc-password-input").disabled = !on;
      if ($("#arc-pass-wrap")) $("#arc-pass-wrap").style.opacity = on ? "1" : "0.45";
    });
    $("#btn-arc-pick-dest")?.addEventListener("click", async () => {
      const chosen = await api().pick_unpack_folder($("#arc-dest-input").value || "");
      if (chosen) {
        $("#arc-dest-input").value = chosen;
        $("#btn-arc-reset-dest").classList.remove("hidden");
      }
    });
    $("#btn-arc-reset-dest")?.addEventListener("click", () => {
      $("#arc-dest-input").value = "";
      $("#btn-arc-reset-dest").classList.add("hidden");
    });
    const closeArcModal = () => {
      state.pendingArchivePayload = null;
      $("#modal-archive-prompt").classList.add("hidden");
    };
    $("#btn-close-arc")?.addEventListener("click", closeArcModal);
    $("#btn-arc-cancel")?.addEventListener("click", closeArcModal);
    $("#modal-archive-prompt")?.addEventListener("click", (e) => {
      if (e.target === $("#modal-archive-prompt")) closeArcModal();
    });
    $("#btn-arc-start")?.addEventListener("click", async () => {
      const p = state.pendingArchivePayload;
      if (!p) return;
      p.auto_unpack = !!$("#chk-arc-unpack").checked;
      p.delete_after_unpack = p.auto_unpack && !!$("#chk-arc-delete").checked;
      p.unpack_dir = p.auto_unpack ? $("#arc-dest-input").value.trim() : "";
      p.unpack_password = p.auto_unpack ? ($("#arc-password-input")?.value || "") : "";
      closeArcModal();
      await launchDownloadPayload(p);
    });

    const submitUnpackPassword = async () => {
      const pwd = $("#det-unpack-pass-input")?.value || "";
      const res = await api().retry_unpack_with_password(pwd);
      if (!res || !res.ok) {
        showToast(res?.error || t("status.error", "Ошибка"));
        return;
      }
      if ($("#det-unpack-pass-input")) $("#det-unpack-pass-input").value = "";
      beginDownloadTracking(true);
    };
    $("#btn-det-unpack-pass")?.addEventListener("click", submitUnpackPassword);
    $("#det-unpack-pass-input")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        submitUnpackPassword();
      }
    });

    $("#chk-raw-log").addEventListener("change", (e) => {
      $("#raw-log-box").classList.toggle("hidden", !e.target.checked);
      if (e.target.checked && state.isDownloading) pollDownloadState();
    });

    $("#history-search").addEventListener("input", renderHistory);
    $$("[data-hfilter]").forEach((b) => {
      b.addEventListener("click", () => {
        state.historyFilter = b.dataset.hfilter;
        $$("[data-hfilter]").forEach((x) => x.classList.toggle("active", x === b));
        renderHistory();
      });
    });
    $("#btn-clear-history").addEventListener("click", async () => {
      state.history = await api().clear_history();
      renderHistory();
      showToast(t("hist.cleared", "История очищена"));
    });

    $("#btn-open-github")?.addEventListener("click", () => api().open_github_repo());
    $("#btn-check-updates")?.addEventListener("click", () => checkAppUpdates(false));
    $("#btn-apply-update")?.addEventListener("click", async () => {
      const btn = $("#btn-apply-update");
      const url = btn?.dataset.url || "";
      if (!url) {
        api().open_github_repo();
        return;
      }
      if (btn) btn.disabled = true;
      if ($("#upd-status-text")) $("#upd-status-text").textContent = t("upd.downloading", "Скачиваем обновление...");
      try {
        const res = await api().apply_update(url);
        if (!res?.ok) {
          showToast(res?.error || t("status.error", "Ошибка"));
          if ($("#upd-status-text")) $("#upd-status-text").textContent = res?.error || "";
          if (res?.dev_mode) api().open_github_repo();
        } else {
          showToast(t("upd.restarting", "Обновление скачано, перезапуск..."));
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("#btn-swarm-recommend")?.addEventListener("click", runSwarmRecommend);

    // Password eye toggle buttons
    $$(".btn-eye-toggle").forEach((btn) => {
      btn.innerHTML = EYE_OPEN_SVG;
      btn.addEventListener("click", () => {
        const inp = $(`#${btn.dataset.eyeFor}`);
        if (!inp) return;
        const show = inp.type === "password";
        inp.type = show ? "text" : "password";
        btn.innerHTML = show ? EYE_OFF_SVG : EYE_OPEN_SVG;
      });
    });

    // History Manual Unpack modal
    const closeUnpackOpt = () => {
      state.pendingUnpackItem = null;
      $("#modal-unpack-options")?.classList.add("hidden");
    };
    $("#btn-close-unpack-opt")?.addEventListener("click", closeUnpackOpt);
    $("#btn-unpack-opt-cancel")?.addEventListener("click", closeUnpackOpt);
    $("#modal-unpack-options")?.addEventListener("click", (e) => {
      if (e.target === $("#modal-unpack-options")) closeUnpackOpt();
    });
    $("#btn-unpack-opt-pick")?.addEventListener("click", async () => {
      const base = $("#unpack-opt-dest").value || state.pendingUnpackItem?.download_dir || "";
      const chosen = await api().pick_unpack_folder(base);
      if (chosen) {
        $("#unpack-opt-dest").value = chosen;
        $("#btn-unpack-opt-reset").classList.remove("hidden");
      }
    });
    $("#btn-unpack-opt-reset")?.addEventListener("click", () => {
      $("#unpack-opt-dest").value = "";
      $("#btn-unpack-opt-reset").classList.add("hidden");
    });
    $("#btn-unpack-opt-start")?.addEventListener("click", async () => {
      const h = state.pendingUnpackItem;
      if (!h) return;
      const pwd = $("#unpack-opt-password")?.value || "";
      const dest = $("#unpack-opt-dest")?.value.trim() || "";
      const delSrc = !!$("#chk-unpack-opt-delete")?.checked;
      closeUnpackOpt();
      const res = await api().unpack_history_item(h.id, delSrc, dest, pwd);
      if (res.ok && res.async) {
        beginDownloadTracking(true);
        switchTab("details");
      } else if (res.ok) {
        showToast(t("hist.unpacked_ok", "Архивы успешно распакованы"));
      } else {
        showToast(res.error || t("status.error", "Ошибка"));
      }
    });

    // Proxy bindings
    $("#btn-parse-proxy").addEventListener("click", async () => {
      const raw = $("#proxy-link-input").value.trim();
      const res = await api().parse_proxy_link(raw);
      if (!res.ok) {
        showToast(res.error || t("set.proxy_parse_err", "Ошибка разбора ссылки"));
        return;
      }
      await patchSettings({
        proxy_mode: res.mode,
        proxy_host: res.host || "127.0.0.1",
        proxy_port: Number(res.port || 1080),
        proxy_user: res.user || "",
        proxy_pass: res.pass || "",
        proxy_secret: res.secret || "",
      });
      $("#proxy-link-input").value = "";
      showToast(tf("set.proxy_parsed", { mode: res.mode }));
    });

    const saveProxyFields = () =>
      patchSettings({
        proxy_host: $("#set-proxy-host").value.trim() || "127.0.0.1",
        proxy_port: Math.max(1, Math.min(65535, Number($("#set-proxy-port").value) || 1080)),
        proxy_user: $("#set-proxy-user").value.trim(),
        proxy_pass: $("#set-proxy-pass").value,
        proxy_secret: $("#set-proxy-secret").value.trim(),
      });
    $("#set-proxy-host").addEventListener("change", saveProxyFields);
    $("#set-proxy-port").addEventListener("change", saveProxyFields);
    $("#set-proxy-user").addEventListener("change", saveProxyFields);
    $("#set-proxy-pass").addEventListener("change", saveProxyFields);
    $("#set-proxy-secret").addEventListener("change", saveProxyFields);

    $("#btn-detect-tgws").addEventListener("click", autoDetectTgWs);
    $("#btn-test-proxy").addEventListener("click", async () => {
      $("#proxy-test-status").textContent = t("set.proxy_checking", "Проверяем пинг до Telegram...");
      const res = await api().test_proxy_connection();
      $("#proxy-test-status").textContent = res.ok ? res.message : `${t("status.error", "Ошибка")}: ${res.error}`;
    });

    // Bot Swarm Settings bindings (2..N bots + spread/focus mode + real capacity advisory + setup guide)
    $("#set-swarm-enabled")?.addEventListener("change", (e) => patchSettings({ swarm_enabled: e.target.checked }));
    $$("[data-swarm-mode]").forEach((btn) => {
      btn.addEventListener("click", () => patchSettings({ swarm_mode: btn.dataset.swarmMode || "spread" }));
    });
    $("#set-swarm-count")?.addEventListener("input", renderSwarmAdvisory);
    $("#set-swarm-count")?.addEventListener("change", (e) => {
      const val = Math.max(2, Math.min(99, Number(e.target.value) || 2));
      e.target.value = val;
      patchSettings({ swarm_bot_count: val });
    });
    $("#btn-swarm-use-all")?.addEventListener("click", () => {
      const list = ($("#set-swarm-tokens")?.value || "").split(/\r?\n/).map((x) => x.trim()).filter((x) => x.includes(":"));
      const cnt = Math.max(2, list.length);
      if ($("#set-swarm-count")) $("#set-swarm-count").value = cnt;
      patchSettings({ swarm_bot_count: cnt });
    });
    $("#set-swarm-group")?.addEventListener("change", (e) => patchSettings({ swarm_group_invite: e.target.value.trim() }));
    $("#set-swarm-clean")?.addEventListener("change", (e) => patchSettings({ swarm_auto_clean: e.target.checked }));
    $("#btn-toggle-swarm-tokens")?.addEventListener("click", () => $("#swarm-tokens-wrap")?.classList.toggle("hidden"));
    $("#btn-swarm-guide")?.addEventListener("click", () => $("#swarm-guide-box")?.classList.toggle("hidden"));
    $("#set-swarm-tokens")?.addEventListener("input", renderSwarmAdvisory);
    $("#set-swarm-tokens")?.addEventListener("change", (e) => {
      const list = e.target.value.split(/\r?\n/).map((x) => x.trim()).filter((x) => x.includes(":"));
      patchSettings({ swarm_bots: list });
    });
    $("#btn-check-swarm")?.addEventListener("click", async () => {
      const box = $("#swarm-health-status");
      if (!box) return;
      box.classList.remove("hidden");
      box.textContent = t("swarm.set_checking", "Проверяем подключение ботов и права в группе...");
      const res = await api().check_swarm_health_now();
      state.settings = (await api().get_init_state()).settings;
      if (!res || !res.ok) {
        box.textContent = res?.error || t("status.error", "Ошибка");
        return;
      }
      const bots = res.bots || [];
      const pillsHtml = bots.map((b) => {
        const cls = !b.ok ? "status-pill err" : (b.can_read ? "status-pill ok" : "status-pill");
        const stTxt = !b.ok ? "offline" : (b.can_read ? "ready" : (b.in_group ? "member" : "not in group"));
        return `<span class="${cls} mono">B${b.idx} @${escapeHtml(b.username)} (${escapeHtml(stTxt)})</span>`;
      }).join("");
      const headMsg = res.needs_admin_hint
        ? `<div style="color:var(--warn);">⚠ ${escapeHtml(t("swarm.set_admin_warn", ""))}</div>`
        : `<div style="color:var(--ok);">✓ ${escapeHtml(tf("swarm.set_ready_ok", { ready: res.ready_count, tot: res.total_checked, title: res.group_title || res.group_id }))}</div>`;
      box.innerHTML = `${headMsg}<div class="swarm-health-pills">${pillsHtml}</div>`;
    });

    $$(".gfx-card").forEach((b) => b.addEventListener("click", () => patchSettings({ graphics_mode: b.dataset.gfx })));
    $("#btn-font-folder")?.addEventListener("click", () => api().open_fonts_folder());
    $("#btn-lang-folder").addEventListener("click", () => api().open_languages_folder());
    $("#btn-lang-guide").addEventListener("click", () => $("#lang-guide-box").classList.toggle("hidden"));

    // Auto-refresh custom fonts & languages seamlessly without manual buttons
    window.addEventListener("focus", () => {
      refreshFonts(false);
      refreshLanguages(false);
    });
    setInterval(() => {
      if (state.currentTab === "settings" && !state.isSleeping) {
        refreshFonts(false);
        refreshLanguages(false);
      }
    }, 2500);
    $("#set-auto-heal").addEventListener("change", (e) => patchSettings({ auto_heal_stall: e.target.checked }));
    $("#set-realtime-opt")?.addEventListener("change", (e) => patchSettings({ realtime_speed_opt: e.target.checked }));
    $("#set-subfolder").addEventListener("change", (e) => patchSettings({ subfolder_by_source: e.target.checked }));
    $("#set-skip-same").addEventListener("change", (e) => patchSettings({ skip_same: e.target.checked }));
    $("#set-auto-continue").addEventListener("change", (e) => patchSettings({ auto_continue: e.target.checked }));
    $("#set-takeout").addEventListener("change", (e) => patchSettings({ takeout: e.target.checked }));
    $("#set-open-finish").addEventListener("change", (e) => patchSettings({ open_folder_on_finish: e.target.checked }));
    $("#set-sound-finish").addEventListener("change", (e) => patchSettings({ sound_on_finish: e.target.checked }));

    $("#btn-cmd-palette").addEventListener("click", openCmdPalette);
    $("#btn-open-guide")?.addEventListener("click", openTourWelcome);
    $("#btn-close-tour-welcome")?.addEventListener("click", () => closeTourWelcome(false));
    $("#btn-tour-skip")?.addEventListener("click", () => closeTourWelcome(false));
    $("#btn-tour-start")?.addEventListener("click", () => {
      closeTourWelcome(true);
      startTour();
    });
    $("#btn-tour-stop")?.addEventListener("click", stopTour);
    $("#btn-tour-prev")?.addEventListener("click", () => {
      if (state.tourStep > 0) renderTourStep(state.tourStep - 1);
    });
    $("#btn-tour-next")?.addEventListener("click", () => {
      const steps = getTourSteps();
      if (state.tourStep < steps.length - 1) renderTourStep(state.tourStep + 1);
      else stopTour();
    });
    window.addEventListener("resize", () => {
      if (state.tourActive) positionTourOverlay(state.tourDraggedPos);
    });
    let tourScrollRaf = 0;
    document.addEventListener("scroll", () => {
      if (!state.tourActive || tourScrollRaf) return;
      tourScrollRaf = requestAnimationFrame(() => {
        tourScrollRaf = 0;
        if (state.tourActive) positionTourOverlay(true);
      });
    }, true);
    setupTourPopoverDrag();
    $("#cmd-input").addEventListener("input", (e) => renderCmdList(e.target.value));
    $("#modal-cmd").addEventListener("click", (e) => {
      if (e.target === $("#modal-cmd")) $("#modal-cmd").classList.add("hidden");
    });
    $("#modal-chats").addEventListener("click", (e) => {
      if (e.target === $("#modal-chats")) $("#modal-chats").classList.add("hidden");
    });

    document.addEventListener("keydown", async (e) => {
      const inInput = ["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName || "");

      if (state.capturingCmdId && !$("#modal-cmd").classList.contains("hidden")) {
        e.preventDefault();
        e.stopPropagation();
        const capId = state.capturingCmdId;
        if (e.code === "Escape") {
          state.capturingCmdId = null;
          renderCmdList($("#cmd-input").value);
          return;
        }
        if (e.code === "Backspace" || e.code === "Delete") {
          const hk = { ...(state.settings?.hotkeys || {}), [capId]: "" };
          state.capturingCmdId = null;
          await patchSettings({ hotkeys: hk });
          renderCmdList($("#cmd-input").value);
          showToast(t("cmd.hk_cleared", "Комбинация снята"));
          return;
        }
        const combo = comboFromEvent(e);
        if (combo) {
          const hk = { ...(state.settings?.hotkeys || {}) };
          Object.keys(hk).forEach((k) => { if (hk[k] === combo) hk[k] = ""; });
          hk[capId] = combo;
          state.capturingCmdId = null;
          await patchSettings({ hotkeys: hk });
          renderCmdList($("#cmd-input").value);
          showToast(`${t("cmd.hk_saved", "Комбинация сохранена")}: ${combo}`);
        }
        return;
      }

      if (e.code === "Escape") {
        $("#modal-cmd").classList.add("hidden");
        $("#modal-chats").classList.add("hidden");
        $("#modal-unpack-options")?.classList.add("hidden");
        if (!$("#modal-qr").classList.contains("hidden")) {
          clearInterval(state.qrPollTimer);
          api().cancel_qr_login();
          $("#modal-qr").classList.add("hidden");
        }
        closeAllMenus();
        return;
      }

      const cmds = getCommands();
      for (const cmd of cmds) {
        if (!cmd.kbd) continue;
        if (cmd.id === "select_all" && inInput) continue;
        if (eventMatchesCombo(e, cmd.kbd)) {
          e.preventDefault();
          $("#modal-cmd").classList.add("hidden");
          cmd.run();
          return;
        }
      }
    });
  }

  // ==================== INTERACTIVE GUIDE TOUR ====================
  function getTourSteps() {
    const ru = isRuLang();
    return [
      {
        tab: "settings",
        target: ".session-box",
        required: true,
        title: ru ? "1. Сессия Telegram" : "1. Telegram Session",
        desc: ru
          ? "Выберите тип сессии (прямая общая или отдельная MarTg). Для прямой нажмите «Проверить аккаунт», для отдельной — «Вход по QR»."
          : "Choose your session mode (direct shared or independent MarTg). Click «Check account» for direct or «QR Login» for independent.",
        checkDone: () => {
          const ns = state.settings?.session_ns || "default";
          const st = state.sessionStatus || {};
          if (st.checked && (st.session_ns || ns) === ns) return !!st.ok;
          return !!(ns === "martg" ? state.sysInfo?.has_independent_session : state.sysInfo?.has_default_session);
        },
        doneText: ru ? "✓ Сессия активна — можно переходить дальше" : "✓ Session active — you can proceed",
        waitText: ru ? "⏳ Нажмите «Проверить аккаунт» или войдите через «Вход по QR»" : "⏳ Click «Check account» or sign in via «QR Login»",
      },
      {
        tab: "settings",
        target: ".proxy-actions-row",
        required: false,
        title: ru ? "2. Прокси (по желанию)" : "2. Proxy (Optional)",
        desc: ru
          ? "Если Telegram замедляется провайдером, нажмите «Найти прокси» — программа сама проверит активный прокси на ПК. Если прокси не нужен, просто нажмите «Далее»."
          : "If Telegram is throttled, click «Find proxy» to scan active proxies on your PC. Otherwise click Next.",
        checkDone: () => (state.settings?.proxy_mode || "none") !== "none",
        doneText: ru ? "✓ Прокси настроен" : "✓ Proxy configured",
      },
      {
        tab: "settings",
        target: ".swarm-settings-box",
        required: false,
        title: ru ? "3. Рой ботов и группа" : "3. Bot Swarm & Group",
        desc: ru
          ? "Для максимальной скорости укажите токены 2+ ботов, выберите группу кнопкой «Выбрать группу» и нажмите «Проверить рой и права». Можно пропустить и нажать «Далее»."
          : "For maximum speed, add 2+ bot tokens, pick a buffer group via «Pick group», and click «Check swarm & rights». Optional.",
        checkDone: () => !!(state.settings?.swarm_bots?.length >= 2 && (state.settings?.swarm_group_id || state.settings?.swarm_group_invite)),
        doneText: ru ? "✓ Рой ботов и группа настроены" : "✓ Swarm bots & group configured",
      },
      {
        tab: "downloads",
        target: ".folder-bar",
        required: false,
        title: ru ? "4. Папка сохранения" : "4. Download Folder",
        desc: ru
          ? "Выберите папку, куда сохранять скачанные файлы и распакованные архивы. По умолчанию всё складывается в AppData\\Local\\MarLanLan\\MarTgDonwloader\\downloads."
          : "Choose where files and extracted archives are saved.",
        checkDone: () => true,
      },
      {
        tab: "downloads",
        target: ".source-card",
        required: true,
        title: ru ? "5. Источник и список файлов" : "5. Source & File List",
        desc: ru
          ? "Выберите источник («Избранное», «Чат / Канал» или «По ссылкам») и нажмите «Загрузить список», чтобы увидеть файлы."
          : "Pick a source («Saved», «Chat / Channel», or «By Links») and click «Load list».",
        checkDone: () => (state.items && state.items.length > 0) || (state.settings?.last_source_mode === "links"),
        doneText: ru ? "✓ Список готов — можно выбирать файлы" : "✓ File list ready",
        waitText: ru ? "⏳ Нажмите «Загрузить список» (или выберите «По ссылкам»)" : "⏳ Click «Load list» (or switch to «By Links»)",
      },
      {
        tab: "downloads",
        target: "#btn-start-dl",
        required: false,
        title: ru ? "6. Запуск скачивания" : "6. Start Download",
        desc: ru
          ? "Отметьте файлы галочками и нажмите «Скачать». Во вкладке «Подробнее» отображается график скорости, работа каждого бота и распаковка архивов!"
          : "Check the files you need and click «Download». Track live bot progress and archive extraction in «Details».",
        checkDone: () => true,
      },
    ];
  }

  function setupTourPopoverDrag() {
    const pop = $("#tour-popover");
    if (!pop || pop.dataset.dragBound) return;
    pop.dataset.dragBound = "1";
    let dragging = false;
    let offsetX = 0;
    let offsetY = 0;

    pop.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      if (e.target.closest("button, a, input, label, select, textarea")) return;
      const r = pop.getBoundingClientRect();
      dragging = true;
      state.tourDraggedPos = true;
      offsetX = e.clientX - r.left;
      offsetY = e.clientY - r.top;
      pop.classList.add("dragging");
      e.preventDefault();
    });

    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const r = pop.getBoundingClientRect();
      const maxX = Math.max(8, window.innerWidth - r.width - 8);
      const maxY = Math.max(8, window.innerHeight - r.height - 8);
      const nx = Math.max(8, Math.min(maxX, e.clientX - offsetX));
      const ny = Math.max(8, Math.min(maxY, e.clientY - offsetY));
      pop.style.left = `${Math.round(nx)}px`;
      pop.style.top = `${Math.round(ny)}px`;
    });

    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      pop.classList.remove("dragging");
    });
  }

  function openTourWelcome() {
    if ($("#chk-tour-dismiss")) $("#chk-tour-dismiss").checked = !!state.settings?.onboarding_dismissed;
    $("#modal-tour-welcome")?.classList.remove("hidden");
  }

  async function closeTourWelcome(fromStart = false) {
    $("#modal-tour-welcome")?.classList.add("hidden");
    const dismiss = !!$("#chk-tour-dismiss")?.checked;
    if (dismiss !== !!state.settings?.onboarding_dismissed) {
      await patchSettings({ onboarding_dismissed: dismiss });
    } else if (!fromStart && dismiss) {
      await patchSettings({ onboarding_dismissed: true });
    }
  }

  function startTour() {
    state.tourActive = true;
    state.tourDraggedPos = false;
    const layer = $("#tour-layer");
    if (layer) {
      layer.classList.remove("hidden");
      requestAnimationFrame(() => layer.classList.add("visible"));
    }
    renderTourStep(0);
  }

  function stopTour() {
    state.tourActive = false;
    state.tourDraggedPos = false;
    const layer = $("#tour-layer");
    if (layer) {
      layer.classList.remove("visible");
      setTimeout(() => {
        if (!state.tourActive) layer.classList.add("hidden");
      }, 280);
    }
  }

  function renderTourStep(idx) {
    const steps = getTourSteps();
    const clamped = Math.max(0, Math.min(steps.length - 1, idx));
    state.tourStep = clamped;
    const step = steps[clamped];
    if (step.tab && state.currentTab !== step.tab) {
      switchTab(step.tab);
    }
    setTimeout(() => {
      const targetEl = document.querySelector(step.target);
      if (targetEl) {
        targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
      }
      setTimeout(() => positionTourOverlay(state.tourDraggedPos), 240);
    }, 80);
    refreshTourState();
  }

  function refreshTourState() {
    if (!state.tourActive) return;
    const steps = getTourSteps();
    const step = steps[state.tourStep];
    if (!step) return;
    const isLast = state.tourStep === steps.length - 1;
    const isDone = !!step.checkDone?.();

    if ($("#tour-step-badge")) {
      $("#tour-step-badge").textContent = tf("tour.step_fmt", { cur: state.tourStep + 1, tot: steps.length }, `Шаг ${state.tourStep + 1} / ${steps.length}`);
    }
    if ($("#tour-req-badge")) {
      $("#tour-req-badge").textContent = step.required
        ? t("tour.req_badge", "Обязательно")
        : t("tour.opt_badge", "По желанию");
      $("#tour-req-badge").className = `status-pill ${step.required ? (isDone ? "ok" : "warn") : ""}`;
    }
    if ($("#tour-title")) $("#tour-title").textContent = step.title;
    if ($("#tour-desc")) $("#tour-desc").textContent = step.desc;

    const stEl = $("#tour-status");
    if (stEl) {
      if (isDone && step.doneText) {
        stEl.textContent = step.doneText;
        stEl.className = "tour-pop-status done";
      } else if (step.required && !isDone && step.waitText) {
        stEl.textContent = step.waitText;
        stEl.className = "tour-pop-status";
      } else {
        stEl.className = "tour-pop-status hidden";
      }
    }

    if ($("#btn-tour-prev")) $("#btn-tour-prev").disabled = state.tourStep === 0;
    const nextBtn = $("#btn-tour-next");
    const nextLbl = $("#btn-tour-next-label");
    if (nextLbl) {
      nextLbl.textContent = isLast ? t("tour.done_btn", "Завершить") : t("tour.next", "Далее");
    }
    if (nextBtn) {
      nextBtn.disabled = !!(step.required && !isDone);
    }
    positionTourOverlay(state.tourDraggedPos);
  }

  function positionTourOverlay(keepUserPos = false) {
    if (!state.tourActive) return;
    const steps = getTourSteps();
    const step = steps[state.tourStep];
    const targetEl = step ? document.querySelector(step.target) : null;
    const spot = $("#tour-spotlight");
    const pop = $("#tour-popover");
    if (!spot || !pop || !targetEl) return;

    const r = targetEl.getBoundingClientRect();
    const pad = 8;
    const sx = Math.max(4, r.left - pad);
    const sy = Math.max(4, r.top - pad);
    const sw = Math.min(window.innerWidth - sx - 4, r.width + pad * 2);
    const sh = Math.min(window.innerHeight - sy - 4, r.height + pad * 2);

    spot.style.left = `${Math.round(sx)}px`;
    spot.style.top = `${Math.round(sy)}px`;
    spot.style.width = `${Math.round(Math.max(40, sw))}px`;
    spot.style.height = `${Math.round(Math.max(32, sh))}px`;

    const pRect = pop.getBoundingClientRect();
    if (keepUserPos && state.tourDraggedPos && pop.style.left && pop.style.top) {
      const curL = parseFloat(pop.style.left) || 12;
      const curT = parseFloat(pop.style.top) || 12;
      const maxX = Math.max(8, window.innerWidth - pRect.width - 8);
      const maxY = Math.max(8, window.innerHeight - pRect.height - 8);
      pop.style.left = `${Math.round(Math.max(8, Math.min(maxX, curL)))}px`;
      pop.style.top = `${Math.round(Math.max(8, Math.min(maxY, curT)))}px`;
      return;
    }

    const gap = 14;
    let pTop = sy + sh + gap;
    if (pTop + pRect.height > window.innerHeight - 12) {
      pTop = Math.max(12, sy - pRect.height - gap);
    }
    let pLeft = Math.max(12, Math.min(window.innerWidth - pRect.width - 12, sx));
    pop.style.top = `${Math.round(pTop)}px`;
    pop.style.left = `${Math.round(pLeft)}px`;
  }

  if (window.pywebview) {
    init();
  } else {
    window.addEventListener("pywebviewready", init);
  }
})();
