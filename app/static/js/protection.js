// Protection page interactions: Back up volume filter and Restore Workflow panel.
// All dynamic DOM nodes are built with createElement/textContent to avoid XSS.
(function () {
  const volumeFilter = document.getElementById("volume-filter");
  if (volumeFilter) {
    volumeFilter.addEventListener("input", () => {
      const needle = volumeFilter.value.trim().toLowerCase();
      let visible = 0;
      document.querySelectorAll("#protection-volume-table tbody tr").forEach((row) => {
        const match = (row.dataset.volumeSearch || "").includes(needle);
        row.hidden = !match;
        if (match) visible += 1;
      });
      const countEl = document.getElementById("volume-visible-count");
      if (countEl) countEl.textContent = String(visible);
    });
  }

  const form = document.getElementById("restore-plan-form");
  if (!form) return;

  const destClusterSelect = document.getElementById("plan-dest-cluster");
  const radioNew = document.getElementById("plan-target-new");
  const radioExisting = document.getElementById("plan-target-existing");
  const existingSection = document.getElementById("plan-existing-section");
  const existingStatus = document.getElementById("plan-existing-status");
  const existingError = document.getElementById("plan-existing-error");
  const existingPicker = document.getElementById("plan-existing-picker");
  const destVolumeSelect = document.getElementById("plan-dest-volume");
  const blockedNote = document.getElementById("plan-hidden-note");
  const unknownSizeNote = document.getElementById("plan-size-warning");
  const preflightSection = document.getElementById("plan-preflight-section");
  const preflightCards = document.getElementById("plan-preflight-cards");
  const blockedBanner = document.getElementById("plan-blocked-banner");
  const overwriteBox = document.getElementById("plan-overwrite-box");
  const overwriteHeading = document.getElementById("plan-overwrite-heading");
  const overwriteName = document.getElementById("plan-overwrite-name");
  const overwriteSize = document.getElementById("plan-overwrite-size");
  const overwriteId = document.getElementById("plan-overwrite-id");
  const overwriteStatus = document.getElementById("plan-overwrite-status");
  const overwriteLastBackup = document.getElementById("plan-overwrite-last-backup");
  const copyBtn = document.getElementById("plan-copy-target-id");
  const copyStatus = document.getElementById("plan-copy-status");
  const confirmLabel = document.getElementById("plan-confirm-label");
  const confirmInput = document.getElementById("plan-confirm-input");
  const resetBtn = document.getElementById("plan-reset-btn");
  const submitBtn = document.getElementById("plan-submit-btn");

  const summaryRoute = document.getElementById("summary-route");
  const summaryMode = document.getElementById("summary-mode");
  const summaryTarget = document.getElementById("summary-target");
  const summaryGuard = document.getElementById("summary-guard");
  const summaryCallout = document.getElementById("summary-callout");

  let confirmVolumeIdInput = document.getElementById("plan-confirm-volume-id");
  if (!confirmVolumeIdInput) {
    confirmVolumeIdInput = document.createElement("input");
    confirmVolumeIdInput.type = "hidden";
    confirmVolumeIdInput.id = "plan-confirm-volume-id";
    confirmVolumeIdInput.name = "confirm_overwrite_volume_id";
    confirmVolumeIdInput.value = "";
    form.prepend(confirmVolumeIdInput);
  }
  if (confirmInput && confirmInput.name === "confirm_overwrite_volume_id") {
    confirmInput.removeAttribute("name");
  }

  const sourceClusterName = form.dataset.sourceCluster || "unknown";
  let selectedSourceSize = parsePositiveInt(form.dataset.sourceSize);
  let volumeFetchSeq = 0;
  let volumeAbortController = null;
  let loadedVolumes = [];
  let nameCounts = {};
  let expectedConfirm = "";
  let currentTargetVolume = null;

  function parsePositiveInt(raw) {
    if (raw === null || raw === undefined || raw === "") return null;
    const n = Number(raw);
    return Number.isInteger(n) && n > 0 ? n : null;
  }

  function formatGib(n) {
    return `${n.toLocaleString("en-US")} GiB`;
  }

  function clearEl(el) {
    if (el) el.replaceChildren();
  }

  function selectedClusterName() {
    const opt = destClusterSelect && destClusterSelect.selectedOptions[0];
    return opt && opt.value ? opt.textContent.trim() : "";
  }

  function clearConfirmation() {
    if (confirmInput) confirmInput.value = "";
    if (confirmVolumeIdInput) confirmVolumeIdInput.value = "";
    expectedConfirm = "";
  }

  function hideCopyStatus() {
    if (copyStatus) {
      copyStatus.hidden = true;
      copyStatus.textContent = "";
      copyStatus.classList.remove("is-error", "is-ok");
    }
  }

  function setGuardStatus(label, tone) {
    if (!summaryGuard) return;
    clearEl(summaryGuard);
    const span = document.createElement("span");
    const toneClass = { ok: "ok", wait: "wait", bad: "bad-t" }[tone] || "off";
    span.className = `st ${toneClass}`;
    span.textContent = label;
    summaryGuard.appendChild(span);
  }

  function setCallout(message, tone) {
    if (!summaryCallout) return;
    summaryCallout.textContent = message;
    summaryCallout.className = `rw-callout is-${tone || "ok"}`;
  }

  function updateSummaryBase(modeText, targetText) {
    const destName = selectedClusterName();
    if (summaryRoute) {
      summaryRoute.textContent = `${sourceClusterName} to ${destName || "Select cluster"}`;
    }
    if (summaryMode) summaryMode.textContent = modeText;
    if (summaryTarget) summaryTarget.textContent = targetText;
  }

  function abortPendingFetch() {
    volumeFetchSeq += 1;
    if (volumeAbortController) {
      volumeAbortController.abort();
      volumeAbortController = null;
    }
  }

  function evaluateVolume(v) {
    const size = parsePositiveInt(v.size);
    const displayName = v.name || v.id || "(unnamed)";
    const status = v.status || "unknown";
    const statusBlocked = status !== "available";

    let capacityState = "ok";
    let capacityTitle = "";
    let capacityDetail = "";

    if (size === null) {
      capacityState = "unknown_dest";
      capacityTitle = "Capacity check blocked: target size unknown";
      capacityDetail = `${displayName} does not report a known size in OpenStack. Overwriting is blocked until capacity can be verified. Restore to a new volume instead.`;
    } else if (selectedSourceSize === null) {
      capacityState = "unknown_source";
      capacityTitle = "Capacity check blocked: source size unknown";
      capacityDetail = "Source backup size could not be verified. Overwriting is blocked until both capacities are known. Restore to a new volume instead.";
    } else if (size < selectedSourceSize) {
      capacityState = "too_small";
      capacityTitle = `Capacity check blocked (${formatGib(size)} < ${formatGib(selectedSourceSize)})`;
      capacityDetail = `${displayName} (${formatGib(size)}) is smaller than this ${formatGib(selectedSourceSize)} backup. Select a volume of at least ${formatGib(selectedSourceSize)} or restore to a new volume.`;
    } else {
      capacityState = "ok";
      capacityTitle = `Capacity check passed (${formatGib(size)} >= ${formatGib(selectedSourceSize)})`;
      capacityDetail = `${displayName} can accommodate this ${formatGib(selectedSourceSize)} backup.`;
    }

    const blockedReasons = [];
    const optionTags = [];
    if (statusBlocked) {
      blockedReasons.push(`${status} (must be available)`);
      optionTags.push(status);
    }
    if (capacityState === "unknown_dest") {
      blockedReasons.push("Size unknown");
      optionTags.push("Size unknown");
    } else if (capacityState === "unknown_source") {
      blockedReasons.push("Source size unknown");
      optionTags.push("Source size unknown");
    } else if (capacityState === "too_small") {
      blockedReasons.push(`${formatGib(size)} < ${formatGib(selectedSourceSize)}`);
      optionTags.push(`${formatGib(size)} < ${formatGib(selectedSourceSize)}`);
    }

    const isBlocked = blockedReasons.length > 0;
    const sizeLabel = size !== null ? formatGib(size) : "Size unknown";
    const optionLabel = isBlocked
      ? `${displayName} · ${optionTags.join(" · ")} (blocked)`
      : `${displayName} · Available · ${sizeLabel}`;

    return {
      id: v.id,
      name: displayName,
      raw_name: (v.raw_name || "").trim(),
      size,
      status,
      statusBlocked,
      capacityState,
      capacityTitle,
      capacityDetail,
      isBlocked,
      blockedReasons,
      optionLabel,
      last_backup_at: v.last_backup_at || null,
      last_backup_type: v.last_backup_type || null,
    };
  }

  function buildPreflightCard(title, detail, tone) {
    const card = document.createElement("div");
    card.className = `rw-check is-${tone}`;
    const strong = document.createElement("strong");
    strong.textContent = title;
    const p = document.createElement("p");
    p.className = "small";
    p.textContent = detail;
    card.append(strong, p);
    return card;
  }

  function renderPreflight(volume) {
    if (!preflightSection || !preflightCards || !blockedBanner) return;
    clearEl(preflightCards);
    clearEl(blockedBanner);
    if (!volume) {
      preflightSection.hidden = true;
      blockedBanner.hidden = true;
      return;
    }

    const clusterName = selectedClusterName() || "selected cluster";
    const statusTone = volume.statusBlocked ? "bad" : "ok";
    const statusTitle = volume.statusBlocked
      ? `Target status blocked: ${volume.status}`
      : "Target status: Available";
    const statusDetail = volume.statusBlocked
      ? `${volume.name} is currently ${volume.status} on ${clusterName}. Only available volumes can be overwritten.`
      : `${volume.name} on ${clusterName} is available for overwrite validation.`;

    const capTone = volume.capacityState === "ok"
      ? "ok"
      : (volume.capacityState === "unknown_dest" || volume.capacityState === "unknown_source" ? "warn" : "bad");

    preflightCards.append(
      buildPreflightCard(statusTitle, statusDetail, statusTone),
      buildPreflightCard(volume.capacityTitle, volume.capacityDetail, capTone)
    );
    preflightSection.hidden = false;

    if (volume.isBlocked) {
      const notice = document.createElement("div");
      notice.className = "notice notice-error";
      notice.setAttribute("role", "alert");
      notice.setAttribute("aria-live", "assertive");
      const body = document.createElement("div");
      body.className = "notice-body";
      const p = document.createElement("p");
      p.textContent = `Overwrite blocked for ${volume.name}: ${volume.blockedReasons.join("; ")}. Choose an eligible available target with verified capacity or switch to "Create a new volume".`;
      body.appendChild(p);
      notice.appendChild(body);
      blockedBanner.appendChild(notice);
      blockedBanner.hidden = false;
    } else {
      blockedBanner.hidden = true;
    }
  }

  function setSubmitNew() {
    if (!submitBtn) return;
    const hasCluster = Boolean(destClusterSelect && destClusterSelect.value);
    submitBtn.className = "btn btn-primary btn-submit";
    submitBtn.textContent = "Restore to a new volume";
    submitBtn.disabled = !hasCluster;
    updateSummaryBase("New volume", "New volume");
    if (hasCluster) {
      setGuardStatus("Ready", "ok");
      setCallout("New volume restore leaves all existing volumes untouched.", "ok");
    } else {
      setGuardStatus("Cluster required", "wait");
      setCallout("Select a destination cluster before queueing a restore.", "warn");
    }
  }

  function setSubmitOverwrite(volume) {
    if (!submitBtn) return;
    if (volume.isBlocked) {
      submitBtn.className = "btn btn-danger btn-submit";
      submitBtn.textContent = "Overwrite blocked";
      submitBtn.disabled = true;
      if (confirmVolumeIdInput) confirmVolumeIdInput.value = "";
      updateSummaryBase("Overwrite existing", volume.name);
      setGuardStatus("Blocked", "bad");
      setCallout(`Overwrite is blocked: ${volume.blockedReasons.join("; ")}.`, "bad");
      return;
    }

    submitBtn.className = "btn btn-danger btn-submit";
    submitBtn.textContent = `Overwrite ${volume.name}`;
    const matched = Boolean(confirmInput && expectedConfirm && confirmInput.value === expectedConfirm);
    if (confirmVolumeIdInput) {
      confirmVolumeIdInput.value = matched ? volume.id : "";
    }
    submitBtn.disabled = !matched;
    updateSummaryBase("Overwrite existing", volume.name);
    if (matched) {
      setGuardStatus("Verified", "ok");
      setCallout(`Confirmation matches ${volume.name}. Ready to queue overwrite restore.`, "ok");
    } else {
      setGuardStatus("Action required", "wait");
      setCallout(`Type ${expectedConfirm} exactly to verify overwrite before submitting.`, "warn");
    }
  }

  function resetToNewVolume() {
    abortPendingFetch();
    if (radioNew) radioNew.checked = true;
    if (radioExisting) radioExisting.checked = false;
    if (existingSection) existingSection.hidden = true;
    if (existingStatus) {
      existingStatus.hidden = true;
      existingStatus.textContent = "";
    }
    if (existingError) {
      existingError.hidden = true;
      clearEl(existingError);
    }
    if (existingPicker) existingPicker.hidden = true;
    if (destVolumeSelect) {
      clearEl(destVolumeSelect);
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "Select a volume";
      destVolumeSelect.appendChild(opt);
      destVolumeSelect.disabled = true;
    }
    if (blockedNote) {
      blockedNote.hidden = true;
      blockedNote.textContent = "";
    }
    if (unknownSizeNote) {
      unknownSizeNote.hidden = true;
      unknownSizeNote.textContent = "";
    }
    renderPreflight(null);
    if (overwriteBox) overwriteBox.hidden = true;
    if (confirmInput) confirmInput.required = false;
    hideCopyStatus();
    currentTargetVolume = null;
    clearConfirmation();
    setSubmitNew();
  }

  function renderFetchError(clusterId, clusterName, summary, detail) {
    if (existingStatus) existingStatus.hidden = true;
    if (existingPicker) existingPicker.hidden = true;
    if (overwriteBox) overwriteBox.hidden = true;
    renderPreflight(null);
    if (destVolumeSelect) {
      clearEl(destVolumeSelect);
      destVolumeSelect.disabled = true;
    }
    currentTargetVolume = null;
    clearConfirmation();
    if (submitBtn) {
      submitBtn.className = "btn btn-danger btn-submit";
      submitBtn.textContent = "Choose an existing volume";
      submitBtn.disabled = true;
    }
    updateSummaryBase("Overwrite existing", "Unavailable");
    setGuardStatus("Error", "bad");
    setCallout(`Could not load volumes from ${clusterName}. Retry or switch to "Create a new volume".`, "bad");

    if (!existingError) return;
    clearEl(existingError);

    const notice = document.createElement("div");
    notice.className = "notice notice-error";
    notice.setAttribute("role", "alert");
    notice.setAttribute("aria-live", "assertive");

    const body = document.createElement("div");
    body.className = "notice-body";

    const pMain = document.createElement("p");
    const strong = document.createElement("strong");
    strong.textContent = `Could not load volumes from ${clusterName}. `;
    pMain.appendChild(strong);
    pMain.appendChild(document.createTextNode(summary));
    body.appendChild(pMain);

    const pHint = document.createElement("p");
    pHint.className = "muted small";
    pHint.textContent = "Retry loading volumes or switch back to \"Create a new volume\".";
    body.appendChild(pHint);

    if (detail) {
      const details = document.createElement("details");
      const sum = document.createElement("summary");
      sum.textContent = "Technical details";
      const code = document.createElement("code");
      code.textContent = detail;
      details.appendChild(sum);
      details.appendChild(code);
      body.appendChild(details);
    }

    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn btn-secondary";
    retryBtn.textContent = "Try again";
    retryBtn.addEventListener("click", () => {
      loadDestinationVolumes(clusterId);
    });

    notice.appendChild(body);
    notice.appendChild(retryBtn);
    existingError.appendChild(notice);
    existingError.hidden = false;
  }

  function renderOverwriteBox(volume) {
    currentTargetVolume = volume;
    clearConfirmation();
    hideCopyStatus();
    renderPreflight(volume);

    if (!volume) {
      if (overwriteBox) overwriteBox.hidden = true;
      if (confirmInput) confirmInput.required = false;
      if (submitBtn) {
        submitBtn.className = "btn btn-danger btn-submit";
        submitBtn.textContent = loadedVolumes.length === 0 ? "No volumes found" : "Select a volume to inspect";
        submitBtn.disabled = true;
      }
      updateSummaryBase("Overwrite existing", "Select target");
      setGuardStatus("Target required", "wait");
      setCallout("Choose a destination volume to run status and capacity preflight checks.", "warn");
      return;
    }

    if (volume.isBlocked) {
      if (overwriteBox) overwriteBox.hidden = true;
      if (confirmInput) confirmInput.required = false;
      setSubmitOverwrite(volume);
      return;
    }

    const clusterName = selectedClusterName() || "selected cluster";
    if (overwriteHeading) {
      overwriteHeading.textContent = `This erases ${volume.name} on ${clusterName}`;
    }
    if (overwriteName) {
      overwriteName.textContent = volume.name;
    }
    if (overwriteSize) {
      overwriteSize.textContent = selectedSourceSize !== null
        ? `${formatGib(volume.size)} (source needs ${formatGib(selectedSourceSize)})`
        : formatGib(volume.size);
    }
    if (overwriteId) {
      clearEl(overwriteId);
      const code = document.createElement("code");
      code.textContent = volume.id;
      overwriteId.appendChild(code);
    }
    if (overwriteStatus) {
      overwriteStatus.textContent = volume.status;
    }
    if (overwriteLastBackup) {
      overwriteLastBackup.textContent = volume.last_backup_at
        ? `${volume.last_backup_at}${volume.last_backup_type ? ` (${volume.last_backup_type})` : ""}`
        : "None found in ops-dras";
    }
    if (copyBtn) {
      copyBtn.dataset.copy = volume.id;
    }

    const rawName = (volume.raw_name || "").trim();
    const isDuplicate = Boolean(rawName) && (nameCounts[rawName.toLowerCase()] || 0) > 1;
    if (!rawName) {
      expectedConfirm = volume.id;
      if (confirmLabel) {
        confirmLabel.textContent = `This volume has no name. Type volume ID ${volume.id} to continue`;
      }
    } else if (isDuplicate) {
      expectedConfirm = volume.id;
      if (confirmLabel) {
        confirmLabel.textContent = `Multiple volumes share the name ${rawName} on ${clusterName}. Type volume ID ${volume.id} to continue`;
      }
    } else {
      expectedConfirm = rawName;
      if (confirmLabel) {
        confirmLabel.textContent = `Type ${rawName} to continue`;
      }
    }

    if (confirmInput) confirmInput.required = true;
    if (overwriteBox) overwriteBox.hidden = false;
    setSubmitOverwrite(volume);
  }

  function applyLoadedVolumes(volumes, selectedVolumeId) {
    if (existingStatus) existingStatus.hidden = true;
    if (existingError) {
      existingError.hidden = true;
      clearEl(existingError);
    }
    if (existingPicker) existingPicker.hidden = false;

    nameCounts = {};
    volumes.forEach((v) => {
      const key = (v.raw_name || "").trim().toLowerCase();
      if (key) nameCounts[key] = (nameCounts[key] || 0) + 1;
    });

    const evaluated = volumes.map(evaluateVolume);
    const blocked = evaluated.filter((v) => v.isBlocked);
    loadedVolumes = evaluated;

    if (destVolumeSelect) {
      clearEl(destVolumeSelect);
      if (evaluated.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "No volumes on this cluster";
        destVolumeSelect.appendChild(opt);
        destVolumeSelect.disabled = true;
      } else {
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "Select a volume";
        placeholder.selected = true;
        destVolumeSelect.appendChild(placeholder);
        evaluated.forEach((v) => {
          const opt = document.createElement("option");
          opt.value = v.id;
          opt.textContent = v.optionLabel;
          destVolumeSelect.appendChild(opt);
        });
        destVolumeSelect.disabled = false;
      }
    }

    if (blockedNote) {
      if (blocked.length > 0) {
        const shown = blocked.slice(0, 4).map((b) => `${b.name} (${b.blockedReasons.join(", ")})`).join("; ");
        const extra = blocked.length > 4 ? `; and ${blocked.length - 4} more` : "";
        const noun = blocked.length === 1 ? "target" : "targets";
        blockedNote.textContent = `${blocked.length} ${noun} blocked: ${shown}${extra}.`;
        blockedNote.hidden = false;
      } else {
        blockedNote.hidden = true;
        blockedNote.textContent = "";
      }
    }

    if (unknownSizeNote) {
      if (selectedSourceSize === null) {
        unknownSizeNote.textContent = "Source backup capacity is unknown. Overwriting any existing volume is blocked; restore to a new volume instead.";
        unknownSizeNote.hidden = false;
      } else {
        unknownSizeNote.hidden = true;
        unknownSizeNote.textContent = "";
      }
    }

    const selected = evaluated.find((volume) => volume.id === selectedVolumeId) || null;
    if (selected && destVolumeSelect) destVolumeSelect.value = selected.id;
    renderOverwriteBox(selected);
  }

  async function loadDestinationVolumes(clusterId, selectedVolumeId) {
    if (!clusterId) {
      resetToNewVolume();
      return;
    }
    if (existingSection) existingSection.hidden = false;

    abortPendingFetch();
    const seq = volumeFetchSeq;
    const controller = new AbortController();
    volumeAbortController = controller;
    const clusterName = selectedClusterName() || "selected cluster";

    if (existingError) {
      existingError.hidden = true;
      clearEl(existingError);
    }
    if (existingPicker) existingPicker.hidden = true;
    if (overwriteBox) overwriteBox.hidden = true;
    renderPreflight(null);
    if (existingStatus) {
      existingStatus.textContent = `Loading volumes from ${clusterName}...`;
      existingStatus.hidden = false;
    }
    if (submitBtn) {
      submitBtn.className = "btn btn-danger btn-submit";
      submitBtn.textContent = "Loading volumes...";
      submitBtn.disabled = true;
    }
    updateSummaryBase("Overwrite existing", "Loading...");
    clearConfirmation();

    try {
      const resp = await fetch(`/api/clusters/${encodeURIComponent(clusterId)}/volumes`, {
        signal: controller.signal,
        headers: { Accept: "application/json" },
      });
      let payload = null;
      try {
        payload = await resp.json();
      } catch (_parseErr) {
        payload = null;
      }
      if (seq !== volumeFetchSeq || !destClusterSelect || destClusterSelect.value !== String(clusterId)) {
        return;
      }
      if (!resp.ok || !Array.isArray(payload)) {
        const msg = payload && payload.error ? payload.error : `Server returned HTTP ${resp.status}.`;
        const detail = payload && payload.detail ? payload.detail : "";
        renderFetchError(clusterId, clusterName, msg, detail);
        return;
      }
      applyLoadedVolumes(payload, selectedVolumeId);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (seq !== volumeFetchSeq || !destClusterSelect || destClusterSelect.value !== String(clusterId)) {
        return;
      }
      renderFetchError(clusterId, clusterName, "Could not reach ops-dras or the cluster timed out.", "");
    } finally {
      if (volumeAbortController === controller) {
        volumeAbortController = null;
      }
    }
  }

  function selectTargetIdText() {
    const codeEl = overwriteId && overwriteId.querySelector("code");
    if (!codeEl || !window.getSelection) return;
    const range = document.createRange();
    range.selectNodeContents(codeEl);
    const sel = window.getSelection();
    if (sel) {
      sel.removeAllRanges();
      sel.addRange(range);
    }
  }

  if (copyBtn) {
    copyBtn.addEventListener("click", () => {
      const value = copyBtn.dataset.copy || "";
      const showCopy = (msg, isError) => {
        if (!copyStatus) return;
        copyStatus.hidden = false;
        copyStatus.textContent = msg;
        copyStatus.classList.toggle("is-error", Boolean(isError));
        copyStatus.classList.toggle("is-ok", !isError);
      };
      const markOk = () => {
        const prev = copyBtn.dataset.defaultLabel || copyBtn.textContent;
        copyBtn.dataset.defaultLabel = prev;
        copyBtn.textContent = "Copied";
        showCopy("Target ID copied to clipboard.", false);
        window.setTimeout(() => {
          if (copyBtn.isConnected) copyBtn.textContent = prev;
        }, 1800);
      };
      const markFail = () => {
        showCopy("Copy failed. Select and copy the Target ID manually.", true);
        selectTargetIdText();
      };
      if (!value) {
        markFail();
        return;
      }
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(value).then(markOk).catch(() => {
          markFail();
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
        markOk();
      } else {
        markFail();
      }
    });
  }

  if (destClusterSelect) {
    destClusterSelect.addEventListener("change", () => {
      resetToNewVolume();
    });
  }

  if (radioNew) {
    radioNew.addEventListener("change", () => {
      if (radioNew.checked) {
        if (confirmInput) confirmInput.required = false;
        resetToNewVolume();
      }
    });
  }

  if (radioExisting) {
    radioExisting.addEventListener("change", () => {
      if (radioExisting.checked) {
        if (!destClusterSelect || !destClusterSelect.value) {
          resetToNewVolume();
          if (existingSection) existingSection.hidden = false;
          if (existingStatus) {
            existingStatus.textContent = "Select a destination cluster first.";
            existingStatus.hidden = false;
          }
          if (destClusterSelect) destClusterSelect.focus();
          return;
        }
        loadDestinationVolumes(destClusterSelect.value);
      }
    });
  }

  if (destVolumeSelect) {
    destVolumeSelect.addEventListener("change", () => {
      const chosen = destVolumeSelect.value
        ? loadedVolumes.find((v) => v.id === destVolumeSelect.value) || null
        : null;
      renderOverwriteBox(chosen);
    });
  }

  if (confirmInput) {
    confirmInput.addEventListener("input", () => {
      if (currentTargetVolume) {
        setSubmitOverwrite(currentTargetVolume);
      }
    });
  }

  if (resetBtn) {
    resetBtn.addEventListener("click", () => {
      if (confirmInput) confirmInput.required = false;
      resetToNewVolume();
    });
  }

  form.addEventListener("submit", (event) => {
    const isExisting = Boolean(radioExisting && radioExisting.checked);
    if (!destClusterSelect || !destClusterSelect.value) {
      event.preventDefault();
      if (destClusterSelect) destClusterSelect.focus();
      return;
    }
    if (isExisting) {
      const volId = destVolumeSelect ? destVolumeSelect.value : "";
      if (!currentTargetVolume || currentTargetVolume.isBlocked) {
        event.preventDefault();
        if (destVolumeSelect) destVolumeSelect.focus();
        return;
      }
      const typedOk = Boolean(confirmInput && expectedConfirm && confirmInput.value === expectedConfirm);
      if (!volId || !typedOk || !confirmVolumeIdInput || confirmVolumeIdInput.value !== volId) {
        event.preventDefault();
        if (confirmInput) confirmInput.focus();
      }
    } else {
      if (destVolumeSelect) destVolumeSelect.disabled = true;
      if (confirmVolumeIdInput) confirmVolumeIdInput.value = "";
    }
  });

  window.addEventListener("pageshow", () => {
    if (radioExisting && radioExisting.checked && destClusterSelect && destClusterSelect.value) {
      loadDestinationVolumes(destClusterSelect.value, destVolumeSelect?.value);
    } else {
      resetToNewVolume();
    }
  });

  if (radioExisting && radioExisting.checked && destClusterSelect && destClusterSelect.value) {
    loadDestinationVolumes(destClusterSelect.value, destVolumeSelect?.value);
  } else {
    setSubmitNew();
  }
})();
