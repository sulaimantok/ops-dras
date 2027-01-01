// Disable submit buttons on submit to prevent duplicate requests.
// Leave forms alone when another handler cancels submission.
document.addEventListener("submit", (event) => {
  if (event.defaultPrevented) return;
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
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

// Mobile and tablet slide-out sidebar drawer with Escape close and focus return.
(function () {
  const toggle = document.querySelector(".nav-toggle");
  const sidebar = document.getElementById("sidebar-nav");
  const closeBtn = document.querySelector(".drawer-close");
  const backdrop = document.getElementById("drawer-backdrop");
  if (!toggle || !sidebar) return;

  const mobileQuery = window.matchMedia("(max-width: 1079px)");

  function isOpen() {
    return document.body.classList.contains("drawer-open");
  }

  function setOpen(open, returnFocus) {
    document.body.classList.toggle("drawer-open", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (backdrop) backdrop.hidden = !open;
    if (open) {
      if (closeBtn && mobileQuery.matches) closeBtn.focus();
    } else if (returnFocus) {
      toggle.focus();
    }
  }

  toggle.addEventListener("click", () => {
    setOpen(!isOpen(), false);
  });

  if (closeBtn) {
    closeBtn.addEventListener("click", () => setOpen(false, true));
  }

  if (backdrop) {
    backdrop.addEventListener("click", () => setOpen(false, true));
  }

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && isOpen()) {
      setOpen(false, true);
    }
  });

  const handleViewportChange = (mq) => {
    if (!mq.matches && isOpen()) {
      setOpen(false, false);
    }
  };
  if (typeof mobileQuery.addEventListener === "function") {
    mobileQuery.addEventListener("change", handleViewportChange);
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
