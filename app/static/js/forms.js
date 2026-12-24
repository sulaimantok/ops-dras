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

// Mobile navigation disclosure toggle with Escape close.
(function () {
  const toggle = document.querySelector(".nav-toggle");
  const header = document.querySelector(".topbar");
  if (!toggle || !header) return;

  function setOpen(open) {
    header.classList.toggle("open", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
  }

  toggle.addEventListener("click", () => {
    setOpen(!header.classList.contains("open"));
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && header.classList.contains("open")) {
      setOpen(false);
      toggle.focus();
    }
  });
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
