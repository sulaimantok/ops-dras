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
    const acctMenu = document.getElementById("account-menu");
    if (event.key === "Escape" && acctMenu && !acctMenu.hidden) {
      return;
    }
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

// Desktop collapsible sidebar rail (248px <-> 72px) with per-user localStorage +
// DB preference sync, in-memory fallback when storage is blocked, hoverable
// WCAG 1.4.13 tooltips, and mobile drawer coexistence.
(function () {
  const sidebar = document.getElementById("sidebar-nav");
  const collapseBtn = document.getElementById("sidebar-collapse-btn");
  const tooltip = document.getElementById("rail-tooltip");
  if (!sidebar || !collapseBtn) return;

  const desktopQuery = window.matchMedia("(min-width: 1080px)");
  const userId = (sidebar.dataset.sidebarUser || "").trim();
  let dbDefault = sidebar.dataset.sidebarDefault === "1";
  let dbSaved = sidebar.dataset.sidebarSaved === "1";
  const storageKey = userId ? `opsdras.prefs.v1.${userId}.sidebar_collapsed` : null;
  let activeTooltipEl = null;
  let hideTimer = null;
  let storageReadable = true;
  let inMemoryCollapsed = dbDefault;
  let hasToggled = false;

  function loadCollapsed() {
    if (hasToggled) {
      return inMemoryCollapsed;
    }
    if (dbSaved) {
      inMemoryCollapsed = dbDefault;
      return inMemoryCollapsed;
    }
    if (!storageKey) return inMemoryCollapsed;
    try {
      const stored = window.localStorage.getItem(storageKey);
      storageReadable = true;
      if (stored === "1" || stored === "0") {
        inMemoryCollapsed = stored === "1";
        return inMemoryCollapsed;
      }
      return inMemoryCollapsed;
    } catch (_err) {
      storageReadable = false;
      return inMemoryCollapsed;
    }
  }

  function saveCollapsed(value) {
    hasToggled = true;
    inMemoryCollapsed = value;
    if (storageKey) {
      try {
        window.localStorage.setItem(storageKey, value ? "1" : "0");
        storageReadable = true;
      } catch (_err) {
        storageReadable = false;
      }
    }
    const csrfMeta = document.querySelector('meta[name="csrf-token"]');
    if (userId && csrfMeta && csrfMeta.content && typeof window.fetch === "function") {
      window.fetch("/account/preferences", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfMeta.content,
        },
        credentials: "same-origin",
        body: JSON.stringify({ sidebar_collapsed: Boolean(value) }),
      }).then((resp) => {
        if (resp && resp.ok) {
          dbSaved = true;
          dbDefault = Boolean(value);
          sidebar.dataset.sidebarSaved = "1";
          sidebar.dataset.sidebarDefault = value ? "1" : "0";
        }
      }).catch(() => {});
    }
  }

  function isCollapsed() {
    return document.documentElement.classList.contains("sidebar-collapsed");
  }

  function cancelHideTooltip() {
    if (hideTimer !== null) {
      window.clearTimeout(hideTimer);
      hideTimer = null;
    }
  }

  function hideTooltip() {
    cancelHideTooltip();
    if (activeTooltipEl) {
      if (activeTooltipEl.getAttribute("aria-describedby") === "rail-tooltip") {
        activeTooltipEl.removeAttribute("aria-describedby");
      }
      activeTooltipEl = null;
    }
    if (tooltip) {
      tooltip.hidden = true;
      tooltip.replaceChildren();
    }
  }

  function scheduleHideTooltip() {
    cancelHideTooltip();
    hideTimer = window.setTimeout(hideTooltip, 160);
  }

  function syncCollapseUi() {
    const collapsed = isCollapsed();
    const label = collapsed ? "Expand sidebar" : "Collapse sidebar";
    collapseBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
    collapseBtn.setAttribute("aria-label", label);
    collapseBtn.setAttribute("data-tooltip", label);
    if (!desktopQuery.matches || !collapsed) {
      hideTooltip();
    }
  }

  function showTooltip(el) {
    if (!tooltip || !desktopQuery.matches || !isCollapsed()) return;
    const acctMenu = document.getElementById("account-menu");
    if (acctMenu && !acctMenu.hidden) return;
    const baseText = el.getAttribute("data-tooltip");
    if (!baseText) return;

    cancelHideTooltip();
    tooltip.replaceChildren();
    const badgeEl = el.querySelector(".nav-count");
    let count = 0;
    if (badgeEl) {
      const raw = badgeEl.dataset.count || (
        badgeEl.firstChild && badgeEl.firstChild.nodeValue
          ? badgeEl.firstChild.nodeValue.trim()
          : badgeEl.textContent.trim()
      );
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
    const left = Math.round(Math.max(rect.right + 6, sidebarRect.right + 4));
    const centerY = rect.top + rect.height / 2;
    const clampedTop = Math.round(Math.max(24, Math.min(window.innerHeight - 24, centerY)));

    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${clampedTop}px`;
    tooltip.hidden = false;

    if (activeTooltipEl && activeTooltipEl !== el) {
      if (activeTooltipEl.getAttribute("aria-describedby") === "rail-tooltip") {
        activeTooltipEl.removeAttribute("aria-describedby");
      }
    }
    if (activeTooltipEl !== el) {
      activeTooltipEl = el;
      if (!el.getAttribute("aria-describedby")) {
        el.setAttribute("aria-describedby", "rail-tooltip");
      }
    }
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
      const target = storageReadable ? loadCollapsed() : inMemoryCollapsed;
      document.documentElement.classList.toggle("sidebar-collapsed", target);
    }
    syncCollapseUi();
  }

  // Sync initial state with pre-paint class set in <head>, then enable transitions.
  if (desktopQuery.matches) {
    const initial = loadCollapsed();
    inMemoryCollapsed = isCollapsed() || initial;
    if (inMemoryCollapsed && !isCollapsed()) {
      document.documentElement.classList.add("sidebar-collapsed");
    }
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
    const related = event.relatedTarget instanceof Element ? event.relatedTarget : null;
    if (related && (related.closest("[data-tooltip]") === target || (tooltip && tooltip.contains(related)))) {
      return;
    }
    scheduleHideTooltip();
  });

  if (tooltip) {
    tooltip.addEventListener("pointerenter", cancelHideTooltip);
    tooltip.addEventListener("mouseenter", cancelHideTooltip);
    tooltip.addEventListener("pointerleave", scheduleHideTooltip);
    tooltip.addEventListener("mouseleave", scheduleHideTooltip);
  }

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
    scheduleHideTooltip();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && activeTooltipEl) {
      hideTooltip();
    }
  });

  sidebar.addEventListener("scroll", hideTooltip, { passive: true });
  window.addEventListener("scroll", hideTooltip, { passive: true });
  window.addEventListener("resize", hideTooltip, { passive: true });
  window.addEventListener("blur", hideTooltip);

  if (typeof desktopQuery.addEventListener === "function") {
    desktopQuery.addEventListener("change", handleViewportChange);
  } else if (typeof desktopQuery.addListener === "function") {
    desktopQuery.addListener(handleViewportChange);
  }
})();

// Shared accessible account dropdown menu controlled by topbar and sidebar triggers.
(function () {
  const menu = document.getElementById("account-menu");
  const topTrigger = document.getElementById("account-trigger");
  const sideTrigger = document.getElementById("sidebar-account-trigger");
  const tooltip = document.getElementById("rail-tooltip");
  const triggers = [topTrigger, sideTrigger].filter(Boolean);
  if (!menu || triggers.length === 0) return;

  let activeTrigger = null;

  function getMenuItems() {
    return Array.from(menu.querySelectorAll('[role="menuitem"]'));
  }

  function positionMenu(trigger) {
    const rect = trigger.getBoundingClientRect();
    const menuWidth = Math.min(248, window.innerWidth - 16);
    menu.style.width = `${menuWidth}px`;
    menu.style.visibility = "hidden";
    menu.hidden = false;
    const menuHeight = menu.offsetHeight;
    menu.style.visibility = "";

    let left;
    let top;
    if (trigger === sideTrigger) {
      const collapsed = document.documentElement.classList.contains("sidebar-collapsed") && window.innerWidth >= 1080;
      if (collapsed) {
        left = Math.min(rect.right + 10, window.innerWidth - menuWidth - 8);
        top = Math.max(8, Math.min(window.innerHeight - menuHeight - 8, rect.bottom - menuHeight));
      } else {
        left = Math.max(8, Math.min(rect.left, window.innerWidth - menuWidth - 8));
        top = Math.max(8, rect.top - menuHeight - 8);
      }
    } else {
      left = Math.max(8, Math.min(rect.right - menuWidth, window.innerWidth - menuWidth - 8));
      top = Math.min(rect.bottom + 6, Math.max(8, window.innerHeight - menuHeight - 8));
    }

    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
  }

  function closeMenu(returnFocus) {
    if (menu.hidden) return;
    menu.hidden = true;
    const prev = activeTrigger;
    activeTrigger = null;
    triggers.forEach((btn) => btn.setAttribute("aria-expanded", "false"));
    if (returnFocus && prev) {
      prev.focus();
    }
  }

  function openMenu(trigger, focusFirst) {
    if (tooltip) {
      tooltip.hidden = true;
      tooltip.replaceChildren();
    }
    if (activeTrigger && activeTrigger !== trigger) {
      activeTrigger.setAttribute("aria-expanded", "false");
    }
    activeTrigger = trigger;
    menu.setAttribute("aria-labelledby", trigger.id);
    triggers.forEach((btn) => btn.setAttribute("aria-expanded", btn === trigger ? "true" : "false"));
    positionMenu(trigger);
    if (focusFirst) {
      const items = getMenuItems();
      if (items[0]) items[0].focus();
    }
  }

  triggers.forEach((trigger) => {
    trigger.addEventListener("click", (event) => {
      event.stopPropagation();
      if (!menu.hidden && activeTrigger === trigger) {
        closeMenu(false);
      } else {
        openMenu(trigger, false);
      }
    });
    trigger.addEventListener("keydown", (event) => {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        openMenu(trigger, true);
        const items = getMenuItems();
        if (event.key === "ArrowUp" && items.length > 0) {
          items[items.length - 1].focus();
        }
      }
    });
  });

  menu.addEventListener("keydown", (event) => {
    const items = getMenuItems();
    if (items.length === 0) return;
    const idx = items.indexOf(document.activeElement);
    if (event.key === "Escape") {
      event.preventDefault();
      closeMenu(true);
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      items[(idx + 1) % items.length].focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      items[(idx - 1 + items.length) % items.length].focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      items[0].focus();
    } else if (event.key === "End") {
      event.preventDefault();
      items[items.length - 1].focus();
    } else if (event.key === "Tab") {
      closeMenu(false);
    }
  });

  document.addEventListener("click", (event) => {
    if (menu.hidden) return;
    const target = event.target instanceof Node ? event.target : null;
    if (target && (menu.contains(target) || triggers.some((btn) => btn.contains(target)))) {
      return;
    }
    closeMenu(false);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !menu.hidden && !menu.contains(document.activeElement)) {
      event.preventDefault();
      closeMenu(true);
    }
  });

  window.addEventListener("resize", () => closeMenu(false), { passive: true });
  window.addEventListener("scroll", () => {
    if (!menu.hidden && activeTrigger) positionMenu(activeTrigger);
  }, { passive: true });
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
