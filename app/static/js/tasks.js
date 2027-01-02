// Poll /tasks/fragment every 4 seconds and swap server-rendered task regions.
// Preserves filter inputs, open <details>, active keyboard focus, selected incident,
// queue scroll position, localStorage verification checklists, and sidebar badge count.
(function () {
  const liveStatus = document.getElementById("tasks-live-status");
  const warningHost = document.getElementById("tasks-poll-warning");
  if (!liveStatus) return;

  const REGION_IDS = [
    "tasks-attention-region",
    "tasks-progress-region",
    "tasks-finished-region",
  ];
  const INTERVAL_MS = 4000;
  const CHECKLIST_PREFIX = "ops-dras.verify.v1.";

  let timerId = null;
  let controller = null;
  let stopped = false;
  let inFlight = false;
  let lastUpdated = "";
  let activeWarningKey = null;

  const selectedByGroup = {
    attention: null,
    progress: null,
  };

  const initialMatch = liveStatus.textContent.match(/Updated\s+([0-9:]+\s+UTC)/);
  if (initialMatch) lastUpdated = initialMatch[1];

  function clearEl(el) {
    if (el) el.replaceChildren();
  }

  function initSelectedFromDom() {
    Object.keys(selectedByGroup).forEach((group) => {
      const active = document.querySelector(`.inc-queue-card.is-selected[data-queue-id] a[data-select-group="${group}"]`);
      if (active && active.dataset.selectTask) {
        selectedByGroup[group] = active.dataset.selectTask;
      }
    });
  }

  function clearGroupSelection(group) {
    selectedByGroup[group] = null;
    const split = document.querySelector(`.inc-split[data-split-group="${group}"]`);
    if (!split) return;
    split.querySelectorAll(".inc-queue-card[data-queue-id]").forEach((card) => {
      card.classList.remove("is-selected");
      const link = card.querySelector("a[data-select-task]");
      if (link) link.setAttribute("aria-current", "false");
    });
    split.querySelectorAll(`.inc-detail-card[data-detail-group="${group}"]`).forEach((detail) => {
      detail.hidden = true;
    });
  }

  function applySelected(group, taskId, allowFallback) {
    const split = document.querySelector(`.inc-split[data-split-group="${group}"]`);
    if (!split) return;
    const queueCards = Array.from(split.querySelectorAll(".inc-queue-card[data-queue-id]"));
    const detailCards = Array.from(split.querySelectorAll(`.inc-detail-card[data-detail-group="${group}"]`));
    if (!queueCards.length || !detailCards.length) return;

    const validIds = new Set(queueCards.map((c) => c.dataset.queueId));
    const requested = taskId ? String(taskId) : "";
    let targetId = "";
    if (requested && validIds.has(requested)) {
      targetId = requested;
    } else if (allowFallback) {
      targetId = queueCards[0].dataset.queueId;
    } else {
      clearGroupSelection(group);
      return;
    }
    selectedByGroup[group] = targetId;

    queueCards.forEach((card) => {
      const isSel = card.dataset.queueId === targetId;
      card.classList.toggle("is-selected", isSel);
      const link = card.querySelector("a[data-select-task]");
      if (link) link.setAttribute("aria-current", isSel ? "true" : "false");
    });

    detailCards.forEach((detail) => {
      detail.hidden = detail.dataset.taskId !== targetId;
    });
  }

  function checklistStorageKey(box) {
    if (!box) return null;
    const user = (box.dataset.checklistUser || "").trim();
    const taskId = (box.dataset.checklistTask || "").trim();
    if (!user || !taskId) return null;
    return `${CHECKLIST_PREFIX}${encodeURIComponent(user)}.${encodeURIComponent(taskId)}`;
  }

  function loadChecklistState(box) {
    const key = checklistStorageKey(box);
    if (!key) return [];
    try {
      const raw = window.localStorage.getItem(key);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (_err) {
      return [];
    }
  }

  function saveChecklistState(box, checkedIndices) {
    const key = checklistStorageKey(box);
    if (!key) return;
    try {
      window.localStorage.setItem(key, JSON.stringify(checkedIndices));
    } catch (_err) {
      // Ignore storage quota/privacy mode failures; checkboxes remain interactive in memory.
    }
  }

  function hydrateChecklists(root) {
    const scope = root || document;
    scope.querySelectorAll(".inc-checklist[data-checklist-task]").forEach((box) => {
      const saved = new Set(loadChecklistState(box));
      const inputs = Array.from(box.querySelectorAll('input[type="checkbox"][data-check-idx]'));
      let count = 0;
      inputs.forEach((cb) => {
        const idx = Number(cb.dataset.checkIdx);
        cb.checked = saved.has(idx);
        if (cb.checked) count += 1;
      });
      const countEl = box.querySelector("[data-checklist-count]");
      if (countEl) {
        countEl.textContent = checklistStorageKey(box)
          ? `${count} of ${inputs.length} checked locally`
          : `${count} of ${inputs.length} checked (session only)`;
      }
    });
  }

  function showWarning(message, linkHref, linkLabel) {
    if (!warningHost) return;
    const key = `${message}|${linkHref || ""}|${linkLabel || ""}`;
    if (!warningHost.hidden && activeWarningKey === key) return;
    activeWarningKey = key;
    clearEl(warningHost);

    const notice = document.createElement("div");
    notice.className = "notice notice-error";
    notice.setAttribute("role", "alert");
    notice.setAttribute("aria-live", "assertive");

    const body = document.createElement("div");
    body.className = "notice-body";
    const p = document.createElement("p");
    p.textContent = message;
    body.appendChild(p);
    notice.appendChild(body);

    if (linkHref && linkLabel) {
      const a = document.createElement("a");
      a.className = "btn btn-secondary";
      a.href = linkHref;
      a.textContent = linkLabel;
      notice.appendChild(a);
    }
    warningHost.appendChild(notice);
    warningHost.hidden = false;
  }

  function hideWarning() {
    if (!warningHost) return;
    activeWarningKey = null;
    clearEl(warningHost);
    warningHost.hidden = true;
  }

  function scheduleNext() {
    if (stopped || document.visibilityState === "hidden") return;
    clearTimeout(timerId);
    timerId = window.setTimeout(refresh, INTERVAL_MS);
  }

  function syncSidebarAttentionBadge(rawCount) {
    const num = Number.parseInt(rawCount, 10);
    if (Number.isNaN(num)) return;
    const tasksLink = document.querySelector('#main-nav a.nav-item[href="/tasks"]');
    if (!tasksLink) return;
    const existing = tasksLink.querySelector(".nav-count");
    if (num > 0) {
      const badge = existing || document.createElement("span");
      badge.className = "nav-count";
      badge.dataset.count = String(num);
      badge.title = num === 1 ? "1 task needing attention" : `${num} tasks needing attention`;
      badge.replaceChildren();
      const label = num > 99 ? "99+" : String(num);
      badge.appendChild(document.createTextNode(label));
      const sr = document.createElement("span");
      sr.className = "sr-only";
      sr.textContent = (num > 99 ? ` (${num} total)` : "") + (num === 1 ? " task needing attention" : " tasks needing attention");
      badge.appendChild(sr);
      if (!existing) tasksLink.appendChild(badge);
    } else if (existing) {
      existing.remove();
    }
  }

  function updateCounts(meta) {
    const map = [
      ["tab-count-attention", meta.dataset.countAttention],
      ["tab-count-in-progress", meta.dataset.countInProgress],
      ["tab-count-finished", meta.dataset.countFinished],
      ["kpi-count-attention", meta.dataset.countAttention],
      ["kpi-count-in-progress", meta.dataset.countInProgress],
    ];
    map.forEach(([id, val]) => {
      const el = document.getElementById(id);
      if (el && val !== undefined && el.textContent !== val) {
        el.textContent = val;
      }
    });
    const attnCard = document.getElementById("kpi-count-attention")?.closest(".inc-kpi");
    if (attnCard && meta.dataset.countAttention !== undefined) {
      attnCard.classList.toggle("is-warn", Number.parseInt(meta.dataset.countAttention, 10) > 0);
    }
    const progCard = document.getElementById("kpi-count-in-progress")?.closest(".inc-kpi");
    if (progCard && meta.dataset.countInProgress !== undefined) {
      progCard.classList.toggle("is-info", Number.parseInt(meta.dataset.countInProgress, 10) > 0);
    }
    if (meta.dataset.countAttention !== undefined) {
      syncSidebarAttentionBadge(meta.dataset.countAttention);
    }
  }

  function regionSignature(el) {
    const clone = el.cloneNode(true);
    clone.querySelectorAll("details").forEach((d) => d.removeAttribute("open"));
    clone.querySelectorAll(".inc-queue-card").forEach((c) => c.classList.remove("is-selected"));
    clone.querySelectorAll("a[data-select-task]").forEach((a) => a.removeAttribute("aria-current"));
    clone.querySelectorAll(".inc-detail-card").forEach((d) => d.removeAttribute("hidden"));
    clone.querySelectorAll('input[type="checkbox"][data-check-idx]').forEach((cb) => {
      cb.checked = false;
      cb.removeAttribute("checked");
    });
    clone.querySelectorAll("[data-checklist-count]").forEach((s) => { s.textContent = ""; });
    clone.querySelectorAll(".inc-copy-status").forEach((s) => {
      s.textContent = "";
      s.setAttribute("hidden", "");
      s.classList.remove("is-error", "is-ok");
    });
    return clone.innerHTML;
  }

  function swapRegion(currentEl, incomingEl, missingSelectedTaskId) {
    if (!currentEl || !incomingEl) return;
    if (regionSignature(currentEl) === regionSignature(incomingEl)) return;

    const openKeys = new Set();
    currentEl.querySelectorAll("details[open][data-detail-key]").forEach((d) => {
      openKeys.add(d.dataset.detailKey);
    });

    const queueEl = currentEl.querySelector(".inc-queue");
    const savedScrollTop = queueEl ? queueEl.scrollTop : 0;

    const active = document.activeElement;
    const focusKey =
      active && currentEl.contains(active) && active.dataset
        ? active.dataset.focusKey || null
        : null;

    const adopted = Array.from(incomingEl.childNodes, (node) => document.importNode(node, true));
    currentEl.replaceChildren(...adopted);

    const hasExplicitTask = new URLSearchParams(window.location.search).has("task");
    const allowFallback = !missingSelectedTaskId && !hasExplicitTask;

    Object.keys(selectedByGroup).forEach((group) => {
      const split = currentEl.querySelector(`.inc-split[data-split-group="${group}"]`);
      if (!split) return;
      if (missingSelectedTaskId) {
        clearGroupSelection(group);
      } else if (selectedByGroup[group]) {
        applySelected(group, selectedByGroup[group], allowFallback);
      } else if (allowFallback) {
        const firstCard = split.querySelector(".inc-queue-card.is-selected[data-queue-id]")
          || split.querySelector(".inc-queue-card[data-queue-id]");
        if (firstCard) applySelected(group, firstCard.dataset.queueId, true);
      }
    });
    hydrateChecklists(currentEl);

    const nextQueue = currentEl.querySelector(".inc-queue");
    if (nextQueue && savedScrollTop) nextQueue.scrollTop = savedScrollTop;

    openKeys.forEach((key) => {
      const match = currentEl.querySelector(`details[data-detail-key="${CSS.escape(key)}"]`);
      if (match) match.open = true;
    });

    if (focusKey) {
      const nextFocus = currentEl.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
      if (nextFocus && typeof nextFocus.focus === "function") {
        nextFocus.focus({ preventScroll: true });
      }
    }
  }

  async function refresh() {
    if (stopped || inFlight || document.visibilityState === "hidden") return;
    inFlight = true;
    controller = new AbortController();

    try {
      const resp = await fetch(`/tasks/fragment${window.location.search}`, {
        signal: controller.signal,
        headers: { Accept: "text/html" },
        cache: "no-store",
      });

      if (resp.status === 401 || resp.redirected || (resp.url && resp.url.includes("/login"))) {
        stopped = true;
        showWarning(
          "Your session has expired. Live updates paused.",
          "/login",
          "Sign in"
        );
        return;
      }

      if (!resp.ok) {
        showWarning(
          `Could not refresh tasks (HTTP ${resp.status}). Showing data from ${lastUpdated || "last load"}.`
        );
        return;
      }

      const html = await resp.text();
      const doc = new DOMParser().parseFromString(html, "text/html");
      const meta = doc.getElementById("tasks-fragment-data");
      if (!meta) {
        showWarning(`Could not refresh tasks. Showing data from ${lastUpdated || "last load"}.`);
        return;
      }

      const missingSelectedTaskId = (meta.dataset.missingSelectedTaskId || "").trim();
      REGION_IDS.forEach((id) => {
        swapRegion(document.getElementById(id), doc.getElementById(id), missingSelectedTaskId);
      });
      updateCounts(meta);

      if (meta.dataset.updatedUtc) {
        lastUpdated = meta.dataset.updatedUtc;
        liveStatus.textContent = `Updated ${lastUpdated}, refreshes every 4 seconds`;
      }
      hideWarning();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      showWarning(`Could not refresh tasks. Showing data from ${lastUpdated || "last load"}.`);
    } finally {
      inFlight = false;
      controller = null;
      scheduleNext();
    }
  }

  function selectCodeFallback(targetId) {
    if (!targetId || !window.getSelection) return;
    const codeEl = document.getElementById(targetId);
    if (!codeEl) return;
    const details = codeEl.closest("details");
    if (details) details.open = true;
    const range = document.createRange();
    range.selectNodeContents(codeEl);
    const sel = window.getSelection();
    if (sel) {
      sel.removeAllRanges();
      sel.addRange(range);
    }
  }

  function setCopyFeedback(btn, message, isError) {
    const statusId = btn.dataset.copyStatus;
    const statusEl = statusId ? document.getElementById(statusId) : null;
    if (!statusEl) return;
    statusEl.hidden = false;
    statusEl.textContent = message;
    statusEl.classList.toggle("is-error", Boolean(isError));
    statusEl.classList.toggle("is-ok", !isError);
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      clearTimeout(timerId);
      if (controller) controller.abort();
    } else if (!stopped) {
      clearTimeout(timerId);
      refresh();
    }
  });

  document.addEventListener("change", (event) => {
    const cb = event.target.closest('.inc-checklist input[type="checkbox"][data-check-idx]');
    if (!cb) return;
    const box = cb.closest(".inc-checklist[data-checklist-task]");
    if (!box) return;
    const inputs = Array.from(box.querySelectorAll('input[type="checkbox"][data-check-idx]'));
    const checked = inputs
      .filter((input) => input.checked)
      .map((input) => Number(input.dataset.checkIdx));
    saveChecklistState(box, checked);
    const countEl = box.querySelector("[data-checklist-count]");
    if (countEl) {
      countEl.textContent = checklistStorageKey(box)
        ? `${checked.length} of ${inputs.length} checked locally`
        : `${checked.length} of ${inputs.length} checked (session only)`;
    }
  });

  document.addEventListener("click", (event) => {
    const selLink = event.target.closest("a[data-select-task][data-select-group]");
    if (selLink) {
      event.preventDefault();
      const group = selLink.dataset.selectGroup;
      const taskId = selLink.dataset.selectTask;
      applySelected(group, taskId, false);
      if (window.history && typeof window.history.replaceState === "function") {
        const url = new URL(window.location.href);
        url.searchParams.set("task", taskId);
        window.history.replaceState(null, "", url.toString());
      }
      return;
    }

    const btn = event.target.closest(".copy-id-btn");
    if (!btn) return;
    const value = btn.dataset.copy || "";
    const targetId = btn.dataset.copyTarget || "";
    const markCopied = () => {
      const prev = btn.dataset.defaultLabel || btn.textContent;
      btn.dataset.defaultLabel = prev;
      btn.textContent = "Copied";
      setCopyFeedback(btn, "Volume ID copied to clipboard.", false);
      window.setTimeout(() => {
        if (btn.isConnected) btn.textContent = prev;
      }, 1500);
    };
    const markFailed = () => {
      setCopyFeedback(btn, "Copy failed. Select and copy the Volume ID manually.", true);
      selectCodeFallback(targetId);
    };
    if (!value) {
      markFailed();
      return;
    }
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(value).then(markCopied).catch(() => {
        markFailed();
      });
      return;
    }
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    ta.remove();
    if (ok) {
      markCopied();
    } else {
      markFailed();
    }
  });

  initSelectedFromDom();
  hydrateChecklists(document);
  scheduleNext();
})();
