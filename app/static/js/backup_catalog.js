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
    if (liveStatus === "not_checked") return "wait";
    if (liveStatus === "error" || liveStatus === "error_deleting" || liveStatus === "not_found") return "bad";
    if (liveStatus === "creating" || liveStatus === "restoring" || liveStatus === "deleting") return "info";
    return "muted";
  }

  function applyLiveEntryToRow(taskId, entry) {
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
    const row = document.querySelector(`.catalog-row[data-task-id="${CSS.escape(taskId)}"]`);
    if (row) {
      row.dataset.liveStatus = entry.live_status || "";
    }
  }

  function applyLiveEntryToDetail(taskId, entry) {
    const liveSlot = document.querySelector(`[data-detail-live-slot="${CSS.escape(taskId)}"]`);
    if (liveSlot) {
      liveSlot.replaceChildren(makeStatusPill(entry.live_label || entry.live_status, statusToneFor(entry.live_status)));
    }
    const sizeSlot = document.querySelector(`[data-detail-size-slot="${CSS.escape(taskId)}"]`);
    if (sizeSlot && typeof entry.size_gib === "number") {
      sizeSlot.textContent = `${entry.size_gib} GiB`;
    }
    const checkedSlot = document.querySelector(`[data-detail-checked-slot="${CSS.escape(taskId)}"]`);
    if (checkedSlot) {
      const checkedNote = entry.checked_at_utc ? ` (checked ${entry.checked_at_utc})` : "";
      if (entry.live_status === "not_checked") {
        checkedSlot.textContent = `${entry.note || "Not checked"}${checkedNote}`;
      } else {
        checkedSlot.textContent = `${entry.live_label || entry.live_status}${checkedNote}`;
      }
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

  function scheduleRefresh() {
    window.clearTimeout(refreshTimer);
    if (stopped || document.hidden || !liveBar) return;
    const ids = (liveBar.dataset.liveIds || "").trim();
    if (!ids) return;
    refreshTimer = window.setTimeout(() => fetchLiveStatus(false), REFRESH_INTERVAL_MS);
  }

  async function fetchLiveStatus(fresh) {
    if (stopped || !liveBar) return;
    const ids = (liveBar.dataset.liveIds || "").trim();
    if (!ids) return;
    if (document.hidden && !fresh) return;

    if (activeController) {
      activeController.abort();
    }
    activeController = new AbortController();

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
        signal: activeController.signal,
        headers: { Accept: "application/json" },
        cache: "no-store",
      });

      if (resp.status === 401) {
        stopped = true;
        renderInlineError("Your session has expired. Live status updates paused.", true);
        if (liveText) liveText.textContent = "Session expired — live updates paused";
        return;
      }
      if (!resp.ok) {
        renderInlineError(`Could not refresh live Cinder status (HTTP ${resp.status}). Showing database-recorded status.`, false);
        return;
      }
      const payload = await resp.json();
      applyLivePayload(payload);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      renderInlineError("Could not reach the live status service. Showing database-recorded status.", false);
    } finally {
      if (refreshBtn && ids) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "Refresh status";
      }
      activeController = null;
      scheduleRefresh();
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

  async function loadDetail(href, taskId) {
    if (!detailHost || !layoutEl) {
      window.location.href = href;
      return;
    }
    if (detailController) detailController.abort();
    detailController = new AbortController();

    try {
      const resp = await fetch(href, {
        signal: detailController.signal,
        headers: { Accept: "text/html" },
        cache: "no-store",
      });
      if (!resp.ok) {
        window.location.href = href;
        return;
      }
      const html = await resp.text();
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
      const panel = document.getElementById("catalog-detail-panel");
      if (panel && window.innerWidth <= 1220) {
        panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      window.location.href = href;
    } finally {
      detailController = null;
    }
  }

  function closeDetail(href) {
    if (!detailHost || !layoutEl) return;
    detailHost.replaceChildren();
    layoutEl.classList.remove("has-detail");
    document.querySelectorAll(".catalog-row.is-selected").forEach((r) => r.classList.remove("is-selected"));
    if (window.history && typeof window.history.replaceState === "function" && href) {
      window.history.replaceState(null, "", href);
    }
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

  document.addEventListener("click", (event) => {
    const closeLink = event.target.closest("[data-catalog-close]");
    if (closeLink) {
      event.preventDefault();
      closeDetail(closeLink.getAttribute("href"));
      return;
    }

    const detailLink = event.target.closest("a[data-detail-link]");
    if (detailLink && !event.metaKey && !event.ctrlKey && !event.shiftKey) {
      const href = detailLink.getAttribute("href");
      const taskId = detailLink.dataset.detailLink;
      if (href && taskId) {
        event.preventDefault();
        loadDetail(href, taskId);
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

  if (liveBar && (liveBar.dataset.liveIds || "").trim()) {
    fetchLiveStatus(false);
  }
})();
