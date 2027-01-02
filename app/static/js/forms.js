// Delegated confirmation dialog for destructive submit controls using data-confirm-message.
// Runs before the duplicate-submit guard so cancelled submissions leave buttons enabled.
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  if (event.defaultPrevented) return;
  const submitter = event.submitter instanceof HTMLElement ? event.submitter : null;
  const confirmMessage =
    (submitter && submitter.dataset.confirmMessage) || form.dataset.confirmMessage;
  if (confirmMessage && !window.confirm(confirmMessage)) {
    event.preventDefault();
    return;
  }
  if (event.defaultPrevented) return;
  if (form.dataset.submitting === "true") {
    event.preventDefault();
    return;
  }
  form.dataset.submitting = "true";
  form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]').forEach((btn) => {
    if (!btn.disabled) {
      btn.disabled = true;
      btn.dataset.disabledBySubmit = "true";
    }
  });
});

// Mobile and tablet slide-out sidebar drawer with inert state, focus trap,
// Escape close, backdrop close, nav-link close, and viewport resize reset.
(function () {
  const toggle = document.querySelector(".nav-toggle");
  const sidebar = document.getElementById("sidebar-nav");
  const workspace = document.querySelector(".workspace");
  const skipLink = document.querySelector(".skip-link");
  const closeBtn = document.querySelector(".drawer-close");
  const backdrop = document.getElementById("drawer-backdrop");
  if (!toggle || !sidebar) return;

  const mobileQuery = window.matchMedia("(max-width: 1079px)");
  const FOCUSABLE_SELECTOR = [
    "a[href]",
    "button:not(:disabled)",
    "input:not(:disabled):not([type='hidden'])",
    "select:not(:disabled)",
    "textarea:not(:disabled)",
    "summary",
    "[tabindex]:not([tabindex='-1'])",
  ].join(",");

  function isOpen() {
    return document.body.classList.contains("drawer-open");
  }

  function setInert(el, value) {
    if (!el) return;
    el.inert = value;
    if (value) {
      el.setAttribute("aria-hidden", "true");
    } else {
      el.removeAttribute("aria-hidden");
    }
  }

  function getFocusableInDrawer() {
    return Array.from(sidebar.querySelectorAll(FOCUSABLE_SELECTOR)).filter((el) => {
      if (el.hidden || el.closest("[hidden]")) return false;
      const style = window.getComputedStyle(el);
      return style.display !== "none" && style.visibility !== "hidden";
    });
  }

  function syncViewportState() {
    if (mobileQuery.matches) {
      const open = isOpen();
      setInert(sidebar, !open);
      setInert(workspace, open);
      setInert(skipLink, open);
      if (backdrop) backdrop.hidden = !open;
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    } else {
      document.body.classList.remove("drawer-open");
      if (backdrop) backdrop.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
      setInert(sidebar, false);
      setInert(workspace, false);
      setInert(skipLink, false);
    }
  }

  function setOpen(open, returnFocus) {
    if (!mobileQuery.matches) {
      syncViewportState();
      return;
    }
    document.body.classList.toggle("drawer-open", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (backdrop) backdrop.hidden = !open;
    setInert(sidebar, !open);
    setInert(workspace, open);
    setInert(skipLink, open);

    if (open) {
      const target = closeBtn || getFocusableInDrawer()[0];
      if (target) target.focus();
    } else if (returnFocus) {
      toggle.focus();
    }
  }

  // Initialize inert/aria-hidden in JS only so No-JS remains fully usable.
  syncViewportState();

  toggle.addEventListener("click", () => {
    setOpen(!isOpen(), false);
  });

  if (closeBtn) {
    closeBtn.addEventListener("click", () => setOpen(false, true));
  }

  if (backdrop) {
    backdrop.addEventListener("click", () => setOpen(false, true));
  }

  sidebar.addEventListener("click", (event) => {
    if (!mobileQuery.matches || !isOpen()) return;
    const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
    if (link) {
      setOpen(false, false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (!mobileQuery.matches || !isOpen()) return;
    if (event.key === "Escape") {
      event.preventDefault();
      setOpen(false, true);
      return;
    }
    if (event.key === "Tab") {
      const focusable = getFocusableInDrawer();
      if (focusable.length === 0) {
        event.preventDefault();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement;
      if (event.shiftKey) {
        if (active === first || !sidebar.contains(active)) {
          event.preventDefault();
          last.focus();
        }
      } else if (active === last || !sidebar.contains(active)) {
        event.preventDefault();
        first.focus();
      }
    }
  });

  if (typeof mobileQuery.addEventListener === "function") {
    mobileQuery.addEventListener("change", syncViewportState);
  } else if (typeof mobileQuery.addListener === "function") {
    mobileQuery.addListener(syncViewportState);
  }
})();

// Desktop collapsible sidebar rail (248px <-> 72px) with per-user localStorage
// persistence, floating fixed-position tooltips, and mobile drawer coexistence.
(function () {
  const sidebar = document.getElementById("sidebar-nav");
  const collapseBtn = document.getElementById("sidebar-collapse-btn");
  const tooltip = document.getElementById("rail-tooltip");
  const sidebarUser = sidebar ? sidebar.querySelector(".sidebar-user") : null;
  if (!sidebar || !collapseBtn) return;

  const desktopQuery = window.matchMedia("(min-width: 1080px)");
  const userId = (sidebar.dataset.sidebarUser || "").trim();
  const storageKey = userId ? `opsdras.prefs.v1.${userId}.sidebar_collapsed` : null;
  let activeTooltipEl = null;

  function loadCollapsed() {
    if (!storageKey) return false;
    try {
      return window.localStorage.getItem(storageKey) === "1";
    } catch (_err) {
      return false;
    }
  }

  function saveCollapsed(value) {
    if (!storageKey) return;
    try {
      window.localStorage.setItem(storageKey, value ? "1" : "0");
    } catch (_err) {
      // Ignore storage quota/privacy mode failures; state still toggles in memory.
    }
  }

  function isCollapsed() {
    return document.documentElement.classList.contains("sidebar-collapsed");
  }

  function hideTooltip() {
    if (activeTooltipEl) {
      activeTooltipEl.removeAttribute("aria-describedby");
      activeTooltipEl = null;
    }
    if (tooltip) {
      tooltip.hidden = true;
      tooltip.replaceChildren();
    }
  }

  function syncCollapseUi() {
    const collapsed = isCollapsed();
    const label = collapsed ? "Expand sidebar" : "Collapse sidebar";
    collapseBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
    collapseBtn.setAttribute("aria-label", label);
    collapseBtn.setAttribute("data-tooltip", label);
    if (sidebarUser) {
      if (desktopQuery.matches && collapsed) {
        sidebarUser.setAttribute("tabindex", "0");
      } else {
        sidebarUser.removeAttribute("tabindex");
      }
    }
    if (!desktopQuery.matches || !collapsed) {
      hideTooltip();
    }
  }

  function showTooltip(el) {
    if (!tooltip || !desktopQuery.matches || !isCollapsed()) return;
    const baseText = el.getAttribute("data-tooltip");
    if (!baseText) return;

    tooltip.replaceChildren();
    const badgeEl = el.querySelector(".nav-count");
    let count = 0;
    if (badgeEl) {
      const raw =
        badgeEl.firstChild && badgeEl.firstChild.nodeValue
          ? badgeEl.firstChild.nodeValue.trim()
          : badgeEl.textContent.trim();
      const parsed = Number.parseInt(raw, 10);
      if (!Number.isNaN(parsed) && parsed > 0) count = parsed;
    }

    if (count > 0) {
      tooltip.appendChild(document.createTextNode(`${baseText} \u00b7 `));
      const badge = document.createElement("span");
      badge.className = "tt-badge";
      badge.textContent = String(count);
      tooltip.appendChild(badge);
      tooltip.appendChild(document.createTextNode(" needing attention"));
    } else {
      tooltip.appendChild(document.createTextNode(baseText));
    }

    const rect = el.getBoundingClientRect();
    const sidebarRect = sidebar.getBoundingClientRect();
    const left = Math.round(Math.max(rect.right + 10, sidebarRect.right + 8));
    const centerY = rect.top + rect.height / 2;
    const clampedTop = Math.round(Math.max(20, Math.min(window.innerHeight - 20, centerY)));

    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${clampedTop}px`;
    tooltip.hidden = false;

    if (activeTooltipEl && activeTooltipEl !== el) {
      activeTooltipEl.removeAttribute("aria-describedby");
    }
    activeTooltipEl = el;
    el.setAttribute("aria-describedby", "rail-tooltip");
  }

  function setCollapsed(collapsed) {
    if (!desktopQuery.matches) return;
    document.documentElement.classList.toggle("sidebar-collapsed", collapsed);
    saveCollapsed(collapsed);
    hideTooltip();
    syncCollapseUi();
  }

  function handleViewportChange() {
    if (desktopQuery.matches) {
      document.documentElement.classList.toggle("sidebar-collapsed", loadCollapsed());
    }
    syncCollapseUi();
  }

  // Sync initial aria state with any pre-paint class set in <head>, then enable transitions.
  if (desktopQuery.matches && storageKey && !isCollapsed() && loadCollapsed()) {
    document.documentElement.classList.add("sidebar-collapsed");
  }
  syncCollapseUi();
  window.requestAnimationFrame(() => {
    window.requestAnimationFrame(() => {
      document.documentElement.classList.remove("sidebar-init");
    });
  });

  collapseBtn.addEventListener("click", () => {
    setCollapsed(!isCollapsed());
  });

  sidebar.addEventListener("mouseover", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-tooltip]") : null;
    if (target && sidebar.contains(target)) {
      showTooltip(target);
    }
  });

  sidebar.addEventListener("mouseout", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-tooltip]") : null;
    if (!target) return;
    const related = event.relatedTarget instanceof Element ? event.relatedTarget.closest("[data-tooltip]") : null;
    if (related !== target) {
      hideTooltip();
    }
  });

  sidebar.addEventListener("focusin", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-tooltip]") : null;
    if (!target || !sidebar.contains(target)) return;
    let isFocusVisible = true;
    try {
      isFocusVisible = target.matches(":focus-visible");
    } catch (_err) {
      isFocusVisible = true;
    }
    if (isFocusVisible) {
      showTooltip(target);
    }
  });

  sidebar.addEventListener("focusout", () => {
    hideTooltip();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && activeTooltipEl) {
      hideTooltip();
    }
  });

  sidebar.addEventListener("scroll", hideTooltip, { passive: true });
  window.addEventListener("scroll", hideTooltip, { passive: true });
  window.addEventListener("resize", hideTooltip, { passive: true });

  if (typeof desktopQuery.addEventListener === "function") {
    desktopQuery.addEventListener("change", handleViewportChange);
  } else if (typeof desktopQuery.addListener === "function") {
    desktopQuery.addListener(handleViewportChange);
  }
})();

// Restore controls when returning via browser history (bfcache).
window.addEventListener("pageshow", () => {
  document.querySelectorAll('form[data-submitting="true"]').forEach((form) => {
    delete form.dataset.submitting;
  });
  document.querySelectorAll('[data-disabled-by-submit="true"]').forEach((btn) => {
    btn.disabled = false;
    delete btn.dataset.disabledBySubmit;
  });
});
