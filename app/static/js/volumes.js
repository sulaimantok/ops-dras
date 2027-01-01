// Progressive enhancement for Volume Inventory: Copy Volume ID with visible failure feedback.
(function () {
  const copyBtn = document.querySelector(".copy-vol-id-btn");
  if (!copyBtn) return;

  const statusEl = document.getElementById("vol-copy-status");
  const codeEl = document.getElementById("drilldown-vol-id");

  function selectFallbackText() {
    if (!codeEl || !window.getSelection) return;
    const range = document.createRange();
    range.selectNodeContents(codeEl);
    const sel = window.getSelection();
    if (sel) {
      sel.removeAllRanges();
      sel.addRange(range);
    }
  }

  function showStatus(message, isError) {
    if (!statusEl) return;
    statusEl.hidden = false;
    statusEl.textContent = message;
    statusEl.classList.toggle("is-error", Boolean(isError));
    statusEl.classList.toggle("is-ok", !isError);
  }

  function markCopied() {
    const prev = copyBtn.dataset.defaultLabel || copyBtn.textContent;
    copyBtn.dataset.defaultLabel = prev;
    copyBtn.textContent = "Copied";
    showStatus("Volume ID copied to clipboard.", false);
    window.setTimeout(() => {
      if (copyBtn.isConnected) copyBtn.textContent = prev;
    }, 1800);
  }

  function markFailed() {
    showStatus("Copy failed. Select and copy the Volume ID manually.", true);
    selectFallbackText();
  }

  copyBtn.addEventListener("click", () => {
    const value = copyBtn.dataset.copy || "";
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
})();
