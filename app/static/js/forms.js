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
