// Client-side UX helpers for Account Center tabs (server remains authoritative).
(function () {
  const MAX_BYTES = 2 * 1024 * 1024;
  const ALLOWED_TYPES = new Set(["image/png", "image/jpeg", "image/webp"]);

  // Photo upload instant validation & size hint.
  const fileInput = document.getElementById("avatar-file");
  const fileHint = document.getElementById("avatar-file-hint");
  const preview = document.getElementById("account-photo-preview");
  if (fileInput && fileHint) {
    const defaultHint = fileHint.textContent;
    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      fileHint.classList.remove("is-error");
      if (!file) {
        fileHint.textContent = defaultHint;
        return;
      }
      const sizeKb = Math.max(1, Math.round(file.size / 1024));
      if (file.type && !ALLOWED_TYPES.has(file.type)) {
        fileHint.textContent = `Unsupported file type (${file.type}). Choose PNG, JPEG, or WebP.`;
        fileHint.classList.add("is-error");
        return;
      }
      if (file.size > MAX_BYTES) {
        fileHint.textContent = `File is ${sizeKb} KiB. Maximum upload size is 2048 KiB (2 MiB).`;
        fileHint.classList.add("is-error");
        return;
      }
      fileHint.textContent = `Selected ${file.name} (${sizeKb} KiB). Will be cropped to 256x256 and stripped of metadata.`;
      if (preview && window.URL && typeof window.URL.createObjectURL === "function") {
        const objectUrl = window.URL.createObjectURL(file);
        const img = document.createElement("img");
        img.src = objectUrl;
        img.alt = "";
        img.width = 64;
        img.height = 64;
        img.addEventListener("load", () => window.URL.revokeObjectURL(objectUrl), { once: true });
        preview.replaceChildren(img);
      }
    });
  }

  // Password confirmation match hint.
  const newPw = document.getElementById("new-password");
  const confirmPw = document.getElementById("confirm-password");
  const matchHint = document.getElementById("password-match-hint");
  if (newPw && confirmPw && matchHint) {
    function syncMatch() {
      if (!confirmPw.value) {
        matchHint.hidden = true;
        matchHint.textContent = "";
        return;
      }
      if (newPw.value !== confirmPw.value) {
        matchHint.textContent = "Passwords do not match.";
        matchHint.hidden = false;
      } else {
        matchHint.hidden = true;
        matchHint.textContent = "";
      }
    }
    newPw.addEventListener("input", syncMatch);
    confirmPw.addEventListener("input", syncMatch);
  }

  // Keep per-user localStorage sidebar flag aligned when saving Preferences form.
  const prefsForm = document.getElementById("preferences-form");
  const sidebarCheckbox = document.getElementById("pref-sidebar-collapsed");
  if (prefsForm && sidebarCheckbox) {
    const key = prefsForm.dataset.sidebarKey;
    prefsForm.addEventListener("submit", () => {
      if (!key) return;
      try {
        window.localStorage.setItem(key, sidebarCheckbox.checked ? "1" : "0");
      } catch (_err) {
        // Ignore blocked storage.
      }
    });
  }
})();
