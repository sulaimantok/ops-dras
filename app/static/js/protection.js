// Protection page interactions: Back up volume filter and Restore plan panel.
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

  const planVolName = document.getElementById("plan-vol-name");
  const planVolMeta = document.getElementById("plan-vol-meta");
  const planUnverifiedNote = document.getElementById("plan-unverified-note");
  const destClusterSelect = document.getElementById("plan-dest-cluster");
  const radioNew = document.getElementById("plan-target-new");
  const radioExisting = document.getElementById("plan-target-existing");
  const existingSection = document.getElementById("plan-existing-section");
  const existingStatus = document.getElementById("plan-existing-status");
  const existingError = document.getElementById("plan-existing-error");
  const existingPicker = document.getElementById("plan-existing-picker");
  const destVolumeSelect = document.getElementById("plan-dest-volume");
  const hiddenVolumesNote = document.getElementById("plan-hidden-note");
  const unknownSizeNote = document.getElementById("plan-size-warning");
  const overwriteBox = document.getElementById("plan-overwrite-box");
  const overwriteHeading = document.getElementById("plan-overwrite-heading");
  const overwriteSize = document.getElementById("plan-overwrite-size");
  const overwriteId = document.getElementById("plan-overwrite-id");
  const overwriteLastBackup = document.getElementById("plan-overwrite-last-backup");
  const confirmLabel = document.getElementById("plan-confirm-label");
  const confirmInput = document.getElementById("plan-confirm-input");
  const resetBtn = document.getElementById("plan-reset-btn");
  const submitBtn = document.getElementById("plan-submit-btn");

  let confirmVolumeIdInput = document.getElementById("plan-confirm-volume-id");
  if (!confirmVolumeIdInput) {
    confirmVolumeIdInput = document.createElement("input");
    confirmVolumeIdInput.type = "hidden";
    confirmVolumeIdInput.id = "plan-confirm-volume-id";
    confirmVolumeIdInput.name = "confirm_overwrite_volume_id";
    confirmVolumeIdInput.value = "";
    form.prepend(confirmVolumeIdInput);
  }
  // When progressive-enhancing a No-JS existing-volume page, keep server submission bound
  // to the hidden volume ID input while the visible input accepts the volume name or ID.
  if (confirmInput && confirmInput.name === "confirm_overwrite_volume_id") {
    confirmInput.removeAttribute("name");
  }

  const singleCluster = form.dataset.singleCluster === "true";
  let selectedSourceSize = parsePositiveInt(form.dataset.sourceSize);
  let volumeFetchSeq = 0;
  let volumeAbortController = null;
  let loadedEligible = [];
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
    return opt ? opt.textContent.trim() : "selected cluster";
  }

  function clearConfirmation() {
    if (confirmInput) confirmInput.value = "";
    if (confirmVolumeIdInput) confirmVolumeIdInput.value = "";
    expectedConfirm = "";
  }

  function abortPendingFetch() {
    volumeFetchSeq += 1;
    if (volumeAbortController) {
      volumeAbortController.abort();
      volumeAbortController = null;
    }
  }

  function setSubmitNew() {
    if (!submitBtn) return;
    submitBtn.className = "btn btn-primary btn-submit";
    submitBtn.textContent = "Restore to a new volume";
    submitBtn.disabled = !(destClusterSelect && destClusterSelect.value);
  }

  function setSubmitOverwrite(volume) {
    if (!submitBtn) return;
    submitBtn.className = "btn btn-danger btn-submit";
    submitBtn.textContent = `Overwrite ${volume.name}`;
    const matched = Boolean(confirmInput && expectedConfirm && confirmInput.value === expectedConfirm);
    if (confirmVolumeIdInput) {
      confirmVolumeIdInput.value = matched ? volume.id : "";
    }
    submitBtn.disabled = !matched;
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
    if (hiddenVolumesNote) {
      hiddenVolumesNote.hidden = true;
      hiddenVolumesNote.textContent = "";
    }
    if (unknownSizeNote) {
      unknownSizeNote.hidden = true;
      unknownSizeNote.textContent = "";
    }
    if (overwriteBox) overwriteBox.hidden = true;
    currentTargetVolume = null;
    clearConfirmation();
    setSubmitNew();
  }

  function renderFetchError(clusterId, clusterName, summary, detail) {
    if (existingStatus) existingStatus.hidden = true;
    if (existingPicker) existingPicker.hidden = true;
    if (overwriteBox) overwriteBox.hidden = true;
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
    pHint.textContent = "Retry loading volumes or switch back to \"A new volume\".";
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
    if (!volume) {
      if (overwriteBox) overwriteBox.hidden = true;
      if (confirmInput) confirmInput.required = false;
      if (submitBtn) {
        submitBtn.className = "btn btn-danger btn-submit";
        submitBtn.textContent = loadedEligible.length === 0 ? "No eligible volume" : "Select a volume to overwrite";
        submitBtn.disabled = true;
      }
      return;
    }

    const clusterName = selectedClusterName();
    if (overwriteHeading) {
      overwriteHeading.textContent = `This erases ${volume.name} on ${clusterName}`;
    }
    if (overwriteSize) {
      overwriteSize.textContent = volume.size !== null
        ? formatGib(volume.size)
        : "Unknown (could not be checked against backup size)";
    }
    if (overwriteId) {
      clearEl(overwriteId);
      const code = document.createElement("code");
      code.textContent = volume.id;
      overwriteId.appendChild(code);
    }
    if (overwriteLastBackup) {
      overwriteLastBackup.textContent = volume.last_backup_at
        ? `${volume.last_backup_at}${volume.last_backup_type ? ` (${volume.last_backup_type})` : ""}`
        : "None found in ops-dras";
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

    const eligible = [];
    const hidden = [];
    volumes.forEach((v) => {
      const size = parsePositiveInt(v.size);
      const displayName = v.name || v.id || "(unnamed)";
      const norm = {
        id: v.id,
        name: displayName,
        raw_name: (v.raw_name || "").trim(),
        size,
        status: v.status || "unknown",
        last_backup_at: v.last_backup_at || null,
        last_backup_type: v.last_backup_type || null,
      };
      if (norm.status !== "available") {
        hidden.push(`${displayName} is ${norm.status} (must be available)`);
        return;
      }
      if (selectedSourceSize !== null && norm.size !== null && norm.size < selectedSourceSize) {
        hidden.push(`${displayName} is ${formatGib(norm.size)}, smaller than this ${formatGib(selectedSourceSize)} backup`);
        return;
      }
      eligible.push(norm);
    });

    loadedEligible = eligible;
    if (destVolumeSelect) {
      clearEl(destVolumeSelect);
      if (eligible.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "No eligible volumes on this cluster";
        destVolumeSelect.appendChild(opt);
        destVolumeSelect.disabled = true;
      } else {
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "Select a volume";
        placeholder.selected = true;
        destVolumeSelect.appendChild(placeholder);
        eligible.forEach((v) => {
          const opt = document.createElement("option");
          opt.value = v.id;
          const sizeLabel = v.size !== null ? formatGib(v.size) : "size unknown";
          opt.textContent = `${v.name} (${sizeLabel})`;
          destVolumeSelect.appendChild(opt);
        });
        destVolumeSelect.disabled = false;
      }
    }

    if (hiddenVolumesNote) {
      if (hidden.length > 0) {
        const shown = hidden.slice(0, 3).join("; ");
        const extra = hidden.length > 3 ? `; and ${hidden.length - 3} more` : "";
        const noun = hidden.length === 1 ? "volume" : "volumes";
        hiddenVolumesNote.textContent = `${hidden.length} ${noun} hidden: ${shown}${extra}.`;
        hiddenVolumesNote.hidden = false;
      } else {
        hiddenVolumesNote.hidden = true;
        hiddenVolumesNote.textContent = "";
      }
    }

    if (unknownSizeNote) {
      if (selectedSourceSize === null) {
        unknownSizeNote.textContent = "Source backup size is unknown, so destination volume sizes could not be checked. Confirm capacity in OpenStack.";
        unknownSizeNote.hidden = false;
      } else {
        unknownSizeNote.hidden = true;
        unknownSizeNote.textContent = "";
      }
    }

    const selected = eligible.find((volume) => volume.id === selectedVolumeId);
    if (selected && destVolumeSelect) destVolumeSelect.value = selected.id;
    renderOverwriteBox(selected || null);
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
    const clusterName = selectedClusterName();

    if (existingError) {
      existingError.hidden = true;
      clearEl(existingError);
    }
    if (existingPicker) existingPicker.hidden = true;
    if (overwriteBox) overwriteBox.hidden = true;
    if (existingStatus) {
      existingStatus.textContent = `Loading volumes from ${clusterName}...`;
      existingStatus.hidden = false;
    }
    if (submitBtn) {
      submitBtn.className = "btn btn-danger btn-submit";
      submitBtn.textContent = "Loading volumes...";
      submitBtn.disabled = true;
    }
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

  function updateSelectedRow(btn) {
    document.querySelectorAll(".restore-table tbody tr").forEach((tr) => tr.classList.remove("sel"));
    document.querySelectorAll(".select-recovery-btn").forEach((b) => {
      b.setAttribute("aria-pressed", "false");
      b.textContent = "Restore";
    });
    const row = btn.closest("tr");
    if (row) row.classList.add("sel");
    btn.setAttribute("aria-pressed", "true");
    btn.textContent = "Selected";

    if (!row) return;
    form.action = row.dataset.restoreUrl || form.action;
    selectedSourceSize = parsePositiveInt(row.dataset.sourceSize);
    form.dataset.sourceSize = selectedSourceSize !== null ? String(selectedSourceSize) : "";

    if (planVolName) planVolName.textContent = row.dataset.volumeName || "";
    if (planVolMeta) {
      const sizePart = selectedSourceSize !== null ? ` · ${formatGib(selectedSourceSize)}` : " · Source size unknown";
      planVolMeta.textContent = `From ${row.dataset.clusterName || "unknown cluster"}, backed up ${row.dataset.backedUp || ""}${sizePart}`;
    }
    if (planUnverifiedNote) {
      planUnverifiedNote.hidden = row.dataset.liveStatus !== "not_checked";
    }

    if (row.dataset.taskId && window.history && typeof window.history.replaceState === "function") {
      const url = new URL(window.location.href);
      url.searchParams.set("tab", "restore");
      url.searchParams.set("select", row.dataset.taskId);
      window.history.replaceState(null, "", url.toString());
    }

    if (!singleCluster && destClusterSelect) {
      destClusterSelect.value = "";
    }
    resetToNewVolume();
    if (destClusterSelect) destClusterSelect.focus();
  }

  document.querySelectorAll(".select-recovery-btn").forEach((btn) => {
    btn.addEventListener("click", (event) => {
      if (document.getElementById("plan-confirm-retry")) return;
      event.preventDefault();
      updateSelectedRow(btn);
    });
  });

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
        ? loadedEligible.find((v) => v.id === destVolumeSelect.value) || null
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
