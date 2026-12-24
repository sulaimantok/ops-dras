// Poll /backups/fragment every 4 seconds and swap server-rendered task regions.
// Preserves filter inputs, open <details>, and active keyboard focus.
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

  let timerId = null;
  let controller = null;
  let stopped = false;
  let inFlight = false;
  let lastUpdated = "";
  let activeWarningKey = null;

  const initialMatch = liveStatus.textContent.match(/Updated\s+([0-9:]+\s+UTC)/);
  if (initialMatch) lastUpdated = initialMatch[1];

  function clearEl(el) {
    if (el) el.replaceChildren();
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

  function updateCounts(meta) {
    const map = [
      ["tab-count-attention", meta.dataset.countAttention],
      ["tab-count-in-progress", meta.dataset.countInProgress],
      ["tab-count-finished", meta.dataset.countFinished],
    ];
    map.forEach(([id, val]) => {
      const el = document.getElementById(id);
      if (el && val !== undefined && el.textContent !== val) {
        el.textContent = val;
      }
    });
  }

  function regionSignature(el) {
    const clone = el.cloneNode(true);
    clone.querySelectorAll("details").forEach((d) => d.removeAttribute("open"));
    return clone.innerHTML;
  }

  function swapRegion(currentEl, incomingEl) {
    if (!currentEl || !incomingEl) return;
    if (regionSignature(currentEl) === regionSignature(incomingEl)) return;

    const openKeys = new Set();
    currentEl.querySelectorAll("details[open][data-detail-key]").forEach((d) => {
      openKeys.add(d.dataset.detailKey);
    });

    const active = document.activeElement;
    const focusKey =
      active && currentEl.contains(active) && active.dataset
        ? active.dataset.focusKey || null
        : null;

    const adopted = Array.from(incomingEl.childNodes, (node) => document.importNode(node, true));
    currentEl.replaceChildren(...adopted);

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
      const resp = await fetch(`/backups/fragment${window.location.search}`, {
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

      REGION_IDS.forEach((id) => {
        swapRegion(document.getElementById(id), doc.getElementById(id));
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

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      clearTimeout(timerId);
      if (controller) controller.abort();
    } else if (!stopped) {
      clearTimeout(timerId);
      refresh();
    }
  });

  document.addEventListener("click", (event) => {
    const btn = event.target.closest(".copy-id-btn");
    if (!btn) return;
    const value = btn.dataset.copy || "";
    if (!value) return;
    const markCopied = () => {
      const prev = btn.textContent;
      btn.textContent = "Copied";
      window.setTimeout(() => {
        if (btn.isConnected) btn.textContent = prev;
      }, 1500);
    };
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(value).then(markCopied).catch(() => {});
    } else {
      const ta = document.createElement("textarea");
      ta.value = value;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
        markCopied();
      } catch (_err) {
        // Leave button text unchanged when clipboard access is unavailable.
      }
      ta.remove();
    }
  });

  scheduleNext();
})();
