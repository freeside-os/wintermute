(function () {
  "use strict";

  const WM_CONFIG = {
    TOAST_DURATION_MS: 6000,
    POLL_INTERVAL_MS: 5000,
    CHAT_MIN_WIDTH_PX: 320,
    CHAT_RESERVED_WIDTH_PX: 520,
    CHAT_MAX_VIEWPORT_RATIO: 0.7,
  };

  // ---------------------------------------------------------------------------
  // Helpers
  // ---------------------------------------------------------------------------
  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) return meta.content;
    const match = document.cookie.match(/(?:^|;\s*)wintermute_csrf=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function formatLocalTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).replace("T", " ").slice(11, 19);
    return d.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function debounce(fn, ms) {
    let t = null;
    return function () {
      clearTimeout(t);
      t = setTimeout(fn, ms);
    };
  }

  // Keep in sync with _event_category() in rendering.py
  const NOISE_EVENTS = new Set(["COST_TICK", "LIVE_USAGE_TICK", "SCHEDULER_UPDATE", "STARTUP_RECONCILED"]);
  const ERROR_MARKERS = ["FAIL", "ERROR", "ESCALAT", "REJECT", "BLOCKED"];
  const FLOW_PREFIXES = ["STAGE_", "GATE_", "WORK_UNIT_", "TASK_", "READY_", "REVIEW_", "BUDGET_", "PAUSED"];
  function eventCategory(eventType) {
    const et = String(eventType || "").toUpperCase();
    if (ERROR_MARKERS.some((m) => et.includes(m))) return "error";
    if (et.startsWith("NETWORK_")) return "network";
    if (NOISE_EVENTS.has(et)) return "noise";
    if (FLOW_PREFIXES.some((p) => et.startsWith(p))) return "flow";
    if (et.startsWith("TOOL_") || et.startsWith("AGENT_")) return "tool";
    return "other";
  }

  function toast(message, tone) {
    let host = document.getElementById("wm-toasts");
    if (!host) {
      host = document.createElement("div");
      host.id = "wm-toasts";
      host.setAttribute("role", "status");
      host.setAttribute("aria-live", "polite");
      document.body.appendChild(host);
    }
    const el = document.createElement("div");
    el.className = "wm-toast wm-tone-" + (tone || "err");
    el.textContent = message;
    host.appendChild(el);
    setTimeout(() => el.remove(), WM_CONFIG.TOAST_DURATION_MS);
  }

  // ---------------------------------------------------------------------------
  // HTMX integration: CSRF header + surfaced errors
  // ---------------------------------------------------------------------------
  document.addEventListener("htmx:configRequest", function (event) {
    const verb = (event.detail.verb || "get").toUpperCase();
    if (verb !== "GET" && verb !== "HEAD" && verb !== "OPTIONS") {
      const token = getCsrfToken();
      if (token) event.detail.headers["X-CSRF-Token"] = token;
    }
  });

  document.addEventListener("htmx:responseError", function (event) {
    const xhr = event.detail.xhr;
    let msg = "Request failed (" + (xhr ? xhr.status : "?") + ")";
    try {
      const body = JSON.parse(xhr.responseText);
      if (body && body.error) msg = body.error;
    } catch (_e) { /* non-JSON body */ }
    toast(msg, "err");
  });

  // Track chat scroll state across HTMX swaps so reading older messages never jumps.
  const chatScrollState = {
    wasPinned: true,
    prevScrollTop: 0,
    prevMsgCount: 0,
  };

  const workspaceJobScrollState = {
    jobId: null,
    wasPinned: true,
    prevScrollTop: 0,
  };

  const reportScrollState = {
    prevScrollTop: 0,
  };

  function getChatScroller() {
    return document.querySelector(".wm-chat-scroll[data-autoscroll]");
  }

  function isPinnedToBottom(el) {
    if (!el) return true;
    return el.scrollHeight - el.scrollTop - el.clientHeight < 48;
  }

  document.addEventListener("htmx:beforeSwap", function (event) {
    const target = event.detail && event.detail.target;
    if (!target) return;
    if (target.id === "chat-log" || target.id === "session-chat") {
      const scroller = getChatScroller();
      if (scroller) {
        chatScrollState.wasPinned = isPinnedToBottom(scroller);
        chatScrollState.prevScrollTop = scroller.scrollTop;
      }
      const log = document.getElementById("chat-log");
      chatScrollState.prevMsgCount = log ? parseInt(log.dataset.msgCount || "0", 10) : 0;
    } else if (target.id === "workspace-job-detail") {
      const pre = document.getElementById("workspace-job-output");
      if (pre) {
        workspaceJobScrollState.jobId = pre.dataset.jobId || null;
        workspaceJobScrollState.wasPinned = isPinnedToBottom(pre);
        workspaceJobScrollState.prevScrollTop = pre.scrollTop;
      } else {
        workspaceJobScrollState.jobId = null;
        workspaceJobScrollState.wasPinned = true;
        workspaceJobScrollState.prevScrollTop = 0;
      }
    } else if (target.id === "completion-report-body") {
      reportScrollState.prevScrollTop = target.scrollTop;
    }
  });

  function maybeAutoOpenReport() {
    const body = document.getElementById("completion-report-body");
    const id = sessionId();
    if (!body || !id) return;
    const status = (body.dataset.reportStatus || "").toUpperCase();
    const ts = body.dataset.reportTs || "";
    if (!ts || (status !== "COMPLETED" && status !== "READY_FOR_REVIEW")) return;
    const seenKey = "wm:report-seen:" + id;
    try {
      if (sessionStorage.getItem(seenKey) === ts) return;
      sessionStorage.setItem(seenKey, ts);
    } catch (_e) { /* storage disabled */ }
    window.dispatchEvent(new CustomEvent("wm:open-review"));
  }

  function syncDrawerHeaderFromPanel() {
    const panel = document.getElementById("diff-review-panel");
    const drawer = document.getElementById("wm-diff-drawer");
    if (!panel || !drawer) return;
    const title = panel.dataset.drawerTitle || "Review & report";
    const inPlan = panel.dataset.planReview === "1";
    drawer.setAttribute("aria-label", title);
    const titleText = document.querySelector("#wm-diff-drawer-title [data-drawer-title-text]");
    if (titleText) titleText.textContent = title;
    const badge = document.querySelector("#wm-diff-drawer-title [data-drawer-diff-badge]");
    if (badge) badge.hidden = inPlan;
  }

  function refreshDiffPanelIfStale(nextStatus, nextPlanReview) {
    const panel = document.getElementById("diff-review-panel");
    const id = sessionId();
    if (!panel || !id || !window.htmx || busyIn("#diff-review-panel")) return;
    const curStatus = panel.dataset.taskStatus || "";
    const curPlan = panel.dataset.planReview || "0";
    if (
      (nextStatus && curStatus !== nextStatus) ||
      (nextPlanReview !== undefined && curPlan !== nextPlanReview)
    ) {
      runAjaxPartial("diff", "/api/sessions/" + encodeURIComponent(id) + "/diff", "#diff-review-panel");
    }
  }

  document.addEventListener("htmx:afterSwap", function (event) {
    const target = event.detail && event.detail.target;
    if (target) {
      if (target.id === "session-chat") {
        // User just submitted a message or HITL answer -> scroll to bottom.
        scrollChatToEnd();
      } else if (target.id === "chat-log") {
        const scroller = getChatScroller();
        if (scroller) {
          const newCount = parseInt(target.dataset.msgCount || "0", 10);
          if (chatScrollState.wasPinned && newCount > chatScrollState.prevMsgCount) {
            scroller.scrollTop = scroller.scrollHeight;
          } else {
            scroller.scrollTop = chatScrollState.prevScrollTop;
          }
        }
      } else if (target.id === "completion-report-body") {
        const body = document.getElementById("completion-report-body");
        if (body) {
          body.scrollTop = reportScrollState.prevScrollTop;
          refreshDiffPanelIfStale(
            (body.dataset.reportStatus || "").toUpperCase(),
            body.dataset.planReview
          );
        }
        maybeAutoOpenReport();
      } else if (target.id === "diff-review-panel") {
        syncDrawerHeaderFromPanel();
      } else if (target.id === "session-header") {
        refreshDiffPanelIfStale(
          (target.dataset.taskStatus || "").toUpperCase(),
          target.dataset.planReview
        );
      } else if (target.id === "workspace-job-detail") {
        const pre = document.getElementById("workspace-job-output");
        if (pre) {
          const sameJob = (pre.dataset.jobId || null) === workspaceJobScrollState.jobId;
          if (!sameJob || workspaceJobScrollState.wasPinned) {
            pre.scrollTop = pre.scrollHeight;
          } else {
            pre.scrollTop = workspaceJobScrollState.prevScrollTop;
          }
        }
      }
    }
    // Close any menu whose action just fired.
    document.querySelectorAll("details.wm-menu[open]").forEach((d) => d.removeAttribute("open"));
    // When a mutating header action (Resume/Pause/Cancel/etc.) completes, refresh the sidebar and panels too.
    if (
      target &&
      target.id === "session-header" &&
      event.detail.requestConfig &&
      event.detail.requestConfig.verb !== "get" &&
      window.htmx
    ) {
      htmx.trigger("#wm-shell-status", "wm:refresh");
      refreshPanels();
    }
  });

  document.addEventListener("htmx:afterRequest", function (event) {
    const cfg = event.detail && event.detail.requestConfig;
    const path = cfg && typeof cfg.path === "string" ? cfg.path : "";
    if (!path || !window.htmx) return;
    if (path.endsWith("/approve") || path.endsWith("/plan/approve")) {
      const id = sessionId();
      if (id && document.getElementById("diff-review-panel")) {
        runAjaxPartial("diff", "/api/sessions/" + encodeURIComponent(id) + "/diff", "#diff-review-panel");
      }
      refreshPanels(true);
    }
  });

  // ---------------------------------------------------------------------------
  // Invoker Commands polyfill (dialog[command="show-modal"|"close"])
  // ---------------------------------------------------------------------------
  if (!("commandForElement" in HTMLButtonElement.prototype)) {
    document.addEventListener("click", function (event) {
      const btn = event.target.closest("button[command][commandfor]");
      if (!btn) return;
      const target = document.getElementById(btn.getAttribute("commandfor"));
      if (!target || typeof target.showModal !== "function") return;
      const cmd = btn.getAttribute("command");
      if (cmd === "show-modal") target.showModal();
      else if (cmd === "close" || cmd === "request-close") target.close();
    });
  }

  // ---------------------------------------------------------------------------
  // Global click behaviours: copy chips, row links, menu dismissal
  // ---------------------------------------------------------------------------
  document.addEventListener("click", function (event) {
    const copyEl = event.target.closest("[data-copy]");
    if (copyEl) {
      event.preventDefault();
      const text = copyEl.getAttribute("data-copy");
      const done = () => {
        copyEl.setAttribute("data-copied", "");
        setTimeout(() => copyEl.removeAttribute("data-copied"), 1200);
      };
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(done, () => { });
      return;
    }

    const row = event.target.closest("tr[data-href]");
    if (row && !event.target.closest("a, button, input, select, textarea, label, form")) {
      if (event.ctrlKey || event.metaKey) window.open(row.dataset.href, "_blank");
      else window.location.href = row.dataset.href;
      return;
    }

    document.querySelectorAll("details.wm-menu[open]").forEach(function (d) {
      if (!d.contains(event.target)) d.removeAttribute("open");
    });
  });

  // ---------------------------------------------------------------------------
  // Keyboard: Ctrl+Enter submit, Ctrl+K palette, Esc closes menus, ?/[/]/d
  // ---------------------------------------------------------------------------
  function isEditableTarget(target) {
    if (!target || typeof target.closest !== "function") return false;
    if (target.isContentEditable) return true;
    const tag = target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    return Boolean(target.closest("[contenteditable]"));
  }

  document.addEventListener("keydown", function (event) {
    if (event.isComposing) return;
    const target = event.target;
    if (
      target && target.tagName === "TEXTAREA" && target.dataset.enterSubmit === "true" &&
      event.key === "Enter" && (event.ctrlKey || event.metaKey)
    ) {
      const form = target.closest("form");
      if (form) {
        event.preventDefault();
        form.requestSubmit();
      }
      return;
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      Palette.open();
      return;
    }
    if (event.key === "Escape") {
      document.querySelectorAll("details.wm-menu[open]").forEach((d) => d.removeAttribute("open"));
      return;
    }

    if (isEditableTarget(target)) return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;

    const openDialog = document.querySelector("dialog[open]");
    if (event.key === "?") {
      if (ShortcutsDialog.dialog && ShortcutsDialog.dialog.open) {
        event.preventDefault();
        ShortcutsDialog.close();
      } else if (!openDialog) {
        event.preventDefault();
        ShortcutsDialog.open();
      }
      return;
    }

    if (event.shiftKey || openDialog) return;

    if (event.key === "[") {
      event.preventDefault();
      Sidebar.toggle();
    } else if (event.key === "]") {
      event.preventDefault();
      window.dispatchEvent(new CustomEvent("wm:toggle-chat"));
    } else if (event.key === "d") {
      event.preventDefault();
      window.dispatchEvent(new CustomEvent("wm:toggle-review"));
    }
  });

  function scrollChatToEnd() {
    document.querySelectorAll("[data-autoscroll]").forEach((el) => { el.scrollTop = el.scrollHeight; });
  }

  // ---------------------------------------------------------------------------
  // Session detail: live event stream + throttled/coalesced panel refresh
  // ---------------------------------------------------------------------------
  const REFRESH_PANELS = /^(SCHEDULER_UPDATE|STAGE_|GATE_|WORK_UNIT_|TASK_|READY_|REVIEW_|BUDGET_|PAUSED|COST_TICK|LIVE_USAGE_TICK|AGENT_INTENT|ORCHESTRATOR_|TOOL_CALL_|NETWORK_EGRESS|MESSAGE_)/;
  const REFRESH_CHAT = /^(SCHEDULER_UPDATE|STAGE_|WORK_UNIT_|TASK_|READY_|REVIEW_|MESSAGE_)/;
  const REFRESH_INTERVAL_MS = 450;

  let pendingChat = false;
  let refreshTimer = null;
  let lastRefreshAt = 0;
  const inFlight = { header: false, work_units: false, chat_log: false, report: false, diff: false };
  const dirtyPartials = { header: false, work_units: false, chat_log: false, report: false, diff: false };

  function sessionId() {
    const root = document.querySelector("[data-session-id]");
    return root ? root.getAttribute("data-session-id") : null;
  }

  function busyIn(selector) {
    const el = document.querySelector(selector);
    if (!el) return true;
    const active = document.activeElement;
    if (active && el.contains(active) && active.matches("input, textarea, select")) {
      return true;
    }
    return !!el.querySelector("details.wm-menu[open]");
  }

  function runAjaxPartial(key, url, targetSelector, onBefore) {
    if (inFlight[key]) {
      dirtyPartials[key] = true;
      return;
    }
    const targetEl = document.querySelector(targetSelector);
    if (!targetEl) return;
    if (onBefore && !onBefore()) return;
    inFlight[key] = true;
    dirtyPartials[key] = false;
    let req;
    try {
      req = htmx.ajax("GET", url, { source: targetEl, target: targetEl, swap: "outerHTML" });
    } catch (_e) {
      inFlight[key] = false;
      return;
    }
    Promise.resolve(req).finally(function () {
      inFlight[key] = false;
      if (dirtyPartials[key]) {
        dirtyPartials[key] = false;
        if (key === "diff") {
          const id = sessionId();
          if (id && document.getElementById("diff-review-panel")) {
            runAjaxPartial("diff", "/api/sessions/" + encodeURIComponent(id) + "/diff", "#diff-review-panel");
          }
          return;
        }
        if (key === "chat_log") pendingChat = true;
        refreshPanels();
      }
    });
  }

  function executeRefreshPanels(forceChat) {
    const id = sessionId();
    if (!id || !window.htmx || document.hidden) return;
    lastRefreshAt = Date.now();
    const base = "/sessions/" + encodeURIComponent(id) + "?partial=";

    if (!busyIn("#session-header")) {
      runAjaxPartial("header", base + "header", "#session-header");
    } else {
      dirtyPartials.header = true;
    }

    runAjaxPartial("work_units", base + "work_units", "#work-units-panel");

    if (forceChat) pendingChat = true;
    if (pendingChat) {
      if (!busyIn("#chat-log")) {
        const log = document.getElementById("chat-log");
        const fp = log && log.dataset.chatFp ? "&fp=" + encodeURIComponent(log.dataset.chatFp) : "";
        runAjaxPartial("chat_log", base + "chat_log" + fp, "#chat-log", function () {
          pendingChat = false;
          return true;
        });
      }
      // Keep pendingChat = true if skipped while focused inside #chat-log.
    }

    if (document.getElementById("completion-report-body")) {
      runAjaxPartial("report", base + "report", "#completion-report-body");
    }
    htmx.trigger("#wm-shell-status", "wm:refresh");
  }

  function refreshPanels(immediate) {
    if (immediate) {
      if (refreshTimer) {
        clearTimeout(refreshTimer);
        refreshTimer = null;
      }
      executeRefreshPanels(true);
      return;
    }
    const elapsed = Date.now() - lastRefreshAt;
    if (elapsed >= REFRESH_INTERVAL_MS && !refreshTimer) {
      executeRefreshPanels(false);
      return;
    }
    if (!refreshTimer) {
      const wait = Math.max(50, REFRESH_INTERVAL_MS - elapsed);
      refreshTimer = setTimeout(function () {
        refreshTimer = null;
        executeRefreshPanels(false);
      }, wait);
    }
  }

  document.addEventListener("wm:refresh-panels", function () {
    const active = document.activeElement;
    const chatLog = document.getElementById("chat-log");
    if (active && chatLog && chatLog.contains(active) && typeof active.blur === "function") {
      active.blur();
    }
    pendingChat = true;
    refreshPanels(true);
  });

  document.addEventListener("focusout", function (event) {
    const chatLog = document.getElementById("chat-log");
    if (!pendingChat || !chatLog || !chatLog.contains(event.target)) return;
    setTimeout(function () {
      if (pendingChat && !busyIn("#chat-log")) {
        refreshPanels();
      }
    }, 0);
  });

  document.addEventListener("submit", function (event) {
    const chatLog = document.getElementById("chat-log");
    if (chatLog && chatLog.contains(event.target)) {
      const active = document.activeElement;
      if (active && chatLog.contains(active) && typeof active.blur === "function") {
        active.blur();
      }
    }
  });

  document.addEventListener("htmx:sseMessage", function (event) {
    const stream = document.getElementById("wm-event-stream");
    if (!stream || !event.detail || !event.detail.data) return;
    let parsed;
    try {
      parsed = JSON.parse(event.detail.data);
    } catch (_err) {
      return; // malformed frame
    }
    const etype = parsed.event_type || "EVENT";
    const cat = eventCategory(etype);
    const ts = formatLocalTime(parsed.timestamp);
    const meta = parsed.payload || parsed.metadata || {};
    const content =
      parsed.content ||
      (meta && (meta.content || meta.summary || meta.tool)) ||
      JSON.stringify(meta || {});
    const wuId = meta.work_unit_id || "";
    let wuLabel = "";
    if (wuId) {
      let labels = {};
      try {
        labels = JSON.parse(stream.dataset.wuLabels || "{}");
      } catch (_e) { /* ignore */ }
      const wuEl = document.querySelector('[data-wu-id="' + CSS.escape(wuId) + '"] .wm-wu-name');
      wuLabel = meta.work_unit_target || labels[wuId] || (wuEl ? wuEl.textContent.trim() : "") || wuId;
    } else if (meta.role === "orchestrator" || parsed.source === "session_runner" || parsed.source === "single_agent_service") {
      wuLabel = "orchestrator";
    }

    const container = stream.parentElement;
    const atTop = container.scrollTop < 40;

    const line = document.createElement("div");
    line.className = "wm-event-line wm-ev-" + cat;
    line.dataset.cat = cat;
    const wuKey = wuId || (wuLabel === "orchestrator" ? "orchestrator" : "");
    line.dataset.wu = wuKey;
    if (stream.dataset.wuFilter && wuKey !== stream.dataset.wuFilter) {
      line.hidden = true;
    }
    const tsSpan = document.createElement("span");
    tsSpan.className = "wm-faint";
    if (parsed.timestamp) tsSpan.title = parsed.timestamp;
    tsSpan.textContent = ts;
    const typeSpan = document.createElement("span");
    typeSpan.className = "wm-ev-type";
    typeSpan.textContent = etype;
    const wuSpan = document.createElement("span");
    wuSpan.className = "wm-ev-wu" + (wuId ? " is-wu" : "");
    if (wuKey) {
      wuSpan.dataset.wuKey = wuKey;
      wuSpan.dataset.wuLabel = wuLabel;
      wuSpan.title = "Filter by " + wuLabel + (wuId ? " (" + wuId + ")" : "");
    }
    wuSpan.textContent = wuLabel || "—";
    const bodySpan = document.createElement("span");
    bodySpan.textContent = String(content).slice(0, 600);
    line.append(tsSpan, typeSpan, wuSpan, bodySpan);
    stream.prepend(line);
    while (stream.children.length > 500) stream.removeChild(stream.lastChild);
    if (atTop) container.scrollTop = 0;

    document.dispatchEvent(new CustomEvent("wm:event", { detail: { cat: cat, type: etype } }));

    if (REFRESH_PANELS.test(etype)) {
      if (REFRESH_CHAT.test(etype)) pendingChat = true;
      refreshPanels();
    }
  });

  // ---------------------------------------------------------------------------
  // Alpine components
  // ---------------------------------------------------------------------------
  document.addEventListener("alpine:init", function () {
    window.Alpine.data("wmSession", function (opts) {
      const storeKey = "wm:session:" + opts.taskId;
      const chatKey = "wm:chat-open";
      const chatWidthKey = "wm:chatWidth";
      return {
        sel: "",
        diffOpen: !!opts.defaultDiffOpen,
        chatOpen: true,
        resizing: false,
        init() {
          this.$el.setAttribute("data-session-id", opts.taskId);
          try {
            const savedChat = localStorage.getItem(chatKey);
            if (savedChat !== null && !opts.waitingForInput) {
              this.chatOpen = savedChat === "1";
            }
            const savedWidth = parseFloat(localStorage.getItem(chatWidthKey) || "");
            if (Number.isFinite(savedWidth) && savedWidth > 0) {
              this.applyChatWidth(this.clampChatWidth(savedWidth));
            }
          } catch (_e) { /* storage disabled */ }
          this._onResize = () => {
            try {
              const savedWidth = parseFloat(localStorage.getItem(chatWidthKey) || "");
              if (Number.isFinite(savedWidth) && savedWidth > 0) {
                this.applyChatWidth(this.clampChatWidth(savedWidth));
              }
            } catch (_e) { /* ignore */ }
          };
          window.addEventListener("resize", this._onResize);
          const hash = (location.hash.match(/wu=([\w-]+)/) || [])[1];
          let saved = null;
          try { saved = localStorage.getItem(storeKey); } catch (_e) { /* storage disabled */ }
          const exists = (id) => id && document.querySelector('[data-wu-id="' + CSS.escape(id) + '"]');
          this.sel = [hash, saved, opts.defaultWu].find(exists) || opts.defaultWu || "";
          this.$nextTick(() => {
            scrollChatToEnd();
            maybeAutoOpenReport();
          });
          // Safety-net poll for cross-process / missed-SSE state transitions while visible.
          this._pollTimer = setInterval(() => {
            if (!document.hidden && sessionId() === opts.taskId) {
              pendingChat = true;
              refreshPanels();
            }
          }, WM_CONFIG.POLL_INTERVAL_MS);
        },
        destroy() {
          if (this._onResize) {
            window.removeEventListener("resize", this._onResize);
            this._onResize = null;
          }
          if (this._pollTimer) {
            clearInterval(this._pollTimer);
            this._pollTimer = null;
          }
        },
        sessionBodyEl() {
          return this.$refs.sessionBody || this.$el.querySelector(".wm-session-body");
        },
        clampChatWidth(px) {
          const body = this.sessionBodyEl();
          const containerWidth = (body && body.getBoundingClientRect().width) || window.innerWidth;
          const maxW = Math.max(
            WM_CONFIG.CHAT_MIN_WIDTH_PX,
            Math.min(
              window.innerWidth * WM_CONFIG.CHAT_MAX_VIEWPORT_RATIO,
              containerWidth - WM_CONFIG.CHAT_RESERVED_WIDTH_PX
            )
          );
          return Math.round(Math.max(WM_CONFIG.CHAT_MIN_WIDTH_PX, Math.min(maxW, px)));
        },
        applyChatWidth(px) {
          const body = this.sessionBodyEl();
          if (!body) return;
          if (px == null) {
            body.style.removeProperty("--wm-chat-width");
          } else {
            body.style.setProperty("--wm-chat-width", px + "px");
          }
        },
        startChatResize(event) {
          if (!this.chatOpen || (event.button && event.button !== 0)) return;
          const body = this.sessionBodyEl();
          if (!body) return;
          event.preventDefault();
          const handle = event.currentTarget;
          const pointerId = event.pointerId;
          this.resizing = true;
          if (handle && typeof handle.setPointerCapture === "function") {
            try { handle.setPointerCapture(pointerId); } catch (_e) { /* ignore */ }
          }
          let latestWidth = null;
          const onMove = (moveEvent) => {
            const rect = body.getBoundingClientRect();
            const rawWidth = rect.right - moveEvent.clientX;
            latestWidth = this.clampChatWidth(rawWidth);
            this.applyChatWidth(latestWidth);
          };
          const onEnd = () => {
            window.removeEventListener("pointermove", onMove);
            window.removeEventListener("pointerup", onEnd);
            window.removeEventListener("pointercancel", onEnd);
            if (handle && typeof handle.releasePointerCapture === "function") {
              try {
                if (handle.hasPointerCapture && handle.hasPointerCapture(pointerId)) {
                  handle.releasePointerCapture(pointerId);
                }
              } catch (_e) { /* ignore */ }
            }
            this.resizing = false;
            if (latestWidth !== null) {
              try { localStorage.setItem(chatWidthKey, String(latestWidth)); } catch (_e) { /* ignore */ }
            }
          };
          window.addEventListener("pointermove", onMove);
          window.addEventListener("pointerup", onEnd);
          window.addEventListener("pointercancel", onEnd);
        },
        resetChatWidth() {
          this.applyChatWidth(null);
          try { localStorage.removeItem(chatWidthKey); } catch (_e) { /* ignore */ }
        },
        select(id) {
          this.sel = id;
          try { localStorage.setItem(storeKey, id); } catch (_e) { /* ignore */ }
          history.replaceState(null, "", "#wu=" + id);
        },
        toggleChat() {
          this.chatOpen = !this.chatOpen;
          try { localStorage.setItem(chatKey, this.chatOpen ? "1" : "0"); } catch (_e) { /* ignore */ }
          if (this.chatOpen) {
            this.$nextTick(() => scrollChatToEnd());
          }
        },
      };
    });

    window.Alpine.data("wmEventDrawer", function () {
      const storeKey = "wm:event-filters";
      const defaults = { network: true, noise: true };
      let hidden = defaults;
      try { hidden = JSON.parse(localStorage.getItem(storeKey)) || defaults; } catch (_e) { /* ignore */ }
      return {
        open: false,
        hidden: hidden,
        wuFilter: "",
        wuFilterLabel: "",
        total: 0,
        errors: 0,
        cats: [
          { id: "flow", label: "Pipeline" },
          { id: "tool", label: "Tools" },
          { id: "error", label: "Errors" },
          { id: "network", label: "Network" },
          { id: "noise", label: "Cost/sched" },
          { id: "other", label: "Other" },
        ],
        init() {
          const lines = this.$el.querySelectorAll(".wm-event-line");
          this.total = lines.length;
          this.errors = this.$el.querySelectorAll(".wm-ev-error").length;
          this._onWmEvent = (e) => {
            this.total += 1;
            if (e.detail.cat === "error") {
              this.errors += 1;
              this.$el.open = true; // errors pop the drawer
            }
          };
          document.addEventListener("wm:event", this._onWmEvent);
        },
        destroy() {
          if (this._onWmEvent) {
            document.removeEventListener("wm:event", this._onWmEvent);
            this._onWmEvent = null;
          }
        },
        toggle(id) {
          this.hidden[id] = !this.hidden[id];
          try { localStorage.setItem(storeKey, JSON.stringify(this.hidden)); } catch (_e) { /* ignore */ }
        },
        onStreamClick(event) {
          const el = event.target.closest(".wm-ev-wu[data-wu-key]");
          if (!el) return;
          this.toggleWu(el.dataset.wuKey, el.dataset.wuLabel);
        },
        toggleWu(key, label) {
          if (!key) return;
          if (this.wuFilter === key) {
            this.clearWu();
          } else {
            this.wuFilter = key;
            this.wuFilterLabel = label || key;
            this.applyWuFilter();
          }
        },
        clearWu() {
          this.wuFilter = "";
          this.wuFilterLabel = "";
          this.applyWuFilter();
        },
        applyWuFilter() {
          const stream = document.getElementById("wm-event-stream");
          if (!stream) return;
          stream.dataset.wuFilter = this.wuFilter;
          stream.querySelectorAll(".wm-event-line").forEach((line) => {
            line.hidden = !!(this.wuFilter && line.dataset.wu !== this.wuFilter);
          });
        },
        classes() {
          return Object.keys(this.hidden).filter((k) => this.hidden[k]).map((k) => "hide-" + k).join(" ");
        },
        scrollToTop() {
          const s = this.$el.querySelector(".wm-events-stream");
          if (s) s.scrollTop = 0;
        },
      };
    });
  });

  // ---------------------------------------------------------------------------
  // Command palette (Ctrl+K)
  // ---------------------------------------------------------------------------
  const STATIC_COMMANDS = [
    { label: "Home — Quick guide", href: "/", group: "Go to" },
    { label: "Workspace — repos, PRs & just", href: "/workspace", group: "Go to" },
    { label: "Packages — build state & upstream watch", href: "/packages", group: "Go to" },
    { label: "Sessions", href: "/sessions", group: "Go to" },
    { label: "Sessions needing attention", href: "/sessions?group=attention", group: "Go to" },
    { label: "Operations — locks & worktrees", href: "/admin/operations", group: "Go to" },
    { label: "Budget & pricing", href: "/admin/budget", group: "Go to" },
    { label: "Memory", href: "/admin/memory", group: "Go to" },
    { label: "Platform", href: "/admin/platform", group: "Go to" },
    { label: "New session…", href: "/sessions?new=1", group: "Actions" },
  ];

  const Palette = {
    dialog: null, input: null, list: null, items: [], active: 0, seq: 0,
    setup() {
      this.dialog = document.getElementById("wm-palette");
      if (!this.dialog) return;
      this.input = this.dialog.querySelector("input");
      this.list = this.dialog.querySelector(".wm-palette-list");
      this.input.addEventListener("input", debounce(() => this.search(), 120));
      this.input.addEventListener("keydown", (e) => {
        if (e.key === "ArrowDown") { e.preventDefault(); this.move(1); }
        else if (e.key === "ArrowUp") { e.preventDefault(); this.move(-1); }
        else if (e.key === "Enter") {
          e.preventDefault();
          const it = this.items[this.active];
          if (it) window.location.href = it.href;
        }
      });
      this.dialog.addEventListener("click", (e) => { if (e.target === this.dialog) this.dialog.close(); });
      document.querySelectorAll("[data-palette-open]").forEach((b) => b.addEventListener("click", () => this.open()));
    },
    open() {
      if (!this.dialog) return;
      this.input.value = "";
      this.render(STATIC_COMMANDS);
      this.dialog.showModal();
      this.input.focus();
      this.search();
    },
    move(d) {
      if (!this.items.length) return;
      this.active = (this.active + d + this.items.length) % this.items.length;
      this.highlight();
    },
    highlight() {
      this.list.querySelectorAll("a").forEach((a, i) => {
        a.setAttribute("aria-selected", i === this.active ? "true" : "false");
        if (i === this.active) a.scrollIntoView({ block: "nearest" });
      });
    },
    search() {
      const q = this.input.value.trim().toLowerCase();
      const statics = STATIC_COMMANDS.filter((c) => !q || c.label.toLowerCase().includes(q));
      const mySeq = ++this.seq;
      fetch("/api/sessions?limit=8" + (q ? "&q=" + encodeURIComponent(q) : ""))
        .then((r) => r.json())
        .then((d) => {
          if (mySeq !== this.seq) return;
          const sessions = (d.sessions || []).map((s) => ({
            label: s.title, hint: s.status.toLowerCase().replace(/_/g, " "),
            href: "/sessions/" + s.id, group: q ? "Sessions" : "Recent sessions",
          }));
          this.render(statics.concat(sessions));
        })
        .catch(() => this.render(statics));
    },
    render(items) {
      this.items = items;
      this.active = 0;
      this.list.textContent = "";
      let group = null;
      items.forEach((it) => {
        if (it.group !== group) {
          group = it.group;
          const g = document.createElement("li");
          g.className = "wm-palette-group";
          g.textContent = group;
          this.list.appendChild(g);
        }
        const li = document.createElement("li");
        const a = document.createElement("a");
        a.href = it.href;
        a.textContent = it.label;
        if (it.hint) {
          const h = document.createElement("span");
          h.className = "wm-faint";
          h.textContent = it.hint;
          a.appendChild(h);
        }
        li.appendChild(a);
        this.list.appendChild(li);
      });
      if (!items.length) {
        const li = document.createElement("li");
        li.className = "wm-palette-group";
        li.textContent = "No matches";
        this.list.appendChild(li);
      }
      this.highlight();
    },
  };

  // ---------------------------------------------------------------------------
  // Inline diff review comments (persisted per session, batch-submitted)
  // ---------------------------------------------------------------------------
  function createReviewStore(keyPrefix) {
    return {
      key(id) {
        return keyPrefix + id;
      },
      load(id) {
        if (!id) return [];
        try {
          const raw = localStorage.getItem(this.key(id));
          const arr = raw ? JSON.parse(raw) : [];
          return Array.isArray(arr) ? arr : [];
        } catch (_e) {
          return [];
        }
      },
      save(id, list) {
        if (!id) return;
        try {
          if (list.length) localStorage.setItem(this.key(id), JSON.stringify(list));
          else localStorage.removeItem(this.key(id));
        } catch (_e) { /* storage disabled */ }
      },
    };
  }

  function createReviewCard({ id, labelText, bodyText, idAttr, editAttr, removeAttr }) {
    const card = document.createElement("div");
    card.className = "wm-dc-card";
    card.dataset[idAttr] = id;

    const head = document.createElement("div");
    head.className = "wm-dc-card-head";
    const loc = document.createElement("span");
    loc.className = "wm-mono";
    loc.textContent = labelText;
    const btns = document.createElement("span");
    btns.className = "wm-dc-actions";

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "wm-btn-ghost wm-btn-sm";
    editBtn.textContent = "Edit";
    editBtn.dataset[editAttr] = id;

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "wm-btn-ghost wm-btn-sm";
    delBtn.textContent = "Remove";
    delBtn.dataset[removeAttr] = id;

    btns.append(editBtn, delBtn);
    head.append(loc, btns);

    const body = document.createElement("div");
    body.className = "wm-dc-card-body";
    body.textContent = bodyText;

    card.append(head, body);
    return card;
  }

  async function postReviewFeedback({ url, payload, fallbackErr }) {
    const resp = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": getCsrfToken(),
      },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      let errMsg = fallbackErr + " (" + resp.status + ")";
      try {
        const errJson = await resp.json();
        if (errJson && errJson.error) errMsg = errJson.error;
      } catch (_e) { /* non-JSON */ }
      toast(errMsg, "err");
      return false;
    }
    return true;
  }

  const diffStore = createReviewStore("wm:diff-comments:");
  const DiffReview = {
    panel() {
      return document.getElementById("diff-review-panel");
    },
    taskId() {
      const p = this.panel();
      return p ? p.getAttribute("data-diff-review") : null;
    },
    key: diffStore.key,
    load: diffStore.load,
    save: diffStore.save,
    locLabel(c) {
      const path = c.repo ? c.repo + "/" + c.file : c.file;
      return c.line ? path + ":" + c.line : path;
    },
    findRow(panel, c) {
      const rows = panel.querySelectorAll("tr[data-diff-line]");
      for (const r of rows) {
        if (
          r.dataset.repo === (c.repo || "") &&
          r.dataset.file === (c.file || "") &&
          r.dataset.line === String(c.line || "") &&
          r.dataset.side === (c.side || "new")
        ) {
          return r;
        }
      }
      return null;
    },
    makeCard(c) {
      return createReviewCard({
        id: c.id,
        labelText: this.locLabel(c) + (c.side === "old" ? " (removed)" : ""),
        bodyText: c.body,
        idAttr: "dcId",
        editAttr: "dcEdit",
        removeAttr: "dcRemove",
      });
    },
    hydrate() {
      const panel = this.panel();
      const id = this.taskId();
      if (!panel || !id) return;

      panel.querySelectorAll("tr.wm-dc-saved").forEach((el) => el.remove());
      const list = this.load(id);

      const bar = document.getElementById("wm-diff-review-bar");
      const countEl = document.getElementById("wm-dc-count");
      const orphansEl = document.getElementById("wm-dc-orphans");

      const orphans = [];
      list.forEach((c) => {
        const anchor = this.findRow(panel, c);
        if (!anchor) {
          orphans.push(c);
          return;
        }
        let after = anchor;
        while (after.nextElementSibling && after.nextElementSibling.classList.contains("wm-dc-saved")) {
          after = after.nextElementSibling;
        }
        const tr = document.createElement("tr");
        tr.className = "wm-dc-row wm-dc-saved";
        const td = document.createElement("td");
        td.colSpan = 3;
        td.appendChild(this.makeCard(c));
        tr.appendChild(td);
        after.insertAdjacentElement("afterend", tr);
      });

      if (bar && countEl) {
        bar.hidden = list.length === 0;
        countEl.textContent = list.length + (list.length === 1 ? " comment" : " comments");
      }
      if (orphansEl) {
        orphansEl.textContent = "";
        orphansEl.hidden = orphans.length === 0;
        orphans.forEach((c) => orphansEl.appendChild(this.makeCard(c)));
      }
    },
    openComposer(anchorRow, existing) {
      const panel = this.panel();
      const id = this.taskId();
      if (!panel || !id || !anchorRow) return;
      panel.querySelectorAll("tr.wm-dc-composer-row").forEach((el) => el.remove());

      const tr = document.createElement("tr");
      tr.className = "wm-dc-row wm-dc-composer-row";
      const td = document.createElement("td");
      td.colSpan = 3;

      const box = document.createElement("div");
      box.className = "wm-dc-composer";

      const ta = document.createElement("textarea");
      ta.placeholder = "Write a review comment for this line… (Ctrl+Enter to save)";
      ta.value = existing ? existing.body : "";

      const actions = document.createElement("div");
      actions.className = "wm-dc-actions";

      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "wm-btn-ghost wm-btn-sm";
      cancelBtn.textContent = "Cancel";
      cancelBtn.addEventListener("click", () => tr.remove());

      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "wm-btn-sm";
      saveBtn.textContent = existing ? "Save comment" : "Add comment";

      const commit = () => {
        const text = ta.value.trim();
        if (!text) return;
        const list = this.load(id);
        if (existing) {
          const item = list.find((x) => x.id === existing.id);
          if (item) item.body = text;
        } else {
          const codeCell = anchorRow.querySelector(".wm-dl-code");
          const snippet = codeCell ? codeCell.textContent.trim().slice(0, 140) : "";
          list.push({
            id: "dc_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6),
            repo: anchorRow.dataset.repo || "",
            file: anchorRow.dataset.file || "",
            line: anchorRow.dataset.line || "",
            side: anchorRow.dataset.side || "new",
            snippet: snippet,
            body: text,
          });
        }
        this.save(id, list);
        tr.remove();
        this.hydrate();
      };

      saveBtn.addEventListener("click", commit);
      ta.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
          e.preventDefault();
          commit();
        } else if (e.key === "Escape") {
          e.preventDefault();
          tr.remove();
        }
      });

      actions.append(cancelBtn, saveBtn);
      box.append(ta, actions);
      td.appendChild(box);
      tr.appendChild(td);

      let insertAfter = anchorRow;
      while (insertAfter.nextElementSibling && insertAfter.nextElementSibling.classList.contains("wm-dc-saved")) {
        insertAfter = insertAfter.nextElementSibling;
      }
      insertAfter.insertAdjacentElement("afterend", tr);
      ta.focus();
    },
    formatMarkdown(list, note) {
      const grouped = new Map();
      list.forEach((c) => {
        const key = c.repo ? c.repo + "/" + c.file : c.file;
        if (!grouped.has(key)) grouped.set(key, []);
        grouped.get(key).push(c);
      });
      const out = ["Please address the following diff review comments:"];
      grouped.forEach((items, path) => {
        out.push("", "### `" + path + "`");
        items.forEach((c) => {
          const loc = c.line ? "Line " + c.line + (c.side === "old" ? " (removed)" : "") : "General";
          const code = c.snippet ? " (`" + c.snippet.replace(/`/g, "'") + "`)" : "";
          out.push("- **" + loc + "**" + code + ":");
          c.body.split("\n").forEach((ln) => out.push("  " + ln));
        });
      });
      if (note) {
        out.push("", "### Additional notes", note);
      }
      return out.join("\n");
    },
    async submit(btn) {
      const id = this.taskId();
      if (!id) return;
      const list = this.load(id);
      if (!list.length) return;
      const noteInput = document.getElementById("wm-dc-note");
      const note = noteInput ? noteInput.value.trim() : "";
      const feedback = this.formatMarkdown(list, note);

      const prevText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Submitting…";
      try {
        const ok = await postReviewFeedback({
          url: "/api/sessions/" + encodeURIComponent(id) + "/request-changes",
          payload: { feedback: feedback },
          fallbackErr: "Failed to submit review",
        });
        if (!ok) return;
        const n = list.length;
        this.save(id, []);
        if (noteInput) noteInput.value = "";
        this.hydrate();
        toast("Submitted " + n + (n === 1 ? " review comment" : " review comments") + " to agent.", "ok");
        pendingChat = true;
        refreshPanels();
      } catch (_err) {
        toast("Network error while submitting review comments.", "err");
      } finally {
        btn.disabled = false;
        btn.textContent = prevText;
      }
    },
    setup() {
      this.hydrate();
      document.addEventListener("htmx:afterSwap", (e) => {
        if (e.detail && e.detail.target && (e.detail.target.id === "diff-review-panel" || e.detail.target.querySelector?.("#diff-review-panel"))) {
          this.hydrate();
        }
      });
      document.addEventListener("click", (e) => {
        const addBtn = e.target.closest("[data-add-diff-comment]");
        if (addBtn) {
          e.preventDefault();
          const row = addBtn.closest("tr[data-diff-line]");
          if (row) this.openComposer(row, null);
          return;
        }
        const rmBtn = e.target.closest("[data-dc-remove]");
        if (rmBtn) {
          const id = this.taskId();
          const cid = rmBtn.getAttribute("data-dc-remove");
          if (id && cid) {
            this.save(id, this.load(id).filter((c) => c.id !== cid));
            this.hydrate();
          }
          return;
        }
        const editBtn = e.target.closest("[data-dc-edit]");
        if (editBtn) {
          const id = this.taskId();
          const panel = this.panel();
          const cid = editBtn.getAttribute("data-dc-edit");
          if (id && panel && cid) {
            const item = this.load(id).find((c) => c.id === cid);
            if (item) {
              const anchor = this.findRow(panel, item);
              if (anchor) this.openComposer(anchor, item);
            }
          }
          return;
        }
        if (e.target.closest("[data-dc-clear]")) {
          const id = this.taskId();
          if (id) {
            this.save(id, []);
            const noteInput = document.getElementById("wm-dc-note");
            if (noteInput) noteInput.value = "";
            this.hydrate();
          }
          return;
        }
        const submitBtn = e.target.closest("[data-dc-submit]");
        if (submitBtn) {
          this.submit(submitBtn);
        }
      });
    },
  };

  // ---------------------------------------------------------------------------
  // Inline plan review comments (persisted per session, batch-submitted)
  // ---------------------------------------------------------------------------
  const planStore = createReviewStore("wm:plan-comments:");
  const PlanReview = {
    container() {
      return document.getElementById("wm-plan-review-content");
    },
    taskId() {
      const c = this.container();
      return c ? c.getAttribute("data-plan-review") : null;
    },
    key: planStore.key,
    load: planStore.load,
    save: planStore.save,
    blocks(root) {
      if (!root) return [];
      return Array.from(root.querySelectorAll("h2, h3, p, li, pre")).filter(
        (el) => !el.matches("li > p")
      );
    },
    enhanceBlocks(root) {
      this.blocks(root).forEach((el, idx) => {
        if (!el.dataset.planBlockText) {
          el.dataset.planBlockText = (el.textContent || "").trim().slice(0, 240);
        }
        el.dataset.planBlockIdx = String(idx);
        el.classList.add("wm-pr-block");
        const hasBtn = Array.from(el.children || []).some(
          (ch) => ch.classList && ch.classList.contains("wm-pr-comment-btn")
        );
        if (!hasBtn) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "wm-pr-comment-btn";
          btn.setAttribute("data-add-plan-comment", "1");
          btn.setAttribute("aria-label", "Add comment on plan section");
          btn.title = "Comment on this section";
          btn.textContent = "+ Comment";
          el.appendChild(btn);
        }
      });
    },
    findBlock(root, c) {
      const list = this.blocks(root);
      if (typeof c.blockIdx === "number" && list[c.blockIdx]) {
        const candidate = list[c.blockIdx];
        if (!c.quote || candidate.dataset.planBlockText === c.quote) {
          return candidate;
        }
      }
      if (c.quote) {
        const exact = list.find((el) => el.dataset.planBlockText === c.quote);
        if (exact) return exact;
        const prefix = c.quote.slice(0, 80);
        const partial = list.find(
          (el) => el.dataset.planBlockText && el.dataset.planBlockText.startsWith(prefix)
        );
        if (partial) return partial;
      }
      return null;
    },
    makeCard(c) {
      const card = document.createElement("div");
      card.className = "wm-dc-card wm-pr-card";
      card.dataset.prId = c.id;

      const head = document.createElement("div");
      head.className = "wm-dc-card-head";
      const loc = document.createElement("span");
      loc.className = "wm-mono wm-truncate";
      const snippet = (c.quote || "Plan section").replace(/\s+/g, " ").slice(0, 64);
      loc.textContent = (c.tag ? "<" + c.tag + "> " : "") + snippet;
      const btns = document.createElement("span");
      btns.className = "wm-dc-actions";

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "wm-btn-ghost wm-btn-sm";
      editBtn.textContent = "Edit";
      editBtn.dataset.prEdit = c.id;

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "wm-btn-ghost wm-btn-sm";
      delBtn.textContent = "Remove";
      delBtn.dataset.prRemove = c.id;

      btns.append(editBtn, delBtn);
      head.append(loc, btns);

      const body = document.createElement("div");
      body.className = "wm-dc-card-body";
      body.textContent = c.body;

      card.append(head, body);
      return card;
    },
    insertNodeForBlock(anchor, node) {
      if (anchor.tagName === "LI") {
        anchor.appendChild(node);
      } else {
        let after = anchor;
        while (after.nextElementSibling && after.nextElementSibling.classList.contains("wm-pr-saved")) {
          after = after.nextElementSibling;
        }
        after.insertAdjacentElement("afterend", node);
      }
    },
    hydrate() {
      const root = this.container();
      const id = this.taskId();
      if (!root || !id) return;

      const panel = document.getElementById("diff-review-panel") || root;
      panel.querySelectorAll(".wm-pr-saved").forEach((el) => el.remove());
      this.enhanceBlocks(root);

      const list = this.load(id);
      const orphans = [];
      list.forEach((c) => {
        const anchor = this.findBlock(root, c);
        if (!anchor) {
          orphans.push(c);
          return;
        }
        const wrap = document.createElement("div");
        wrap.className = "wm-pr-saved";
        wrap.appendChild(this.makeCard(c));
        this.insertNodeForBlock(anchor, wrap);
      });

      const badgeEl = document.getElementById("wm-pr-count");
      const bar = document.getElementById("wm-plan-review-bar");
      const barCountEl = document.getElementById("wm-pr-bar-count");
      const orphansEl = document.getElementById("wm-pr-orphans");
      const hintEl = document.getElementById("wm-pr-submit-hint");
      const countText = list.length + (list.length === 1 ? " comment" : " comments");

      if (badgeEl) {
        badgeEl.hidden = list.length === 0;
        badgeEl.textContent = countText + " queued";
      }
      if (bar && barCountEl) {
        bar.hidden = list.length === 0;
        barCountEl.textContent = countText;
      }
      if (orphansEl) {
        orphansEl.textContent = "";
        orphansEl.hidden = orphans.length === 0;
        orphans.forEach((c) => orphansEl.appendChild(this.makeCard(c)));
      }
      if (hintEl) {
        hintEl.textContent = list.length
          ? countText + " queued and will be sent with any feedback above."
          : "Add inline comments above or enter feedback.";
      }
    },
    openComposer(anchor, existing) {
      const root = this.container();
      const id = this.taskId();
      if (!root || !id || !anchor) return;
      const panel = document.getElementById("diff-review-panel") || root;
      panel.querySelectorAll(".wm-pr-composer").forEach((el) => el.remove());

      const box = document.createElement("div");
      box.className = "wm-dc-composer wm-pr-composer";

      const ta = document.createElement("textarea");
      ta.placeholder = "Write a comment on this plan section… (Ctrl+Enter to save)";
      ta.value = existing ? existing.body : "";

      const actions = document.createElement("div");
      actions.className = "wm-dc-actions";

      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "wm-btn-ghost wm-btn-sm";
      cancelBtn.textContent = "Cancel";
      cancelBtn.addEventListener("click", () => box.remove());

      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "wm-btn-sm";
      saveBtn.textContent = existing ? "Save comment" : "Add comment";

      const commit = () => {
        const text = ta.value.trim();
        if (!text) return;
        const list = this.load(id);
        if (existing) {
          const item = list.find((x) => x.id === existing.id);
          if (item) item.body = text;
        } else {
          list.push({
            id: "pc_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6),
            blockIdx: parseInt(anchor.dataset.planBlockIdx || "0", 10),
            tag: (anchor.tagName || "").toLowerCase(),
            quote: anchor.dataset.planBlockText || "",
            body: text,
          });
        }
        this.save(id, list);
        box.remove();
        this.hydrate();
      };

      saveBtn.addEventListener("click", commit);
      ta.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
          e.preventDefault();
          commit();
        } else if (e.key === "Escape") {
          e.preventDefault();
          box.remove();
        }
      });

      actions.append(cancelBtn, saveBtn);
      box.append(ta, actions);
      this.insertNodeForBlock(anchor, box);
      ta.focus();
    },
    formatMarkdown(list, note) {
      const out = [];
      if (list.length) {
        out.push("Please revise the plan based on the following inline comments:");
        list.forEach((c) => {
          const lines = String(c.quote || "").trim().split("\n").filter(Boolean);
          out.push("");
          if (lines.length) {
            lines.forEach((ln) => out.push("> " + ln));
          } else {
            out.push("> (Plan section)");
          }
          out.push("");
          out.push(c.body);
        });
      }
      if (note) {
        if (out.length) out.push("", "### General feedback");
        out.push(note);
      }
      return out.join("\n");
    },
    async submit(formOrBtn) {
      const id = this.taskId();
      if (!id) return;
      const list = this.load(id);
      const noteInput = document.getElementById("wm-pr-note");
      const note = noteInput ? noteInput.value.trim() : "";
      if (!list.length && !note) {
        toast("Add at least one inline plan comment or general feedback.", "err");
        if (noteInput) noteInput.focus();
        return;
      }
      const feedback = this.formatMarkdown(list, note);
      const form = formOrBtn && formOrBtn.closest ? formOrBtn.closest("form") : null;
      const btn = (form && form.querySelector("[data-pr-submit]")) || document.querySelector("[data-pr-submit]");
      const prevText = btn ? btn.textContent : "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Submitting…";
      }
      try {
        const ok = await postReviewFeedback({
          url: "/api/sessions/" + encodeURIComponent(id) + "/plan/request-changes",
          payload: { feedback: feedback },
          fallbackErr: "Failed to request plan changes",
        });
        if (!ok) return;
        this.save(id, []);
        if (noteInput) noteInput.value = "";
        this.hydrate();
        toast("Submitted plan revision request.", "ok");
        window.dispatchEvent(new CustomEvent("wm:close-review"));
        pendingChat = true;
        refreshPanels(true);
      } catch (_err) {
        toast("Network error while submitting plan changes.", "err");
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = prevText;
        }
      }
    },
    setup() {
      this.hydrate();
      document.addEventListener("htmx:afterSwap", (e) => {
        if (e.detail && e.detail.target && (e.detail.target.id === "diff-review-panel" || e.detail.target.querySelector?.("#wm-plan-review-content"))) {
          this.hydrate();
        }
      });
      document.addEventListener("click", (e) => {
        const addBtn = e.target.closest("[data-add-plan-comment]");
        if (addBtn) {
          e.preventDefault();
          const block = addBtn.closest(".wm-pr-block");
          if (block) this.openComposer(block, null);
          return;
        }
        const rmBtn = e.target.closest("[data-pr-remove]");
        if (rmBtn) {
          const id = this.taskId();
          const cid = rmBtn.getAttribute("data-pr-remove");
          if (id && cid) {
            this.save(id, this.load(id).filter((c) => c.id !== cid));
            this.hydrate();
          }
          return;
        }
        const editBtn = e.target.closest("[data-pr-edit]");
        if (editBtn) {
          const id = this.taskId();
          const root = this.container();
          const cid = editBtn.getAttribute("data-pr-edit");
          if (id && root && cid) {
            const item = this.load(id).find((c) => c.id === cid);
            if (item) {
              const anchor = this.findBlock(root, item);
              if (anchor) this.openComposer(anchor, item);
            }
          }
          return;
        }
        if (e.target.closest("[data-pr-clear]")) {
          const id = this.taskId();
          if (id) {
            this.save(id, []);
            this.hydrate();
          }
        }
      });
      document.addEventListener("submit", (e) => {
        const form = e.target;
        if (form && form.matches && form.matches("form[data-plan-request-changes-form]")) {
          e.preventDefault();
          this.submit(form);
        }
      });
    },
  };

  const ShortcutsDialog = {
    dialog: null,
    setup() {
      this.dialog = document.getElementById("wm-shortcuts-dialog");
      if (!this.dialog) return;
      this.dialog.addEventListener("click", (e) => {
        if (e.target === this.dialog) this.close();
      });
      this.dialog.querySelectorAll("[data-shortcuts-close]").forEach((btn) => {
        btn.addEventListener("click", () => this.close());
      });
      document.querySelectorAll("[data-shortcuts-open]").forEach((btn) => {
        btn.addEventListener("click", () => this.open());
      });
    },
    open() {
      if (!this.dialog || this.dialog.open) return;
      this.dialog.showModal();
    },
    close() {
      if (!this.dialog || !this.dialog.open) return;
      this.dialog.close();
    },
  };

  const Sidebar = {
    key: "wm.sidebarCollapsed",
    syncButtons() {
      const collapsed = Boolean(
        document.body &&
          document.body.classList &&
          document.body.classList.contains("wm-sidebar-collapsed")
      );
      document.querySelectorAll("[data-sidebar-toggle]").forEach(function (btn) {
        btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
        btn.setAttribute("title", collapsed ? "Expand sidebar ([)" : "Collapse sidebar ([)");
      });
    },
    setCollapsed(collapsed) {
      if (document.body && document.body.classList) {
        document.body.classList.toggle("wm-sidebar-collapsed", !!collapsed);
      }
      try {
        localStorage.setItem(this.key, collapsed ? "1" : "0");
      } catch (_e) { /* storage disabled */ }
      this.syncButtons();
    },
    toggle() {
      const isCollapsed = Boolean(
        document.body &&
          document.body.classList &&
          document.body.classList.contains("wm-sidebar-collapsed")
      );
      this.setCollapsed(!isCollapsed);
    },
    setup() {
      this.syncButtons();
      const self = this;
      document.addEventListener("click", function (e) {
        if (e.target.closest("[data-sidebar-toggle]")) {
          self.toggle();
          return;
        }
        if (e.target.closest("[data-sidebar-expand]")) {
          self.setCollapsed(false);
        }
      });
    },
  };

  // ---------------------------------------------------------------------------
  // Screenshot attachments (paste, drag-and-drop, file picker, DataTransfer)
  // ---------------------------------------------------------------------------
  const Attachments = {
    MAX_FILES: 5,
    MAX_BYTES: 10 * 1024 * 1024,
    ALLOWED_TYPES: new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]),
    EXT_BY_TYPE: {
      "image/png": "png",
      "image/jpeg": "jpg",
      "image/webp": "webp",
      "image/gif": "gif",
    },
    TYPE_BY_EXT: {
      png: "image/png",
      jpg: "image/jpeg",
      jpeg: "image/jpeg",
      webp: "image/webp",
      gif: "image/gif",
    },
    _states: new WeakMap(),
    _setupDone: false,

    formatBytes(bytes) {
      if (bytes < 1024) return bytes + " B";
      if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
      return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    },
    pastedFilename(mimeType) {
      const d = new Date();
      const pad = (n) => String(n).padStart(2, "0");
      const stamp =
        d.getFullYear() +
        pad(d.getMonth() + 1) +
        pad(d.getDate()) +
        "-" +
        pad(d.getHours()) +
        pad(d.getMinutes()) +
        pad(d.getSeconds());
      const ext = this.EXT_BY_TYPE[mimeType] || "png";
      return "screenshot-" + stamp + "." + ext;
    },
    inferMime(file) {
      let mime = (file && file.type ? file.type : "").toLowerCase().trim();
      if (mime === "image/jpg") mime = "image/jpeg";
      if (mime) return mime;
      const name = (file && file.name ? file.name : "").toLowerCase();
      const dot = name.lastIndexOf(".");
      if (dot !== -1) {
        const ext = name.slice(dot + 1);
        if (this.TYPE_BY_EXT[ext]) return this.TYPE_BY_EXT[ext];
      }
      return "";
    },
    isFormVisible(form) {
      if (!form || !form.isConnected) return false;
      if (form.closest("[hidden]")) return false;
      const dlg = form.closest("dialog");
      if (dlg && !dlg.hasAttribute("open")) return false;
      return true;
    },
    isFormDisabled(form) {
      const input = form ? form.querySelector("[data-attachment-input]") : null;
      return !input || !!input.disabled;
    },
    activeDropzoneForm() {
      const openDialogForm = document.querySelector("dialog[open] form[data-attachment-dropzone]");
      if (openDialogForm && this.isFormVisible(openDialogForm) && !this.isFormDisabled(openDialogForm)) {
        return openDialogForm;
      }
      const chatForm = document.querySelector("#session-chat form[data-attachment-dropzone]");
      if (chatForm && this.isFormVisible(chatForm) && !this.isFormDisabled(chatForm)) {
        return chatForm;
      }
      const forms = document.querySelectorAll("form[data-attachment-dropzone]");
      for (const f of forms) {
        if (this.isFormVisible(f) && !this.isFormDisabled(f)) return f;
      }
      return null;
    },
    resolveDropForm(target) {
      const el = target && target.closest ? target : null;
      if (el) {
        const direct = el.closest("form[data-attachment-dropzone]");
        if (direct && this.isFormVisible(direct)) return direct;
        const chat = el.closest("#session-chat");
        if (chat) {
          const cf = chat.querySelector("form[data-attachment-dropzone]");
          if (cf && this.isFormVisible(cf)) return cf;
        }
        const dlg = el.closest("dialog[open]");
        if (dlg) {
          const df = dlg.querySelector("form[data-attachment-dropzone]");
          if (df && this.isFormVisible(df)) return df;
        }
      }
      return this.activeDropzoneForm();
    },
    resolvePasteForm(target) {
      const el = target && target.closest ? target : null;
      if (el) {
        const direct = el.closest("form[data-attachment-dropzone]");
        if (direct && this.isFormVisible(direct) && !this.isFormDisabled(direct)) return direct;
      }
      const openDialogForm = document.querySelector("dialog[open] form[data-attachment-dropzone]");
      if (openDialogForm && this.isFormVisible(openDialogForm) && !this.isFormDisabled(openDialogForm)) {
        return openDialogForm;
      }
      if (el && el.matches && el.matches('input, textarea, select, [contenteditable="true"]')) {
        return null;
      }
      return this.activeDropzoneForm();
    },
    hasFileDrag(e) {
      const dt = e && e.dataTransfer;
      if (!dt) return false;
      if (dt.files && dt.files.length > 0) return true;
      const types = dt.types ? Array.from(dt.types) : [];
      return types.includes("Files") || types.includes("application/x-moz-file");
    },
    setDragOver(activeForm) {
      document.querySelectorAll("form[data-attachment-dropzone].is-dragover").forEach((f) => {
        if (f !== activeForm) f.classList.remove("is-dragover");
      });
      if (activeForm) activeForm.classList.add("is-dragover");
    },
    clearAllDragOver() {
      document.querySelectorAll("form[data-attachment-dropzone].is-dragover").forEach((f) => {
        f.classList.remove("is-dragover");
      });
    },
    extractPastedImages(clipboardData) {
      if (!clipboardData) return [];
      const images = [];
      const seen = new Set();
      const pushIfImage = (f) => {
        if (!f) return;
        const mime = this.inferMime(f);
        if (!mime || !mime.startsWith("image/")) return;
        const key = (f.name || "") + ":" + f.size + ":" + mime + ":" + (f.lastModified || 0);
        if (seen.has(key)) return;
        seen.add(key);
        if (!f.type && mime && typeof File !== "undefined") {
          images.push(new File([f], f.name || this.pastedFilename(mime), { type: mime, lastModified: f.lastModified || Date.now() }));
        } else {
          images.push(f);
        }
      };
      const items = clipboardData.items ? Array.from(clipboardData.items) : [];
      for (const item of items) {
        if (item.kind === "file") {
          pushIfImage(item.getAsFile());
        }
      }
      const files = clipboardData.files ? Array.from(clipboardData.files) : [];
      for (const f of files) {
        pushIfImage(f);
      }
      return images;
    },
    getState(form) {
      if (!form) return null;
      let st = this._states.get(form);
      if (!st) {
        st = { pending: [], objectUrls: [] };
        this._states.set(form, st);
      }
      return st;
    },
    showError(form, msg) {
      const errorEl = form ? form.querySelector("[data-attachment-error]") : null;
      if (!errorEl) return;
      errorEl.textContent = msg || "";
      errorEl.hidden = !msg;
    },
    syncInputFiles(form) {
      const input = form ? form.querySelector("[data-attachment-input]") : null;
      const st = this.getState(form);
      if (!input || !st || typeof DataTransfer === "undefined") return;
      const dt = new DataTransfer();
      st.pending.forEach((f) => dt.items.add(f));
      input.files = dt.files;
    },
    render(form) {
      const previews = form ? form.querySelector("[data-attachment-previews]") : null;
      const st = this.getState(form);
      if (!previews || !st) return;

      st.objectUrls.forEach((u) => URL.revokeObjectURL(u));
      st.objectUrls = [];
      previews.textContent = "";
      previews.hidden = st.pending.length === 0;

      st.pending.forEach((file, idx) => {
        const chip = document.createElement("div");
        chip.className = "wm-attachment-chip";

        const img = document.createElement("img");
        img.className = "wm-attachment-thumb";
        img.alt = file.name || "screenshot";
        const url = URL.createObjectURL(file);
        st.objectUrls.push(url);
        img.src = url;

        const meta = document.createElement("div");
        meta.className = "wm-attachment-meta";
        const nameSpan = document.createElement("span");
        nameSpan.className = "wm-truncate";
        nameSpan.textContent = file.name || "screenshot.png";
        const sizeSpan = document.createElement("span");
        sizeSpan.className = "wm-faint";
        sizeSpan.textContent = this.formatBytes(file.size);
        meta.append(nameSpan, sizeSpan);

        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = "wm-attachment-remove";
        rmBtn.setAttribute("aria-label", "Remove " + (file.name || "screenshot"));
        rmBtn.textContent = "×";
        rmBtn.addEventListener("click", () => {
          st.pending.splice(idx, 1);
          this.showError(form, "");
          this.syncInputFiles(form);
          this.render(form);
        });

        chip.append(img, meta, rmBtn);
        previews.appendChild(chip);
      });
    },
    reset(form) {
      const st = this.getState(form);
      if (!st) return;
      st.pending = [];
      this.showError(form, "");
      this.syncInputFiles(form);
      this.render(form);
    },
    addFiles(form, fileList) {
      const st = this.getState(form);
      if (!st) return;
      const incoming = Array.from(fileList || []);
      if (!incoming.length) return;
      let errMsg = "";

      for (const rawFile of incoming) {
        if (st.pending.length >= this.MAX_FILES) {
          errMsg = "Maximum " + this.MAX_FILES + " screenshots per message.";
          break;
        }
        const mime = this.inferMime(rawFile);
        if (!this.ALLOWED_TYPES.has(mime)) {
          errMsg = "Unsupported image type. Use PNG, JPEG, WebP, or GIF.";
          continue;
        }
        if (rawFile.size > this.MAX_BYTES) {
          errMsg = "File '" + (rawFile.name || "image") + "' exceeds 10 MB limit.";
          continue;
        }
        let file = rawFile;
        if (!file.name || file.name === "image.png" || file.name === "blob" || !file.type) {
          const baseName =
            file.name && file.name !== "image.png" && file.name !== "blob"
              ? file.name
              : this.pastedFilename(mime);
          file = new File([rawFile], baseName, {
            type: mime,
            lastModified: rawFile.lastModified || Date.now(),
          });
        }
        const dup = st.pending.some(
          (p) => p.name === file.name && p.size === file.size && p.lastModified === file.lastModified
        );
        if (!dup) st.pending.push(file);
      }

      this.showError(form, errMsg);
      this.syncInputFiles(form);
      this.render(form);
    },
    setup() {
      if (this._setupDone) return;
      this._setupDone = true;

      document.addEventListener("click", (e) => {
        const trigger = e.target && e.target.closest ? e.target.closest("[data-attachment-trigger]") : null;
        if (!trigger) return;
        const form = trigger.closest("form[data-attachment-dropzone]");
        if (!form) return;
        const input = form.querySelector("[data-attachment-input]");
        if (input && !input.disabled) {
          input.value = "";
          input.click();
        }
      });

      document.addEventListener("change", (e) => {
        const target = e.target;
        if (!target || !target.matches || !target.matches("[data-attachment-input]")) return;
        const form = target.closest("form[data-attachment-dropzone]");
        if (!form || target.disabled) return;
        if (target.files && target.files.length) {
          this.addFiles(form, target.files);
        }
      });

      document.addEventListener("paste", (e) => {
        const imageFiles = this.extractPastedImages(e.clipboardData);
        if (imageFiles.length === 0) return;
        const form = this.resolvePasteForm(e.target);
        if (!form || this.isFormDisabled(form)) return;
        e.preventDefault();
        this.addFiles(form, imageFiles);
      });

      document.addEventListener("dragenter", (e) => {
        if (!this.hasFileDrag(e)) return;
        const active = this.activeDropzoneForm();
        if (!active) return;
        e.preventDefault();
        const form = this.resolveDropForm(e.target);
        if (form && !this.isFormDisabled(form)) {
          this.setDragOver(form);
        }
      });

      document.addEventListener("dragover", (e) => {
        if (!this.hasFileDrag(e)) return;
        const active = this.activeDropzoneForm();
        if (!active) return;
        e.preventDefault();
        const form = this.resolveDropForm(e.target);
        if (form && !this.isFormDisabled(form)) {
          if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
          this.setDragOver(form);
        } else if (e.dataTransfer) {
          e.dataTransfer.dropEffect = "none";
        }
      });

      document.addEventListener("dragleave", (e) => {
        if (!this.hasFileDrag(e)) return;
        if (e.relatedTarget === null || !document.contains(e.relatedTarget)) {
          this.clearAllDragOver();
        }
      });

      document.addEventListener("drop", (e) => {
        this.clearAllDragOver();
        if (!this.hasFileDrag(e)) return;
        const active = this.activeDropzoneForm();
        if (!active) return;
        e.preventDefault();
        const form = this.resolveDropForm(e.target);
        if (form && !this.isFormDisabled(form) && e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
          this.addFiles(form, e.dataTransfer.files);
        }
      });

      document.addEventListener("submit", (e) => {
        const form = e.target;
        if (!form || !form.matches || !form.matches("form[data-attachment-dropzone]")) return;
        const st = this.getState(form);
        const textEl = form.querySelector('textarea[name="content"], textarea[name="prompt"]');
        if (textEl && !textEl.disabled) {
          const hasText = textEl.value.trim().length > 0;
          if (!hasText && (!st || st.pending.length === 0)) {
            e.preventDefault();
            e.stopImmediatePropagation();
            this.showError(form, "Enter a message or attach at least one screenshot.");
            textEl.focus();
            return;
          }
        }
        this.showError(form, "");
        this.syncInputFiles(form);
      }, true);

      document.addEventListener("reset", (e) => {
        const form = e.target;
        if (form && form.matches && form.matches("form[data-attachment-dropzone]")) {
          this.reset(form);
        }
      });

      document.addEventListener("htmx:afterRequest", (e) => {
        const form = e.target;
        if (e.detail && e.detail.successful && form && form.matches && form.matches("form[data-attachment-dropzone]")) {
          this.reset(form);
        }
      });

      document.addEventListener("close", (e) => {
        const dlg = e.target;
        if (dlg && dlg.tagName === "DIALOG") {
          dlg.querySelectorAll("form[data-attachment-dropzone]").forEach((f) => this.reset(f));
        }
      }, true);
    },
    initAll(root) {
      this.setup();
      const scope = root || document;
      scope.querySelectorAll("form[data-attachment-dropzone]").forEach((form) => {
        this.getState(form);
      });
    },
  };

  // ---------------------------------------------------------------------------
  // Click-to-zoom image lightbox
  // ---------------------------------------------------------------------------
  const Lightbox = {
    dialog: null,
    img: null,
    caption: null,
    ensure() {
      if (this.dialog) return this.dialog;
      const dlg = document.createElement("dialog");
      dlg.id = "wm-lightbox";
      dlg.className = "wm-lightbox";
      dlg.setAttribute("aria-label", "Screenshot preview");

      const bar = document.createElement("div");
      bar.className = "wm-lightbox-bar";
      const cap = document.createElement("span");
      cap.className = "wm-mono wm-small wm-truncate";
      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "wm-btn-ghost wm-btn-sm";
      closeBtn.setAttribute("aria-label", "Close preview");
      closeBtn.textContent = "×";
      closeBtn.addEventListener("click", () => dlg.close());
      bar.append(cap, closeBtn);

      const img = document.createElement("img");
      img.className = "wm-lightbox-img";
      img.alt = "";

      dlg.append(bar, img);
      dlg.addEventListener("click", (e) => {
        if (e.target === dlg) dlg.close();
      });
      document.body.appendChild(dlg);
      this.dialog = dlg;
      this.img = img;
      this.caption = cap;
      return dlg;
    },
    setup() {
      document.addEventListener("click", (e) => {
        const link = e.target.closest("[data-lightbox-src]");
        if (!link) return;
        const dlg = this.ensure();
        if (typeof dlg.showModal !== "function") return; // graceful fallback to target="_blank"
        e.preventDefault();
        const src = link.getAttribute("data-lightbox-src");
        const title = link.getAttribute("data-lightbox-title") || "Screenshot";
        this.img.src = src;
        this.img.alt = title;
        this.caption.textContent = title;
        dlg.showModal();
      });
    },
  };

  document.addEventListener("htmx:afterSwap", function (event) {
    const target = event.detail && event.detail.target;
    if (target) Attachments.initAll(target.parentElement || document);
  });

  Attachments.setup();

  function onDomReady() {
    document.querySelectorAll("[data-local-time]").forEach(function (el) {
      const formatted = formatLocalTime(el.getAttribute("data-local-time"));
      if (formatted) el.textContent = formatted;
    });
    Sidebar.setup();
    Palette.setup();
    ShortcutsDialog.setup();
    DiffReview.setup();
    PlanReview.setup();
    syncDrawerHeaderFromPanel();
    Attachments.initAll(document);
    Lightbox.setup();
    // /sessions?new=1 opens the New Session dialog directly.
    if (new URLSearchParams(location.search).get("new") === "1") {
      const dlg = document.getElementById("new-session-dialog");
      if (dlg) dlg.showModal();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", onDomReady);
  } else {
    onDomReady();
  }

  // Exposed for templates and unit tests.
  window.wm = {
    getCsrfToken: getCsrfToken,
    toast: toast,
    Attachments: Attachments,
    DiffReview: DiffReview,
    PlanReview: PlanReview,
  };
})();
