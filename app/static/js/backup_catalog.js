// Cross-cluster Backup Catalog interactions:
// - Debounced search input (280ms)
// - Async parallel live Cinder status hydration via /api/backups/live-status
// - Partial failure warning banner with Check again
// - Visibility pause + AbortController race protection
// - Smooth detail drawer navigation preserving live status and scroll position
// - Copy ID with visible success confirmation and manual-select error fallback
(function () {
  const liveBar = document.getElementById("catalog-live-bar");
  const liveDot = document.getElementById("catalog-live-dot");
  const liveText = document.getElementById("catalog-live-text");
  const refreshBtn = document.getElementById("catalog-refresh-btn");
  const bannerHost = document.getElementById("catalog-partial-banner");
  const filterForm = document.getElementById("catalog-filter-form");
  const searchInput = document.getElementById("catalog-q");
  const layoutEl = document.getElementById("catalog-layout");
  const detailHost = document.getElementById("catalog-detail-host");

  const REFRESH_INTERVAL_MS = 30000;
  const DEBOUNCE_MS = 280;

  let activeController = null;
  let detailController = null;
  let refreshTimer = null;
  let debounceTimer = null;
  let stopped = false;
  let lastPayload = null;
  let lastTriggerEl = null;
  let lastDetailTaskId = null;

  function makeStatusPill(label, tone) {
    const span = document.createElement("span");
    const clsMap = {
      ok: "ok",
      wait: "wait",
      bad: "bad-t",
      info: "info-t",
      muted: "off",
    };
    span.className = `st ${clsMap[tone] || "off"} st-pill`;
    span.textContent = label;
    return span;
  }

  function statusToneFor(liveStatus) {
    if (liveStatus === "available") return "ok";
    if (liveStatus === "not_checked" || liveStatus === "deleting") return "wait";
    if (liveStatus === "error" || liveStatus === "error_deleting" || liveStatus === "not_found") return "bad";
    if (liveStatus === "creating" || liveStatus === "restoring") return "info";
    return "muted";
  }

  function applyLiveEntryToRow(taskId, entry) {
    const row = document.querySelector(`.catalog-row[data-task-id="${CSS.escape(taskId)}"]`);
    const isDeletionUpdate = Boolean(entry.deletion_status || entry.live_status === "deleted" || entry.live_status === "deleting");
    if (row && (row.dataset.deletionState || "").trim() !== "" && !isDeletionUpdate) {
      // Never let live Cinder status override a recorded deletion marker.
      return;
    }
    if (row && isDeletionUpdate) {
      row.dataset.deletionState = entry.deletion_status || entry.live_status;
      row.dataset.recordedLabel = entry.live_label || "Deleted";
      row.dataset.recordedTone = statusToneFor(entry.live_status);
    }
    const statusSlot = document.querySelector(`[data-status-slot="${CSS.escape(taskId)}"]`);
    if (statusSlot) {
      statusSlot.replaceChildren(makeStatusPill(entry.live_label || entry.live_status, statusToneFor(entry.live_status)));
      if (entry.note) {
        statusSlot.title = entry.note;
      } else if (entry.checked_at_utc) {
        statusSlot.title = `Checked ${entry.checked_at_utc}`;
      }
    }
    const sizeSlot = document.querySelector(`[data-size-slot="${CSS.escape(taskId)}"]`);
    if (sizeSlot) {
      sizeSlot.textContent = typeof entry.size_gib === "number" ? `${entry.size_gib} GiB` : "—";
    }
    if (row) {
      row.dataset.liveStatus = entry.live_status || "";
    }
  }

  function applyLiveEntryToDetail(taskId, entry) {
    const panel = document.getElementById("catalog-detail-panel");
    const matchesPanel = panel && String(panel.dataset.detailTaskId) === String(taskId);
    const isDeletionUpdate = Boolean(entry.deletion_status || entry.live_status === "deleted" || entry.live_status === "deleting");
    if (matchesPanel && (panel.dataset.deletionState || "").trim() !== "" && !isDeletionUpdate) {
      // Never let live Cinder status override a recorded deletion marker.
      return;
    }
    if (matchesPanel && isDeletionUpdate) {
      panel.dataset.deletionState = entry.deletion_status || entry.live_status;
      panel.dataset.liveEligible = "0";
      panel.dataset.recordedLabel = entry.live_label || "Deleted";
      panel.dataset.recordedTone = statusToneFor(entry.live_status);
      const restoreLink = panel.querySelector(`[data-detail-restore-link="${CSS.escape(taskId)}"]`);
      if (restoreLink) restoreLink.remove();
    }
    const liveSlot = document.querySelector(`[data-detail-live-slot="${CSS.escape(taskId)}"]`);
    if (liveSlot) {
      liveSlot.replaceChildren(makeStatusPill(entry.live_label || entry.live_status, statusToneFor(entry.live_status)));
    }
    const sizeSlot = document.querySelector(`[data-detail-size-slot="${CSS.escape(taskId)}"]`);
    if (sizeSlot) {
      sizeSlot.textContent = typeof entry.size_gib === "number" ? `${entry.size_gib} GiB` : "—";
    }
    const checkedSlot = document.querySelector(`[data-detail-checked-slot="${CSS.escape(taskId)}"]`);
    if (checkedSlot) {
      const checkedNote = entry.checked_at_utc ? ` (checked ${entry.checked_at_utc})` : "";
      if (entry.live_status === "not_checked" || isDeletionUpdate) {
        checkedSlot.textContent = `${entry.note || entry.live_label || "Not checked"}${checkedNote}`;
      } else {
        checkedSlot.textContent = `${entry.live_label || entry.live_status}${checkedNote}`;
      }
    }
  }

  function revertToRecordedStatus() {
    lastPayload = null;
    document.querySelectorAll(".catalog-row[data-task-id]").forEach((row) => {
      const taskId = row.dataset.taskId;
      if ((row.dataset.deletionState || "").trim() !== "") return;
      const recordedLabel = row.dataset.recordedLabel || "Recorded";
      const recordedTone = row.dataset.recordedTone || "muted";
      const statusSlot = document.querySelector(`[data-status-slot="${CSS.escape(taskId)}"]`);
      if (statusSlot) {
        statusSlot.replaceChildren(makeStatusPill(recordedLabel, recordedTone));
        statusSlot.title = "Showing database-recorded status";
      }
      const sizeSlot = document.querySelector(`[data-size-slot="${CSS.escape(taskId)}"]`);
      if (sizeSlot) sizeSlot.textContent = "—";
      row.dataset.liveStatus = "";
    });
    const panel = document.getElementById("catalog-detail-panel");
    if (panel && (panel.dataset.deletionState || "").trim() === "") {
      const taskId = panel.dataset.detailTaskId;
      const recordedLabel = panel.dataset.recordedLabel || "Recorded (DB)";
      const recordedTone = panel.dataset.recordedTone || "muted";
      const liveSlot = document.querySelector(`[data-detail-live-slot="${CSS.escape(taskId)}"]`);
      if (liveSlot) liveSlot.replaceChildren(makeStatusPill(recordedLabel, recordedTone));
      const sizeSlot = document.querySelector(`[data-detail-size-slot="${CSS.escape(taskId)}"]`);
      if (sizeSlot) sizeSlot.textContent = "—";
      const checkedSlot = document.querySelector(`[data-detail-checked-slot="${CSS.escape(taskId)}"]`);
      if (checkedSlot) checkedSlot.textContent = "Database-recorded status (live check unavailable)";
    }
    if (liveDot) {
      liveDot.classList.remove("is-loading", "is-ok");
      liveDot.classList.add("is-warn");
    }
    if (liveText) {
      liveText.textContent = "Showing database-recorded status";
    }
  }

  function renderBanner(payload) {
    if (!bannerHost) return;
    const errors = Array.isArray(payload.cluster_errors) ? payload.cluster_errors : [];
    if (!errors.length) {
      bannerHost.hidden = true;
      bannerHost.replaceChildren();
      return;
    }

    bannerHost.replaceChildren();
    const textWrap = document.createElement("div");
    textWrap.className = "catalog-partial-body";

    const headline = document.createElement("p");
    const names = errors.map((e) => e.cluster_name || "Unknown cluster").join(", ");
    const affected = errors.reduce((sum, e) => sum + (Number(e.count) || 0), 0);
    const strong = document.createElement("strong");
    strong.textContent = `Partial live status: ${names} could not be checked.`;
    headline.appendChild(strong);
    headline.appendChild(
      document.createTextNode(
        ` ${affected} backup${affected === 1 ? " is" : "s are"} marked Not checked instead of Available or Failed.`
      )
    );
    textWrap.appendChild(headline);

    const detailList = document.createElement("ul");
    detailList.className = "catalog-partial-list small";
    errors.forEach((err) => {
      const li = document.createElement("li");
      li.textContent = `${err.error} (${err.count} backup${err.count === 1 ? "" : "s"})`;
      detailList.appendChild(li);
    });
    textWrap.appendChild(detailList);

    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn btn-secondary btn-xs";
    retryBtn.textContent = "Check again";
    retryBtn.addEventListener("click", () => fetchLiveStatus(true));

    bannerHost.appendChild(textWrap);
    bannerHost.appendChild(retryBtn);
    bannerHost.hidden = false;
  }

  function renderInlineError(message, showSignIn) {
    if (!bannerHost) return;
    bannerHost.replaceChildren();
    const body = document.createElement("div");
    body.className = "catalog-partial-body";
    const p = document.createElement("p");
    p.textContent = message;
    body.appendChild(p);
    bannerHost.appendChild(body);
    if (showSignIn) {
      const link = document.createElement("a");
      link.className = "btn btn-secondary btn-xs";
      link.href = "/login";
      link.textContent = "Sign in";
      bannerHost.appendChild(link);
    }
    bannerHost.hidden = false;
  }

  function applyLivePayload(payload) {
    lastPayload = payload;
    const statuses = payload.statuses || {};
    Object.entries(statuses).forEach(([taskId, entry]) => {
      applyLiveEntryToRow(taskId, entry);
      applyLiveEntryToDetail(taskId, entry);
    });

    const totalClusters = Number(payload.total_clusters) || 0;
    const responded = Number(payload.responded_clusters) || 0;
    const hasErrors = Array.isArray(payload.cluster_errors) && payload.cluster_errors.length > 0;

    if (liveDot) {
      liveDot.classList.remove("is-loading", "is-ok", "is-warn");
      liveDot.classList.add(hasErrors ? "is-warn" : totalClusters > 0 ? "is-ok" : "is-loading");
    }
    if (liveText) {
      liveText.textContent =
        totalClusters > 0
          ? `Live Cinder status checked ${payload.freshness_utc || ""} · ${responded} of ${totalClusters} cluster${totalClusters === 1 ? "" : "s"} responded`
          : "Showing database-recorded status";
    }
    renderBanner(payload);
  }

  function getLiveIds() {
    if (!liveBar) return "";
    const base = (liveBar.dataset.liveIds || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const seen = new Set(base);
    const panel = document.getElementById("catalog-detail-panel");
    if (
      panel &&
      panel.dataset.liveEligible === "1" &&
      (panel.dataset.deletionState || "").trim() === ""
    ) {
      const detailId = (panel.dataset.detailTaskId || "").trim();
      if (detailId && !seen.has(detailId)) {
        if (base.length >= 100) base.pop();
        base.push(detailId);
        seen.add(detailId);
      }
    }
    return base.slice(0, 100).join(",");
  }

  function syncRefreshButtonState() {
    if (!refreshBtn) return;
    if (!activeController) {
      refreshBtn.disabled = !getLiveIds();
    }
  }

  function scheduleRefresh() {
    window.clearTimeout(refreshTimer);
    if (stopped || document.hidden || !liveBar) return;
    if (!getLiveIds()) return;
    refreshTimer = window.setTimeout(() => fetchLiveStatus(false), REFRESH_INTERVAL_MS);
  }

  async function fetchLiveStatus(fresh) {
    if (stopped || !liveBar) return;
    const ids = getLiveIds();
    if (!ids) return;
    if (document.hidden && !fresh) return;

    if (activeController) {
      activeController.abort();
    }
    const reqController = new AbortController();
    activeController = reqController;

    if (refreshBtn) {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "Checking…";
    }
    if (liveDot) {
      liveDot.classList.remove("is-ok", "is-warn");
      liveDot.classList.add("is-loading");
    }

    try {
      const qs = new URLSearchParams({ ids });
      if (fresh) qs.set("fresh", "1");
      const resp = await fetch(`/api/backups/live-status?${qs.toString()}`, {
        signal: reqController.signal,
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (activeController !== reqController) return;

      if (resp.status === 401) {
        stopped = true;
        revertToRecordedStatus();
        renderInlineError("Your session has expired. Showing database-recorded status; live updates paused.", true);
        if (liveText) liveText.textContent = "Session expired — live updates paused";
        return;
      }
      if (!resp.ok) {
        revertToRecordedStatus();
        const extra = resp.status === 429 ? " Live checks are busy; try again shortly." : "";
        renderInlineError(`Could not refresh live Cinder status (HTTP ${resp.status}). Showing database-recorded status.${extra}`, false);
        return;
      }
      const payload = await resp.json();
      if (activeController !== reqController) return;
      applyLivePayload(payload);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      revertToRecordedStatus();
      renderInlineError("Could not reach the live status service. Showing database-recorded status.", false);
    } finally {
      if (activeController === reqController) {
        activeController = null;
        if (refreshBtn) {
          refreshBtn.disabled = !getLiveIds();
          refreshBtn.textContent = "Refresh status";
        }
        scheduleRefresh();
      }
    }
  }

  function selectCodeFallback(targetId) {
    if (!targetId || !window.getSelection) return;
    const el = document.getElementById(targetId);
    if (!el) return;
    const range = document.createRange();
    range.selectNodeContents(el);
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

  async function loadDetail(href, taskId, triggerEl) {
    if (!detailHost || !layoutEl) {
      window.location.href = href;
      return;
    }
    if (detailController) detailController.abort();
    const reqController = new AbortController();
    detailController = reqController;
    lastTriggerEl = triggerEl || lastTriggerEl;
    lastDetailTaskId = String(taskId);

    try {
      const resp = await fetch(href, {
        signal: reqController.signal,
        headers: { Accept: "text/html" },
        cache: "no-store",
      });
      if (detailController !== reqController) return;
      if (!resp.ok) {
        window.location.href = href;
        return;
      }
      const html = await resp.text();
      if (detailController !== reqController) return;
      const doc = new DOMParser().parseFromString(html, "text/html");
      const incoming = doc.getElementById("catalog-detail-host");
      if (!incoming) {
        window.location.href = href;
        return;
      }
      detailHost.replaceChildren(...Array.from(incoming.childNodes, (n) => document.importNode(n, true)));
      layoutEl.classList.add("has-detail");
      document.querySelectorAll(".catalog-row").forEach((row) => {
        row.classList.toggle("is-selected", String(row.dataset.taskId) === String(taskId));
      });
      if (window.history && typeof window.history.replaceState === "function") {
        window.history.replaceState(null, "", href);
      }
      if (lastPayload && lastPayload.statuses && lastPayload.statuses[String(taskId)]) {
        applyLiveEntryToDetail(String(taskId), lastPayload.statuses[String(taskId)]);
      }
      syncRefreshButtonState();
      const panel = document.getElementById("catalog-detail-panel");
      if (panel) {
        const heading = panel.querySelector("#catalog-detail-title") || panel.querySelector("[data-catalog-close]");
        if (window.innerWidth <= 1220) {
          panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
        if (heading && typeof heading.focus === "function") {
          heading.focus({ preventScroll: window.innerWidth > 1220 });
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      window.location.href = href;
    } finally {
      if (detailController === reqController) {
        detailController = null;
      }
    }
  }

  function closeDetail(href, restoreFocus) {
    if (detailController) {
      detailController.abort();
      detailController = null;
    }
    if (!detailHost || !layoutEl) return;
    const prevTaskId = lastDetailTaskId;
    detailHost.replaceChildren();
    layoutEl.classList.remove("has-detail");
    document.querySelectorAll(".catalog-row.is-selected").forEach((r) => r.classList.remove("is-selected"));
    if (window.history && typeof window.history.replaceState === "function" && href) {
      window.history.replaceState(null, "", href);
    }
    if (restoreFocus) {
      const target =
        (lastTriggerEl && lastTriggerEl.isConnected ? lastTriggerEl : null) ||
        (prevTaskId ? document.querySelector(`.catalog-row[data-task-id="${CSS.escape(prevTaskId)}"] a.btn[data-detail-link]`) : null);
      if (target && typeof target.focus === "function") {
        target.focus({ preventScroll: true });
      }
    }
    lastDetailTaskId = null;
    syncRefreshButtonState();
  }

  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => fetchLiveStatus(true));
  }

  if (searchInput && filterForm) {
    searchInput.addEventListener("input", () => {
      window.clearTimeout(debounceTimer);
      debounceTimer = window.setTimeout(() => {
        filterForm.submit();
      }, DEBOUNCE_MS);
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      window.clearTimeout(refreshTimer);
      if (activeController) activeController.abort();
    } else if (!stopped) {
      fetchLiveStatus(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    const panel = document.getElementById("catalog-detail-panel");
    if (!panel && !detailController) return;
    const closeLink = panel ? panel.querySelector("[data-catalog-close]") : null;
    let fallbackHref = closeLink ? closeLink.getAttribute("href") : "";
    if (!fallbackHref) {
      const currentUrl = new URL(window.location.href);
      currentUrl.searchParams.delete("detail");
      fallbackHref = `${currentUrl.pathname}${currentUrl.search}`;
    }
    event.preventDefault();
    closeDetail(fallbackHref, true);
  });

  document.addEventListener("click", (event) => {
    const closeLink = event.target.closest("[data-catalog-close]");
    if (closeLink) {
      event.preventDefault();
      closeDetail(closeLink.getAttribute("href"), true);
      return;
    }

    const detailLink = event.target.closest("a[data-detail-link]");
    if (detailLink && !event.metaKey && !event.ctrlKey && !event.shiftKey) {
      const href = detailLink.getAttribute("href");
      const taskId = detailLink.dataset.detailLink;
      if (href && taskId) {
        event.preventDefault();
        loadDetail(href, taskId, detailLink);
      }
      return;
    }

    const copyBtn = event.target.closest(".catalog-copy-btn");
    if (!copyBtn) return;
    const value = copyBtn.dataset.copy || "";
    const targetId = copyBtn.dataset.copyTarget || "";
    const markCopied = () => {
      const prev = copyBtn.dataset.defaultLabel || copyBtn.textContent;
      copyBtn.dataset.defaultLabel = prev;
      copyBtn.textContent = "Copied";
      setCopyFeedback(copyBtn, "Backup ID copied to clipboard.", false);
      window.setTimeout(() => {
        if (copyBtn.isConnected) copyBtn.textContent = prev;
      }, 1500);
    };
    const markFailed = () => {
      setCopyFeedback(copyBtn, "Copy failed. Select and copy the Backup ID manually.", true);
      selectCodeFallback(targetId);
    };
    if (!value) {
      markFailed();
      return;
    }
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(value).then(markCopied).catch(markFailed);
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
    if (ok) markCopied();
    else markFailed();
  });

  if (getLiveIds()) {
    fetchLiveStatus(false);
  }
})();
