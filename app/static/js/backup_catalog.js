// Cross-cluster Backup Catalog interactions:
// - Debounced search input (280ms)
// - Separate page_ids and open panel_id tracking (with explicit deferral note at 100-item cap)
// - Explicit deletion_status (including null withdrawal) with non-sticky restore
// - Partial failure warning banner with Check again
// - Visibility pause + AbortController + monotonic mutationEpoch/pollSeq race protection
// - Smooth detail drawer navigation preserving live status, hidden detail input sync, and focus return
// - Copy ID with visible success confirmation and manual-select error fallback
// - Accessible Delete Backup modal (native <dialog>) with per-request isolation, strict response
//   validation, client outcome tracking, and exact UUID confirmation
(function () {
  const liveBar = document.getElementById("catalog-live-bar");
  const liveDot = document.getElementById("catalog-live-dot");
  const liveText = document.getElementById("catalog-live-text");
  const refreshBtn = document.getElementById("catalog-refresh-btn");
  const actionBannerHost = document.getElementById("catalog-action-banner");
  const bannerHost = document.getElementById("catalog-partial-banner");
  const filterForm = document.getElementById("catalog-filter-form");
  const searchInput = document.getElementById("catalog-q");
  const layoutEl = document.getElementById("catalog-layout");
  const detailHost = document.getElementById("catalog-detail-host");

  // Delete Backup modal elements (present for admin users only)
  const deleteDialog = document.getElementById("catalog-delete-dialog");
  const deleteTitle = document.getElementById("delete-dialog-title");
  const deleteSub = document.getElementById("delete-dialog-sub");
  const deleteBanner = document.getElementById("delete-dialog-banner");
  const deleteGuardSection = document.getElementById("delete-guard-section");
  const deleteGuardList = document.getElementById("delete-guard-list");
  const deleteForm = document.getElementById("delete-backup-form");
  const deleteConfirmField = document.getElementById("delete-confirm-field");
  const deleteConfirmTarget = document.getElementById("delete-confirm-target");
  const deleteConfirmInput = document.getElementById("delete-confirm-input");
  const deleteConfirmSubmit = document.getElementById("delete-confirm-submit");

  const REFRESH_INTERVAL_MS = 30000;
  const FAST_REFRESH_INTERVAL_MS = 5000;
  const DEBOUNCE_MS = 280;
  const LIVE_STATUS_CAP = 100;
  const UNKNOWN_OUTCOME_HOLD_MS = 30000;
  const RECOGNIZED_ERROR_STATUSES = new Set([400, 403, 409, 503]);

  const DELETE_REASON_COPY = {
    invalid_backup_id: "The backup ID is not a valid UUID.",
    invalid_cluster_id: "The cluster ID is invalid.",
    invalid_json: "The delete request payload could not be read.",
    invalid_csrf: "Security verification failed. Reload the page and try again.",
    session_expired: "Your session has expired. Sign in again to continue.",
    admin_required: "Only administrators can delete OpenStack Cinder backups.",
    confirmation_mismatch: "The typed backup ID does not match the target backup ID.",
    locking_unavailable: "Safety locking is unavailable right now, so deletion is disabled.",
    cluster_busy: "Another operation or unverified task is active on this cluster. Wait for it to finish.",
    backup_not_recorded: "This backup is not recorded in the Ops-DRAS catalog.",
    backup_not_verified: "Only verified succeeded backups can be deleted.",
    volume_unknown: "The source volume for this backup could not be confirmed.",
    restore_in_progress: "An active or unverified restore task uses this backup.",
    deletion_pending: "Another backup deletion is still pending verification on this cluster.",
    policy_protected: "This volume is protected by an active backup schedule or retention policy.",
    retention_protected: "This backup is managed by an automatic retention deletion.",
    last_copy: "Cannot delete the last remaining backup copy for this volume.",
    dependent_backup: "Cannot delete while dependent incremental backups or child tasks exist. Remove or delete them first.",
    cluster_not_found: "The OpenStack cluster configuration could not be found.",
    live_backup_not_safe: "OpenStack Cinder reported this backup is not available or has dependent backups.",
    live_status_unknown: "OpenStack Cinder status could not be checked, so deletion was stopped for safety.",
    remote_rejected: "OpenStack Cinder rejected the deletion request.",
    result_unknown: "Deletion requested: result unverified / pending in OpenStack Cinder. Do not assume deleted until verified.",
    verified_absent: "Backup deleted and confirmed missing in OpenStack Cinder.",
  };

  let activeController = null;
  let detailController = null;
  let refreshTimer = null;
  let debounceTimer = null;
  let stopped = false;
  let lastPayload = null;
  let lastTriggerEl = null;
  let lastDetailTaskId = null;
  let lastDeleteTriggerEl = null;

  // Monotonic guards for concurrent live-status polling and delete mutations
  let mutationEpoch = 0;
  let pollSeq = 0;
  let latestAppliedPollSeq = 0;
  let deferredRowCount = 0;
  const protectedStateByTaskId = new Map(); // taskId -> { epoch, entry }

  // Per-request isolation for Delete Backup modal
  let deleteRequestSeq = 0;
  let activeDeleteToken = 0;
  let activeDeleteMeta = null;
  let activeDeleteHardBlocked = false;
  let activeDeleteSubmitting = false;
  const inFlightDeletes = new Map(); // deleteKey -> requestToken
  const clientOutcomeMap = new Map(); // deleteKey -> { tone, title, detail, status, outcomeEpoch, taskId, holdUntil }
  const bannerMessages = new Map(); // bannerKey -> { tone, message, detailText, keepOnOtherUpdates }

  // Separate tracking of page row IDs and currently open detail panel ID
  const pageIds = liveBar
    ? (liveBar.dataset.pageIds !== undefined ? liveBar.dataset.pageIds : liveBar.dataset.liveIds || "")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean)
    : [];
  let panelId = liveBar ? (liveBar.dataset.panelId || "").trim() : "";

  function deleteKey(meta) {
    if (!meta) return "";
    return `${meta.cluster_id}:${meta.backup_id || meta.task_id}`;
  }

  function isDialogOpen() {
    if (!deleteDialog) return false;
    return Boolean(deleteDialog.open || deleteDialog.hasAttribute("open"));
  }

  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) return meta.content;
    const input = deleteForm ? deleteForm.querySelector('input[name="csrf_token"]') : null;
    return input ? input.value : "";
  }

  function focusElementSafe(el) {
    if (!el || typeof el.focus !== "function") return;
    try {
      el.focus({ preventScroll: false });
    } catch (_err) {
      try {
        el.focus();
      } catch (_ignored) {
        // Ignore non-focusable stubs.
      }
    }
  }

  function makeStatusPill(label, tone) {
    const span = document.createElement("span");
    const clsMap = {
      ok: "ok",
      wait: "wait",
      bad: "bad-t",
      info: "info-t",
      muted: "off",
    };
    span.className = `st ${clsMap[tone] || "off"} st-pill`;
    span.textContent = label;
    return span;
  }

  function statusToneFor(liveStatus) {
    if (liveStatus === "available") return "ok";
    if (liveStatus === "not_checked" || liveStatus === "deleting") return "wait";
    if (liveStatus === "error" || liveStatus === "error_deleting" || liveStatus === "not_found") return "bad";
    if (liveStatus === "creating" || liveStatus === "restoring") return "info";
    return "muted";
  }

  function hasExplicitDeletionMarker(entry) {
    return Boolean(entry && typeof entry.deletion_status === "string" && entry.deletion_status.trim() !== "");
  }

  function deletionLabelFor(state, origin, detail) {
    const isManual = origin === "manual";
    if (state === "deleted") return isManual ? "Deleted manually" : "Deleted by retention";
    if (state === "deleting" || state === "attempted") {
      return isManual ? "Pending manual deletion" : "Deletion attempted";
    }
    if (state === "pending_delete") {
      if (isManual) return "Pending manual deletion";
      return detail ? "Pending retention delete" : "Pending deletion";
    }
    return "";
  }

  function deletionToneFor(state) {
    if (state === "deleted") return "muted";
    return "wait";
  }

  function renderActionBanner(shouldFocus) {
    if (!actionBannerHost) return;
    if (bannerMessages.size === 0) {
      actionBannerHost.hidden = true;
      actionBannerHost.replaceChildren();
      return;
    }

    let overallTone = "ok";
    bannerMessages.forEach((entry) => {
      if (entry.tone === "warn") {
        overallTone = "warn";
      } else if (entry.tone === "blocked" && overallTone !== "warn") {
        overallTone = "blocked";
      }
    });

    actionBannerHost.replaceChildren();
    actionBannerHost.className = `catalog-action-banner is-${overallTone}`;
    actionBannerHost.setAttribute("role", overallTone === "ok" ? "status" : "alert");
    actionBannerHost.setAttribute("aria-live", overallTone === "ok" ? "polite" : "assertive");

    bannerMessages.forEach((entry, key) => {
      const row = document.createElement("div");
      row.className = "catalog-action-banner-row";
      row.setAttribute("data-banner-key", key);
      const p = document.createElement("p");
      const strong = document.createElement("strong");
      strong.textContent = entry.message;
      p.appendChild(strong);
      if (entry.detailText) {
        p.appendChild(document.createTextNode(` ${entry.detailText}`));
      }
      const dismiss = document.createElement("button");
      dismiss.type = "button";
      dismiss.className = "btn btn-secondary btn-xs";
      dismiss.textContent = "Dismiss";
      dismiss.addEventListener("click", () => {
        bannerMessages.delete(key);
        renderActionBanner(false);
      });
      row.appendChild(p);
      row.appendChild(dismiss);
      actionBannerHost.appendChild(row);
    });

    actionBannerHost.hidden = false;
    if (shouldFocus) {
      focusElementSafe(actionBannerHost);
    }
  }

  function showActionBanner(tone, message, detailText, shouldFocus, key) {
    if (!actionBannerHost) return;
    const bannerKey = key || "__general__";
    const keepOnOtherUpdates = tone === "warn";
    // Preserve active uncertain warning banners for other backups.
    bannerMessages.forEach((existing, existingKey) => {
      if (existingKey !== bannerKey && !existing.keepOnOtherUpdates) {
        bannerMessages.delete(existingKey);
      }
    });
    bannerMessages.set(bannerKey, { tone, message, detailText, keepOnOtherUpdates });
    renderActionBanner(shouldFocus);
  }

  function setDetailRestoreLinkVisible(panel, taskId, visible) {
    if (!panel) return;
    const actionsWrap = panel.querySelector(`[data-detail-actions="${CSS.escape(String(taskId))}"]`);
    if (!actionsWrap) return;
    const existing = actionsWrap.querySelector(`[data-detail-restore-link="${CSS.escape(String(taskId))}"]`);
    if (!visible) {
      if (existing) existing.remove();
      return;
    }
    if (existing) return;
    const href = (panel.dataset.restoreHref || "").trim();
    if (!href) return;
    const link = document.createElement("a");
    link.className = "btn btn-primary";
    link.setAttribute("data-detail-restore-link", String(taskId));
    link.href = href;
    link.textContent = "Restore backup";
    actionsWrap.insertBefore(link, actionsWrap.firstChild);
  }

  function syncDangerBoxForDeletion(panel, deletionState, deletionOrigin) {
    if (!panel) return;
    const box = panel.querySelector("#catalog-danger-box");
    const copyEl = panel.querySelector("#catalog-danger-copy");
    const openBtn = panel.querySelector("[data-delete-open]");
    const meta = readDeleteMeta(panel);

    if (deletionState === "deleted") {
      if (box) box.remove();
      return;
    }
    if (deletionState === "pending_delete" || deletionState === "deleting" || deletionState === "attempted") {
      if (openBtn) openBtn.disabled = true;
      if (copyEl) {
        copyEl.textContent =
          deletionOrigin === "manual"
            ? "Manual deletion is pending verification in OpenStack Cinder. Do not assume deleted until verified."
            : "A retention deletion is active for this backup.";
      }
      return;
    }
    // Marker withdrawn (explicit null): restore Delete Backup eligibility for admins with verified UUID backups.
    if (openBtn && meta && meta.is_admin && meta.has_valid_uuid && meta.backup_is_verified) {
      openBtn.disabled = false;
      if (copyEl) {
        copyEl.textContent =
          "Permanently deletes this backup in OpenStack Cinder after safety checks and exact UUID confirmation.";
      }
    }
  }

  function syncDeleteMetaState(panel, deletionState, deletionOrigin) {
    const scriptEl = panel ? panel.querySelector("#catalog-delete-meta") : null;
    if (!scriptEl) return;
    try {
      const meta = JSON.parse(scriptEl.textContent || "{}");
      meta.retention_state = deletionState || "";
      meta.retention_origin = deletionOrigin || "";
      scriptEl.textContent = JSON.stringify(meta);
    } catch (_err) {
      // Ignore malformed metadata JSON.
    }
  }

  function applyLiveEntryToRow(taskId, entry) {
    const row = document.querySelector(`.catalog-row[data-task-id="${CSS.escape(taskId)}"]`);
    const hasMarker = hasExplicitDeletionMarker(entry);
    const statusSlot = document.querySelector(`[data-status-slot="${CSS.escape(taskId)}"]`);
    const sizeSlot = document.querySelector(`[data-size-slot="${CSS.escape(taskId)}"]`);

    if (hasMarker) {
      const state = entry.deletion_status;
      const origin = entry.deletion_origin || "retention";
      const label = entry.live_label || deletionLabelFor(state, origin, false) || "Deletion pending";
      const tone = deletionToneFor(state);
      if (row) {
        row.dataset.deletionState = state;
        row.dataset.deletionOrigin = origin;
        row.dataset.liveStatus = entry.live_status || state;
      }
      if (statusSlot) {
        statusSlot.replaceChildren(makeStatusPill(label, tone));
        statusSlot.title = entry.note || label;
      }
      if (sizeSlot) sizeSlot.textContent = "—";
      if (state === "deleted") {
        removeIdFromLiveTracking(taskId);
      }
      return;
    }

    // No recorded DB deletion marker (including explicit deletion_status: null after withdrawal).
    if (row && (row.dataset.deletionState || "").trim() !== "") {
      row.dataset.deletionState = "";
      row.dataset.deletionOrigin = "";
    }
    if (statusSlot) {
      statusSlot.replaceChildren(makeStatusPill(entry.live_label || entry.live_status, statusToneFor(entry.live_status)));
      if (entry.note) {
        statusSlot.title = entry.note;
      } else if (entry.checked_at_utc) {
        statusSlot.title = `Checked ${entry.checked_at_utc}`;
      }
    }
    if (sizeSlot) {
      sizeSlot.textContent = typeof entry.size_gib === "number" ? `${entry.size_gib} GiB` : "—";
    }
    if (row) {
      row.dataset.liveStatus = entry.live_status || "";
    }
  }

  function applyLiveEntryToDetail(taskId, entry) {
    const panel = document.getElementById("catalog-detail-panel");
    const matchesPanel = panel && String(panel.dataset.detailTaskId) === String(taskId);
    if (!matchesPanel) return;

    const hasMarker = hasExplicitDeletionMarker(entry);
    const liveSlot = panel.querySelector(`[data-detail-live-slot="${CSS.escape(taskId)}"]`);
    const sizeSlot = panel.querySelector(`[data-detail-size-slot="${CSS.escape(taskId)}"]`);
    const checkedSlot = panel.querySelector(`[data-detail-checked-slot="${CSS.escape(taskId)}"]`);
    const retentionSlot = panel.querySelector(`[data-detail-retention-slot="${CSS.escape(taskId)}"]`);

    if (hasMarker) {
      const state = entry.deletion_status;
      const origin = entry.deletion_origin || "retention";
      const label = entry.live_label || deletionLabelFor(state, origin, false) || "Deletion pending";
      const detailLabel = deletionLabelFor(state, origin, true) || label;
      const tone = deletionToneFor(state);
      panel.dataset.deletionState = state;
      panel.dataset.deletionOrigin = origin;
      panel.dataset.liveEligible = state === "deleted" ? "0" : "1";
      setDetailRestoreLinkVisible(panel, taskId, false);
      syncDangerBoxForDeletion(panel, state, origin);
      syncDeleteMetaState(panel, state, origin);
      if (state === "deleted" && String(panelId) === String(taskId)) {
        panelId = "";
        if (liveBar) liveBar.dataset.panelId = "";
      }
      if (liveSlot) liveSlot.replaceChildren(makeStatusPill(label, tone));
      if (sizeSlot) sizeSlot.textContent = "—";
      if (retentionSlot) retentionSlot.textContent = detailLabel;
      if (checkedSlot) {
        const checkedNote = entry.checked_at_utc ? ` (checked ${entry.checked_at_utc})` : "";
        checkedSlot.textContent = `${entry.note || label}${checkedNote}`;
      }
      return;
    }

    // No recorded DB deletion marker: if previously marked, withdraw cleanly and restore Restore/Delete UI.
    if ((panel.dataset.deletionState || "").trim() !== "") {
      panel.dataset.deletionState = "";
      panel.dataset.deletionOrigin = "";
      panel.dataset.liveEligible = "1";
      setDetailRestoreLinkVisible(panel, taskId, true);
      syncDangerBoxForDeletion(panel, "", "");
      syncDeleteMetaState(panel, "", "");
      if (retentionSlot) {
        retentionSlot.textContent = retentionSlot.dataset.baseRetentionLabel || "Manual / unprotected";
      }
    }
    if (liveSlot) {
      liveSlot.replaceChildren(makeStatusPill(entry.live_label || entry.live_status, statusToneFor(entry.live_status)));
    }
    if (sizeSlot) {
      sizeSlot.textContent = typeof entry.size_gib === "number" ? `${entry.size_gib} GiB` : "—";
    }
    if (checkedSlot) {
      const checkedNote = entry.checked_at_utc ? ` (checked ${entry.checked_at_utc})` : "";
      if (entry.live_status === "not_checked") {
        checkedSlot.textContent = `${entry.note || entry.live_label || "Not checked"}${checkedNote}`;
      } else {
        checkedSlot.textContent = `${entry.live_label || entry.live_status}${checkedNote}`;
      }
    }
  }

  function removeIdFromLiveTracking(taskId) {
    const strId = String(taskId);
    const idx = pageIds.indexOf(strId);
    if (idx !== -1) pageIds.splice(idx, 1);
    if (panelId === strId) panelId = "";
    if (liveBar) {
      liveBar.dataset.pageIds = pageIds.join(",");
      liveBar.dataset.panelId = panelId;
    }
    syncRefreshButtonState();
  }

  function recordProtectedEntry(taskId, entry) {
    mutationEpoch += 1;
    const strId = String(taskId);
    protectedStateByTaskId.set(strId, { epoch: mutationEpoch, entry });
    if (!lastPayload || typeof lastPayload !== "object") {
      lastPayload = { statuses: {} };
    }
    if (!lastPayload.statuses || typeof lastPayload.statuses !== "object") {
      lastPayload.statuses = {};
    }
    lastPayload.statuses[strId] = entry;
    if (activeController) {
      activeController.abort();
      activeController = null;
      syncRefreshButtonState();
    }
    return mutationEpoch;
  }

  function revertToRecordedStatus() {
    const preserved = {};
    protectedStateByTaskId.forEach((val, tid) => {
      preserved[tid] = val.entry;
    });
    lastPayload = Object.keys(preserved).length ? { statuses: preserved } : null;

    document.querySelectorAll(".catalog-row[data-task-id]").forEach((row) => {
      const taskId = row.dataset.taskId;
      if (protectedStateByTaskId.has(String(taskId))) return;
      if ((row.dataset.deletionState || "").trim() !== "") return;
      const recordedLabel = row.dataset.recordedLabel || "Recorded";
      const recordedTone = row.dataset.recordedTone || "muted";
      const statusSlot = document.querySelector(`[data-status-slot="${CSS.escape(taskId)}"]`);
      if (statusSlot) {
        statusSlot.replaceChildren(makeStatusPill(recordedLabel, recordedTone));
        statusSlot.title = "Showing database-recorded status";
      }
      const sizeSlot = document.querySelector(`[data-size-slot="${CSS.escape(taskId)}"]`);
      if (sizeSlot) sizeSlot.textContent = "—";
      row.dataset.liveStatus = "";
    });
    const panel = document.getElementById("catalog-detail-panel");
    if (
      panel &&
      !protectedStateByTaskId.has(String(panel.dataset.detailTaskId)) &&
      (panel.dataset.deletionState || "").trim() === ""
    ) {
      const taskId = panel.dataset.detailTaskId;
      const recordedLabel = panel.dataset.recordedLabel || "Recorded (DB)";
      const recordedTone = panel.dataset.recordedTone || "muted";
      const liveSlot = panel.querySelector(`[data-detail-live-slot="${CSS.escape(taskId)}"]`);
      if (liveSlot) liveSlot.replaceChildren(makeStatusPill(recordedLabel, recordedTone));
      const sizeSlot = panel.querySelector(`[data-detail-size-slot="${CSS.escape(taskId)}"]`);
      if (sizeSlot) sizeSlot.textContent = "—";
      const checkedSlot = panel.querySelector(`[data-detail-checked-slot="${CSS.escape(taskId)}"]`);
      if (checkedSlot) checkedSlot.textContent = "Database-recorded status (live check unavailable)";
    }
    if (liveDot) {
      liveDot.classList.remove("is-loading", "is-ok");
      liveDot.classList.add("is-warn");
    }
    if (liveText) {
      liveText.textContent = "Showing database-recorded status";
    }
  }

  function renderBanner(payload) {
    if (!bannerHost) return;
    const errors = Array.isArray(payload.cluster_errors) ? payload.cluster_errors : [];
    if (!errors.length) {
      bannerHost.hidden = true;
      bannerHost.replaceChildren();
      return;
    }

    bannerHost.replaceChildren();
    const textWrap = document.createElement("div");
    textWrap.className = "catalog-partial-body";

    const headline = document.createElement("p");
    const names = errors.map((e) => e.cluster_name || "Unknown cluster").join(", ");
    const affected = errors.reduce((sum, e) => sum + (Number(e.count) || 0), 0);
    const strong = document.createElement("strong");
    strong.textContent = `Partial live status: ${names} could not be checked.`;
    headline.appendChild(strong);
    headline.appendChild(
      document.createTextNode(
        ` ${affected} backup${affected === 1 ? " is" : "s are"} marked Not checked instead of Available or Failed.`
      )
    );
    textWrap.appendChild(headline);

    const detailList = document.createElement("ul");
    detailList.className = "catalog-partial-list small";
    errors.forEach((err) => {
      const li = document.createElement("li");
      li.textContent = `${err.error} (${err.count} backup${err.count === 1 ? "" : "s"})`;
      detailList.appendChild(li);
    });
    textWrap.appendChild(detailList);

    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn btn-secondary btn-xs";
    retryBtn.textContent = "Check again";
    retryBtn.addEventListener("click", () => fetchLiveStatus(true));

    bannerHost.appendChild(textWrap);
    bannerHost.appendChild(retryBtn);
    bannerHost.hidden = false;
  }

  function renderInlineError(message, showSignIn) {
    if (!bannerHost) return;
    bannerHost.replaceChildren();
    const body = document.createElement("div");
    body.className = "catalog-partial-body";
    const p = document.createElement("p");
    p.textContent = message;
    body.appendChild(p);
    bannerHost.appendChild(body);
    if (showSignIn) {
      const link = document.createElement("a");
      link.className = "btn btn-secondary btn-xs";
      link.href = "/login";
      link.textContent = "Sign in";
      bannerHost.appendChild(link);
    }
    bannerHost.hidden = false;
  }

  function reconcileClientOutcomes(statuses, reqPollEpoch) {
    const nowMs = Date.now();
    clientOutcomeMap.forEach((outcome, key) => {
      if (reqPollEpoch < outcome.outcomeEpoch) return;
      const entry = statuses[String(outcome.taskId)];
      if (!entry) return;
      if (hasExplicitDeletionMarker(entry)) {
        // Server recorded a deletion marker; transition immediately to the marker state.
        clientOutcomeMap.delete(key);
        return;
      }
      if (entry.live_status === "not_checked") return;
      if (outcome.status === "deleted") {
        // Keep deleted protection until server explicitly reports a different final state on a later epoch.
        if (reqPollEpoch <= outcome.outcomeEpoch) return;
      }
      if (outcome.status === "unknown" && nowMs < (outcome.holdUntil || 0)) {
        // Hold network/5xx/unknown warnings briefly so an immediate available poll does not erase them.
        return;
      }
      clientOutcomeMap.delete(key);
    });
  }

  function applyLivePayload(payload, reqPollSeq, reqPollEpoch) {
    if (reqPollSeq < latestAppliedPollSeq) return;
    latestAppliedPollSeq = reqPollSeq;

    const incomingStatuses = payload.statuses || {};
    const mergedStatuses = {};

    Object.entries(incomingStatuses).forEach(([taskId, entry]) => {
      const strId = String(taskId);
      const prot = protectedStateByTaskId.get(strId);
      if (prot && reqPollEpoch < prot.epoch) {
        // Poll started before a newer delete mutation: never revert this row.
        mergedStatuses[strId] = prot.entry;
        return;
      }
      if (prot && reqPollEpoch >= prot.epoch) {
        const authoritative = hasExplicitDeletionMarker(entry) || entry.live_status !== "not_checked";
        if (!authoritative) {
          mergedStatuses[strId] = prot.entry;
          return;
        }
        protectedStateByTaskId.delete(strId);
      }
      mergedStatuses[strId] = entry;
      applyLiveEntryToRow(strId, entry);
      applyLiveEntryToDetail(strId, entry);
    });

    // Preserve any protected entries missing from this response.
    protectedStateByTaskId.forEach((prot, strId) => {
      if (!Object.prototype.hasOwnProperty.call(mergedStatuses, strId)) {
        mergedStatuses[strId] = prot.entry;
      }
    });

    reconcileClientOutcomes(mergedStatuses, reqPollEpoch);
    lastPayload = { ...payload, statuses: mergedStatuses };

    const totalClusters = Number(payload.total_clusters) || 0;
    const responded = Number(payload.responded_clusters) || 0;
    const hasErrors = Array.isArray(payload.cluster_errors) && payload.cluster_errors.length > 0;

    if (liveDot) {
      liveDot.classList.remove("is-loading", "is-ok", "is-warn");
      liveDot.classList.add(hasErrors ? "is-warn" : totalClusters > 0 ? "is-ok" : "is-loading");
    }
    if (liveText) {
      const deferNote =
        deferredRowCount > 0
          ? ` · ${deferredRowCount} row${deferredRowCount === 1 ? "" : "s"} deferred (100-item check limit)`
          : "";
      liveText.textContent =
        totalClusters > 0
          ? `Live Cinder status checked ${payload.freshness_utc || ""} · ${responded} of ${totalClusters} cluster${totalClusters === 1 ? "" : "s"} responded${deferNote}`
          : "Showing database-recorded status";
    }
    renderBanner(payload);
  }

  function getLiveIds() {
    deferredRowCount = 0;
    if (!liveBar) return "";
    const combined = pageIds.slice(0, LIVE_STATUS_CAP);
    const seen = new Set(combined);
    const panel = document.getElementById("catalog-detail-panel");
    const openPanelId =
      panel && panel.dataset.liveEligible === "1"
        ? (panel.dataset.detailTaskId || "").trim()
        : "";
    if (openPanelId) {
      panelId = openPanelId;
    } else if (!panel) {
      panelId = "";
    }
    if (panelId && !seen.has(panelId)) {
      if (combined.length >= LIVE_STATUS_CAP) {
        combined.pop();
        deferredRowCount = 1;
      }
      combined.push(panelId);
      seen.add(panelId);
    }
    return combined.slice(0, LIVE_STATUS_CAP).join(",");
  }

  function syncRefreshButtonState() {
    if (!refreshBtn) return;
    if (!activeController) {
      refreshBtn.textContent = "Refresh status";
      refreshBtn.disabled = !getLiveIds();
    }
  }

  function hasActiveCinderDeletion() {
    if (!lastPayload || !lastPayload.statuses || typeof lastPayload.statuses !== "object") return false;
    return Object.values(lastPayload.statuses).some(
      (entry) => entry && entry.live_status === "deleting" && !hasExplicitDeletionMarker(entry)
    );
  }

  function scheduleRefresh() {
    window.clearTimeout(refreshTimer);
    if (stopped || document.hidden || !liveBar) return;
    if (!getLiveIds()) return;
    const delay = hasActiveCinderDeletion() ? FAST_REFRESH_INTERVAL_MS : REFRESH_INTERVAL_MS;
    refreshTimer = window.setTimeout(() => fetchLiveStatus(false), delay);
  }

  async function fetchLiveStatus(fresh) {
    if (stopped || !liveBar) return;
    const ids = getLiveIds();
    if (!ids) {
      if (refreshBtn) {
        refreshBtn.textContent = "Refresh status";
        refreshBtn.disabled = true;
      }
      if (liveDot) {
        liveDot.classList.remove("is-loading", "is-ok", "is-warn");
      }
      if (liveText) {
        liveText.textContent = "Showing database-recorded status";
      }
      return;
    }
    if (document.hidden && !fresh) return;

    if (activeController) {
      activeController.abort();
    }
    const reqController = new AbortController();
    const reqPollSeq = ++pollSeq;
    const reqPollEpoch = mutationEpoch;
    activeController = reqController;

    if (refreshBtn) {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "Checking…";
    }
    if (liveDot) {
      liveDot.classList.remove("is-ok", "is-warn");
      liveDot.classList.add("is-loading");
    }

    try {
      const qs = new URLSearchParams({ ids });
      if (fresh) qs.set("fresh", "1");
      const resp = await fetch(`/api/backups/live-status?${qs.toString()}`, {
        signal: reqController.signal,
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (activeController !== reqController) return;

      if (resp.status === 401) {
        stopped = true;
        revertToRecordedStatus();
        renderInlineError("Your session has expired. Showing database-recorded status; live updates paused.", true);
        if (liveText) liveText.textContent = "Session expired, live updates paused";
        return;
      }
      if (!resp.ok) {
        revertToRecordedStatus();
        const extra = resp.status === 429 ? " Live checks are busy; try again shortly." : "";
        renderInlineError(`Could not refresh live Cinder status (HTTP ${resp.status}). Showing database-recorded status.${extra}`, false);
        return;
      }
      const payload = await resp.json();
      if (activeController !== reqController) return;
      applyLivePayload(payload, reqPollSeq, reqPollEpoch);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      revertToRecordedStatus();
      renderInlineError("Could not reach the live status service. Showing database-recorded status.", false);
    } finally {
      if (activeController === reqController) {
        activeController = null;
        if (refreshBtn) {
          refreshBtn.disabled = !getLiveIds();
          refreshBtn.textContent = "Refresh status";
        }
        scheduleRefresh();
      }
    }
  }

  function syncHiddenDetailInput(taskId) {
    if (!filterForm) return;
    const existing = filterForm.querySelectorAll('input[name="detail"]');
    if (!taskId) {
      existing.forEach((el) => el.remove());
      return;
    }
    if (existing.length > 0) {
      existing[0].value = String(taskId);
      for (let i = 1; i < existing.length; i += 1) existing[i].remove();
      return;
    }
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = "detail";
    input.id = "catalog-filter-detail";
    input.value = String(taskId);
    filterForm.insertBefore(input, filterForm.firstChild);
  }

  function selectCodeFallback(targetId) {
    if (!targetId || !window.getSelection) return;
    const el = document.getElementById(targetId);
    if (!el) return;
    const range = document.createRange();
    range.selectNodeContents(el);
    const sel = window.getSelection();
    if (sel) {
      sel.removeAllRanges();
      sel.addRange(range);
    }
  }

  function setCopyFeedback(btn, message, isError) {
    const statusId = btn.dataset.copyStatus;
    const statusEl = statusId ? document.getElementById(statusId) : null;
    if (!statusEl) return;
    statusEl.hidden = false;
    statusEl.textContent = message;
    statusEl.classList.toggle("is-error", Boolean(isError));
    statusEl.classList.toggle("is-ok", !isError);
  }

  // ===== Delete Backup Modal =====
  function readDeleteMeta(panel) {
    const scriptEl = panel ? panel.querySelector("#catalog-delete-meta") : null;
    if (!scriptEl) return null;
    try {
      return JSON.parse(scriptEl.textContent || "null");
    } catch (_err) {
      return null;
    }
  }

  function setDeleteBanner(tone, titleText, bodyText, extraNode) {
    if (!deleteBanner) return;
    deleteBanner.replaceChildren();
    deleteBanner.className = `delete-dialog-banner is-${tone}`;
    deleteBanner.setAttribute("role", tone === "info" || tone === "ok" ? "status" : "alert");
    deleteBanner.setAttribute("aria-live", tone === "info" || tone === "ok" ? "polite" : "assertive");
    const p = document.createElement("p");
    if (titleText) {
      const strong = document.createElement("strong");
      strong.textContent = titleText;
      p.appendChild(strong);
      if (bodyText) p.appendChild(document.createTextNode(` ${bodyText}`));
    } else if (bodyText) {
      p.textContent = bodyText;
    }
    deleteBanner.appendChild(p);
    if (extraNode) deleteBanner.appendChild(extraNode);
  }

  function renderGuardItem(label, detail, state) {
    // state: "pass" | "warn" | "blocked"
    const li = document.createElement("li");
    li.className = `delete-guard-item is-${state}`;
    const icon = document.createElement("span");
    icon.className = "delete-guard-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = state === "pass" ? "✓" : state === "warn" ? "!" : "×";

    const copy = document.createElement("div");
    copy.className = "delete-guard-copy";
    const nameEl = document.createElement("strong");
    nameEl.textContent = label;
    const detailEl = document.createElement("span");
    detailEl.className = "delete-guard-detail small";
    detailEl.textContent = detail;
    copy.appendChild(nameEl);
    copy.appendChild(detailEl);

    const badge = document.createElement("span");
    badge.className = `delete-guard-badge is-${state}`;
    badge.textContent = state === "pass" ? "Pass" : state === "warn" ? "Warning" : "Blocked";

    li.appendChild(icon);
    li.appendChild(copy);
    li.appendChild(badge);
    return li;
  }

  function buildGuards(meta, liveEntry) {
    const guards = [];
    const hardReasons = [];

    // 1. Admin permission (RBAC)
    if (meta.is_admin) {
      guards.push({
        label: "Admin permission (RBAC)",
        detail: "Signed in as an administrator. Your access is re-checked before deleting.",
        state: "pass",
      });
    } else {
      guards.push({
        label: "Admin permission (RBAC)",
        detail: "Only administrators can delete OpenStack Cinder backups.",
        state: "blocked",
      });
      hardReasons.push("Admin permission is required.");
    }

    // 2. Live OpenStack Cinder status (plus verified DB record & valid UUID)
    const liveStatus = liveEntry ? (liveEntry.live_status || "") : "";
    const checkedSuffix = liveEntry && liveEntry.checked_at_utc ? ` (checked ${liveEntry.checked_at_utc})` : "";
    if (!meta.backup_is_verified || !meta.has_valid_uuid) {
      guards.push({
        label: "Live OpenStack Cinder status",
        detail: !meta.has_valid_uuid
          ? "Backup ID is not a valid UUID."
          : "Only verified succeeded backups can be deleted.",
        state: "blocked",
      });
      hardReasons.push("Backup record is not verified or has an invalid UUID.");
    } else if (liveStatus === "available") {
      guards.push({
        label: "Live OpenStack Cinder status",
        detail: `Cinder returned status "available"${checkedSuffix}.`,
        state: "pass",
      });
    } else if (liveStatus === "deleting") {
      guards.push({
        label: "Live OpenStack Cinder status",
        detail: `Deletion in progress: Cinder reports "deleting"${checkedSuffix}. Re-checking shortly.`,
        state: "warn",
      });
      hardReasons.push("Deletion in progress in OpenStack Cinder (must be \"available\").");
    } else if (liveStatus === "error_deleting") {
      guards.push({
        label: "Live OpenStack Cinder status",
        detail: `Cinder returned "${liveStatus}"${checkedSuffix}. Verify this backup in OpenStack Cinder.`,
        state: "warn",
      });
      hardReasons.push(`Live Cinder status is "${liveStatus}" (must be "available").`);
    } else if (liveStatus === "not_found" || liveStatus === "error" || liveStatus === "creating" || liveStatus === "restoring") {
      guards.push({
        label: "Live OpenStack Cinder status",
        detail: `Cinder returned "${liveStatus}"${checkedSuffix}. Must be "available" to delete.`,
        state: "blocked",
      });
      hardReasons.push(`Live Cinder status is "${liveStatus}" (must be "available").`);
    } else {
      guards.push({
        label: "Live OpenStack Cinder status",
        detail: liveStatus === "not_checked"
          ? `Result unknown / Not checked${checkedSuffix}. Deletion is blocked if OpenStack Cinder cannot be checked.`
          : "Not checked yet. Live OpenStack Cinder status is checked before deleting.",
        state: "warn",
      });
    }

    // 3. Dependent incremental backups (including local child tasks without a backup ID
    //    and non-deleted failed/cancelled child rows that still have a backup ID)
    const childIds = Array.isArray(meta.child_ids) ? meta.child_ids.filter(Boolean) : [];
    const idlessChildren = Array.isArray(meta.idless_child_tasks) ? meta.idless_child_tasks : [];
    const blockingChildren = Array.isArray(meta.blocking_child_tasks) ? meta.blocking_child_tasks : [];
    const childCount = Math.max(Number(meta.child_count) || 0, childIds.length);
    const liveHasDeps = liveEntry ? liveEntry.has_dependent_backups : null;
    if (childCount > 0 || idlessChildren.length > 0 || blockingChildren.length > 0 || liveHasDeps === true) {
      const parts = [];
      if (childIds.length) {
        parts.push(`Dependent incrementals: ${childIds.join(", ")}. Delete child backups first.`);
      } else if (childCount > 0) {
        parts.push(`${childCount} dependent incremental task${childCount === 1 ? "" : "s"} recorded. Delete child backups first.`);
      }
      if (blockingChildren.length > 0) {
        const bList = blockingChildren
          .map((t) => `${t.backup_id} (task #${t.id}, ${t.status || "unknown"})`)
          .join(", ");
        parts.push(`Non-deleted failed or cancelled child backups still exist: ${bList}. Resolve them before deleting this parent.`);
      }
      if (idlessChildren.length > 0) {
        const taskList = idlessChildren
          .map((t) => `task #${t.id} (${t.status || "unknown"})`)
          .join(", ");
        parts.push(`Local child task${idlessChildren.length === 1 ? "" : "s"} without a backup ID: ${taskList}. Inspect or use Remove from history in Tasks first.`);
      }
      if (!parts.length && liveHasDeps === true) {
        parts.push("OpenStack Cinder reports dependent incremental backups. Delete child backups first.");
      }
      guards.push({
        label: "Dependent incremental backups",
        detail: parts.join(" "),
        state: "blocked",
      });
      hardReasons.push(
        childIds.length
          ? `Delete dependent incremental backups first: ${childIds.join(", ")}.`
          : blockingChildren.length > 0
            ? `Resolve non-deleted child backup${blockingChildren.length === 1 ? "" : "s"} first: ${blockingChildren.map((t) => t.backup_id).join(", ")}.`
            : idlessChildren.length > 0
              ? `Resolve local child backup task${idlessChildren.length === 1 ? "" : "s"} first (use Remove from history in Tasks if failed).`
              : "Dependent incremental backups exist."
      );
    } else if (liveHasDeps === null) {
      guards.push({
        label: "Dependent incremental backups",
        detail: "No local child backups recorded; live OpenStack Cinder dependency check not completed yet.",
        state: "warn",
      });
    } else {
      guards.push({
        label: "Dependent incremental backups",
        detail: "No dependent backups reported by OpenStack Cinder and zero local child tasks exist.",
        state: "pass",
      });
    }

    // 4. Active restore reference
    if (meta.has_active_restore) {
      guards.push({
        label: "Active restore reference",
        detail: "A queued, running, or unverified restore task uses this backup.",
        state: "blocked",
      });
      hardReasons.push("An active or unverified restore task uses this backup.");
    } else {
      guards.push({
        label: "Active restore reference",
        detail: "No queued, running, or unverified restore task uses this backup.",
        state: "pass",
      });
    }

    // 5. Policy / retention protection (hard-blocked)
    if (meta.is_policy_protected) {
      const polNote = meta.retention_policy_name
        ? `Protected by retention policy "${meta.retention_policy_name}".`
        : "This volume has an enabled schedule or retention policy.";
      guards.push({
        label: "Policy / retention protection",
        detail: `${polNote} Manual deletion is blocked for policy-protected volumes.`,
        state: "blocked",
      });
      hardReasons.push("This volume is protected by an active backup schedule or retention policy.");
    } else {
      guards.push({
        label: "Policy / retention protection",
        detail: "Not protected by an active schedule or retention policy.",
        state: "pass",
      });
    }

    // 6. Last remaining surviving copy (hard-blocked)
    if (meta.is_last_copy) {
      guards.push({
        label: "Surviving recovery point check",
        detail: "This is the last remaining backup copy for this volume. Manual deletion is blocked.",
        state: "blocked",
      });
      hardReasons.push("Cannot delete the last remaining backup copy for this volume.");
    } else {
      guards.push({
        label: "Surviving recovery point check",
        detail: "Other backup copies exist for this volume.",
        state: "pass",
      });
    }

    // 7. Pending / attempted deletion marker (and cluster busy)
    if (meta.retention_state) {
      const dLabel = deletionLabelFor(meta.retention_state, meta.retention_origin, true) || meta.retention_state;
      guards.push({
        label: "Pending / attempted deletion marker",
        detail: `A deletion is already recorded (${dLabel}).`,
        state: "blocked",
      });
      hardReasons.push(`Deletion already in progress (${dLabel}).`);
    } else if (meta.other_cluster_pending_deletion) {
      guards.push({
        label: "Pending / attempted deletion marker",
        detail: "Another backup deletion is pending verification on this cluster.",
        state: "blocked",
      });
      hardReasons.push("Another backup deletion is pending verification on this cluster.");
    } else if (meta.cluster_busy) {
      guards.push({
        label: "Pending / attempted deletion marker",
        detail: "No deletion is recorded on this backup, but another active or unverified task is running on this cluster.",
        state: "blocked",
      });
      hardReasons.push("Another active or unverified task is running on this cluster.");
    } else {
      guards.push({
        label: "Pending / attempted deletion marker",
        detail: "No pending deletions or active cluster tasks recorded.",
        state: "pass",
      });
    }

    return { guards, hardReasons };
  }

  function updateDeleteSubmitState() {
    if (!deleteConfirmSubmit || !deleteConfirmInput || !activeDeleteMeta) return;
    const reqKey = deleteKey(activeDeleteMeta);
    const inFlight = inFlightDeletes.has(reqKey);
    const exactMatch = deleteConfirmInput.value.trim() === String(activeDeleteMeta.backup_id || "");
    deleteConfirmSubmit.disabled = activeDeleteHardBlocked || activeDeleteSubmitting || inFlight || !exactMatch;
  }

  function setDialogResultControls(hideConfirm, hideSubmit, hideGuards) {
    if (deleteConfirmField) deleteConfirmField.hidden = hideConfirm;
    if (deleteConfirmSubmit) deleteConfirmSubmit.hidden = hideSubmit;
    if (deleteGuardSection) deleteGuardSection.hidden = hideGuards;
  }

  function openDeleteDialog(triggerEl) {
    if (!deleteDialog) return;
    const panel = document.getElementById("catalog-detail-panel");
    const meta = readDeleteMeta(panel);
    if (!meta) return;

    const reqKey = deleteKey(meta);
    lastDeleteTriggerEl = triggerEl || document.activeElement;
    activeDeleteMeta = Object.freeze({ ...meta });

    if (deleteSub) {
      const liveEntry =
        lastPayload && lastPayload.statuses ? lastPayload.statuses[String(meta.task_id)] || null : null;
      const sizeText = liveEntry && typeof liveEntry.size_gib === "number" ? `${liveEntry.size_gib} GiB` : "Size unchecked";
      deleteSub.textContent = `${meta.volume_name} · ${meta.backup_id || "No UUID"} · ${meta.cluster_name} · ${sizeText} · ${meta.origin_label}`;
    }

    if (deleteForm) {
      deleteForm.action = meta.delete_url || "";
    }
    if (deleteConfirmTarget) {
      deleteConfirmTarget.textContent = meta.backup_id || "";
    }
    if (deleteConfirmInput) {
      deleteConfirmInput.value = "";
    }

    // 1. Reopening while a delete request for this same backup is already in flight
    if (inFlightDeletes.has(reqKey)) {
      activeDeleteToken = inFlightDeletes.get(reqKey);
      activeDeleteSubmitting = true;
      activeDeleteHardBlocked = true;
      if (deleteTitle) deleteTitle.textContent = "Deletion Already in Progress";
      setDeleteBanner(
        "warn",
        "Deletion already in progress.",
        "Wait for the active request for this backup to finish before taking another action."
      );
      setDialogResultControls(true, false, true);
      if (deleteConfirmInput) deleteConfirmInput.disabled = true;
      if (deleteConfirmSubmit) {
        deleteConfirmSubmit.textContent = "Deleting…";
        deleteConfirmSubmit.disabled = true;
      }
      if (typeof deleteDialog.showModal === "function") {
        if (!deleteDialog.open) deleteDialog.showModal();
      } else {
        deleteDialog.setAttribute("open", "");
      }
      focusElementSafe(deleteTitle || deleteBanner);
      return;
    }

    activeDeleteToken = 0;
    activeDeleteSubmitting = false;

    // 2. Reopening a backup that has a recent client-side outcome awaiting live re-check
    const prevOutcome = clientOutcomeMap.get(reqKey);
    if (prevOutcome) {
      activeDeleteHardBlocked = prevOutcome.status === "deleted" || prevOutcome.status === "unverified";
      if (deleteTitle) {
        deleteTitle.textContent =
          prevOutcome.status === "deleted"
            ? "Backup Deleted"
            : prevOutcome.status === "unverified"
              ? "Deletion Pending Verification"
              : prevOutcome.status === "unknown"
                ? "Deletion Result Unknown"
                : "Delete Backup Blocked";
      }
      setDeleteBanner(prevOutcome.tone, prevOutcome.title, prevOutcome.detail);
      if (activeDeleteHardBlocked) {
        setDialogResultControls(true, true, true);
        if (deleteConfirmInput) deleteConfirmInput.disabled = true;
      } else {
        // Uncertain (5xx/network/unexpected 200) or rejected: hide stale guards, require fresh UUID typing
        setDialogResultControls(false, false, true);
        if (deleteConfirmInput) {
          deleteConfirmInput.disabled = false;
          deleteConfirmInput.value = "";
        }
        if (deleteConfirmSubmit) {
          deleteConfirmSubmit.textContent = "Delete Backup";
          deleteConfirmSubmit.disabled = true;
        }
      }
      if (typeof deleteDialog.showModal === "function") {
        if (!deleteDialog.open) deleteDialog.showModal();
      } else {
        deleteDialog.setAttribute("open", "");
      }
      focusElementSafe(deleteTitle || deleteBanner);
      return;
    }

    // 3. Fresh pre-delete checklist
    const prot = protectedStateByTaskId.get(String(meta.task_id));
    const liveEntry = prot
      ? prot.entry
      : lastPayload && lastPayload.statuses
        ? lastPayload.statuses[String(meta.task_id)] || null
        : null;
    const { guards, hardReasons } = buildGuards(meta, liveEntry);
    activeDeleteHardBlocked = hardReasons.length > 0;

    if (deleteTitle) {
      deleteTitle.textContent = activeDeleteHardBlocked
        ? "Delete Backup Blocked"
        : "Delete Backup in OpenStack Cinder";
    }
    if (deleteGuardList) {
      deleteGuardList.replaceChildren(...guards.map((g) => renderGuardItem(g.label, g.detail, g.state)));
    }
    setDialogResultControls(activeDeleteHardBlocked, activeDeleteHardBlocked, false);

    if (activeDeleteHardBlocked) {
      setDeleteBanner("blocked", "Deletion prevented by safety guard.", hardReasons[0]);
    } else if (guards.some((g) => g.state === "warn")) {
      setDeleteBanner(
        "warn",
        "Live status check incomplete.",
        "Type the exact backup ID only if you want the server to re-check OpenStack Cinder before deleting."
      );
    } else {
      setDeleteBanner(
        "info",
        "All safety checks passed.",
        "Type the exact backup ID below to confirm permanent deletion in OpenStack Cinder."
      );
    }

    if (deleteConfirmInput) {
      deleteConfirmInput.disabled = activeDeleteHardBlocked;
    }
    if (deleteConfirmSubmit) {
      deleteConfirmSubmit.textContent = "Delete Backup";
      deleteConfirmSubmit.disabled = true;
    }

    if (typeof deleteDialog.showModal === "function") {
      if (!deleteDialog.open) deleteDialog.showModal();
    } else {
      deleteDialog.setAttribute("open", "");
    }

    if (!activeDeleteHardBlocked && deleteConfirmInput) {
      focusElementSafe(deleteConfirmInput);
    } else {
      const closeBtn = deleteDialog.querySelector("[data-delete-cancel]");
      focusElementSafe(closeBtn);
    }
  }

  function closeDeleteDialog() {
    if (!deleteDialog) return;
    if (deleteDialog.open && typeof deleteDialog.close === "function") {
      deleteDialog.close();
    } else {
      deleteDialog.removeAttribute("open");
      restoreDeleteTriggerFocus();
    }
  }

  function restoreDeleteTriggerFocus() {
    const target =
      lastDeleteTriggerEl && lastDeleteTriggerEl.isConnected && !lastDeleteTriggerEl.disabled
        ? lastDeleteTriggerEl
        : document.getElementById("catalog-detail-title") ||
          document.querySelector("[data-catalog-close]");
    if (target && typeof target.focus === "function") {
      try {
        target.focus({ preventScroll: true });
      } catch (_err) {
        target.focus();
      }
    }
    lastDeleteTriggerEl = null;
  }

  function handleUncertainDelete(reqMeta, reqKey, ownsDialog, reasonDetail) {
    const outcomeEpoch = mutationEpoch + 1;
    mutationEpoch = outcomeEpoch;
    const titleText = "Result unknown";
    const bodyText =
      reasonDetail ||
      "The delete response could not be confirmed. Deletion may or may not have reached OpenStack Cinder. Check OpenStack Cinder and refresh status before retrying.";
    clientOutcomeMap.set(reqKey, {
      tone: "warn",
      title: titleText,
      detail: bodyText,
      status: "unknown",
      outcomeEpoch,
      taskId: reqMeta.task_id,
      holdUntil: Date.now() + UNKNOWN_OUTCOME_HOLD_MS,
    });

    if (ownsDialog()) {
      setDeleteBanner("warn", `${titleText}.`, bodyText);
      if (deleteTitle) deleteTitle.textContent = "Deletion Result Unknown";
      setDialogResultControls(false, false, true);
      if (deleteConfirmInput) {
        deleteConfirmInput.value = "";
        deleteConfirmInput.disabled = false;
      }
      if (deleteConfirmSubmit) {
        deleteConfirmSubmit.textContent = "Delete Backup";
        deleteConfirmSubmit.disabled = true;
      }
      activeDeleteHardBlocked = false;
      focusElementSafe(deleteTitle || deleteBanner);
      showActionBanner(
        "warn",
        "Result unknown:",
        `${reqMeta.volume_name} (${reqMeta.backup_id}) could not be confirmed. Check OpenStack Cinder before retrying.`,
        false,
        reqKey
      );
    } else {
      showActionBanner(
        "warn",
        "Result unknown:",
        `${reqMeta.volume_name} (${reqMeta.backup_id}) could not be confirmed. Check OpenStack Cinder before retrying.`,
        !isDialogOpen(),
        reqKey
      );
    }
    fetchLiveStatus(true);
  }

  async function handleDeleteSubmit(event) {
    event.preventDefault();
    if (!activeDeleteMeta || activeDeleteHardBlocked || activeDeleteSubmitting) return;
    const reqMeta = Object.freeze({ ...activeDeleteMeta });
    const reqKey = deleteKey(reqMeta);
    if (inFlightDeletes.has(reqKey)) return;

    const confirmValue = deleteConfirmInput ? deleteConfirmInput.value.trim() : "";
    if (confirmValue !== String(reqMeta.backup_id || "")) {
      setDeleteBanner("blocked", "Confirmation mismatch.", "Typed value must match the exact backup ID.");
      return;
    }
    const url = reqMeta.delete_url;
    if (!url) {
      setDeleteBanner("blocked", "Invalid target.", "Backup delete URL is unavailable.");
      return;
    }

    const reqToken = ++deleteRequestSeq;
    inFlightDeletes.set(reqKey, reqToken);
    activeDeleteToken = reqToken;
    activeDeleteSubmitting = true;

    const ownsDialog = () =>
      isDialogOpen() &&
      activeDeleteToken === reqToken &&
      Boolean(activeDeleteMeta) &&
      deleteKey(activeDeleteMeta) === reqKey;

    updateDeleteSubmitState();
    if (deleteConfirmSubmit) deleteConfirmSubmit.textContent = "Deleting…";
    if (deleteConfirmInput) deleteConfirmInput.disabled = true;

    const csrfToken = getCsrfToken();
    const taskId = String(reqMeta.task_id);
    const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, "Z");

    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "X-CSRF-Token": csrfToken,
        },
        body: JSON.stringify({ confirm_backup_id: confirmValue }),
        cache: "no-store",
      });

      const contentType =
        (resp.headers && typeof resp.headers.get === "function" ? resp.headers.get("content-type") : "") || "";
      const isJson = contentType.toLowerCase().includes("application/json");
      let payload = null;
      if (isJson) {
        try {
          payload = await resp.json();
        } catch (_jsonErr) {
          payload = null;
        }
      }

      // 401 session expired
      if (resp.status === 401 || (isJson && payload && payload.error === "session_expired")) {
        stopped = true;
        const msg = DELETE_REASON_COPY.session_expired;
        if (ownsDialog()) {
          const signIn = document.createElement("a");
          signIn.className = "btn btn-secondary btn-xs";
          signIn.href = "/login";
          signIn.textContent = "Sign in";
          setDeleteBanner("blocked", "Session expired.", msg, signIn);
          if (deleteTitle) deleteTitle.textContent = "Session Expired";
          setDialogResultControls(true, true, true);
          activeDeleteHardBlocked = true;
          focusElementSafe(deleteTitle || deleteBanner);
        } else {
          showActionBanner("blocked", "Session expired:", `${msg} (${reqMeta.volume_name})`, !isDialogOpen(), reqKey);
        }
        return;
      }

      // Strict verified HTTP 200 contract
      const isVerifiedDeleted =
        resp.status === 200 &&
        !resp.redirected &&
        isJson &&
        payload !== null &&
        typeof payload === "object" &&
        payload.status === "deleted";

      if (isVerifiedDeleted) {
        const entry = {
          task_id: reqMeta.task_id,
          backup_id: reqMeta.backup_id,
          cluster_id: reqMeta.cluster_id,
          cluster_name: reqMeta.cluster_name,
          deletion_status: "deleted",
          deletion_origin: "manual",
          live_status: "deleted",
          live_label: "Deleted manually",
          size_gib: null,
          has_dependent_backups: null,
          checked_at_utc: nowIso,
          note: "Backup was deleted manually and confirmed missing.",
        };
        const outcomeEpoch = recordProtectedEntry(taskId, entry);
        clientOutcomeMap.set(reqKey, {
          tone: "ok",
          title: "Backup deleted manually.",
          detail: "Confirmed missing in this OpenStack cluster and project.",
          status: "deleted",
          outcomeEpoch,
          taskId: reqMeta.task_id,
        });
        applyLiveEntryToRow(taskId, entry);
        applyLiveEntryToDetail(taskId, entry);

        if (ownsDialog()) {
          activeDeleteMeta = Object.freeze({ ...reqMeta, retention_state: "deleted", retention_origin: "manual" });
          activeDeleteHardBlocked = true;
          setDeleteBanner(
            "ok",
            "Backup deleted manually.",
            "Confirmed missing in this OpenStack cluster and project."
          );
          if (deleteTitle) deleteTitle.textContent = "Backup Deleted";
          setDialogResultControls(true, true, true);
          focusElementSafe(deleteTitle || deleteBanner);
          showActionBanner(
            "ok",
            "Deleted manually:",
            `${reqMeta.volume_name} (${reqMeta.backup_id}) was confirmed missing in OpenStack Cinder.`,
            false,
            reqKey
          );
        } else {
          showActionBanner(
            "ok",
            "Deleted manually:",
            `${reqMeta.volume_name} (${reqMeta.backup_id}) was confirmed missing in OpenStack Cinder.`,
            !isDialogOpen(),
            reqKey
          );
        }
        fetchLiveStatus(true);
        return;
      }

      // HTTP 202 unverified / pending: keep in amber warning state until verified.
      if (resp.status === 202) {
        const entry = {
          task_id: reqMeta.task_id,
          backup_id: reqMeta.backup_id,
          cluster_id: reqMeta.cluster_id,
          cluster_name: reqMeta.cluster_name,
          deletion_status: "deleting",
          deletion_origin: "manual",
          live_status: "deleting",
          live_label: "Pending manual deletion",
          size_gib: null,
          has_dependent_backups: null,
          checked_at_utc: nowIso,
          note: "Deletion requested: result unverified / pending in OpenStack Cinder. Do not assume deleted until verified.",
        };
        const outcomeEpoch = recordProtectedEntry(taskId, entry);
        clientOutcomeMap.set(reqKey, {
          tone: "warn",
          title: "Result unknown / Deletion pending.",
          detail: "Deletion requested: result unverified / pending in OpenStack Cinder. Do not assume deleted until verified in OpenStack Cinder.",
          status: "unverified",
          outcomeEpoch,
          taskId: reqMeta.task_id,
        });
        applyLiveEntryToRow(taskId, entry);
        applyLiveEntryToDetail(taskId, entry);

        if (ownsDialog()) {
          activeDeleteMeta = Object.freeze({ ...reqMeta, retention_state: "deleting", retention_origin: "manual" });
          activeDeleteHardBlocked = true;
          setDeleteBanner(
            "warn",
            "Result unknown / Deletion pending.",
            "Deletion requested: result unverified / pending in OpenStack Cinder. Do not assume deleted until verified in OpenStack Cinder."
          );
          if (deleteTitle) deleteTitle.textContent = "Deletion Pending Verification";
          setDialogResultControls(true, true, true);
          focusElementSafe(deleteTitle || deleteBanner);
          showActionBanner(
            "warn",
            "Result unknown / Deletion pending:",
            `${reqMeta.volume_name} (${reqMeta.backup_id}) is unverified in OpenStack Cinder. Do not assume deleted until verified.`,
            false,
            reqKey
          );
        } else {
          showActionBanner(
            "warn",
            "Result unknown / Deletion pending:",
            `${reqMeta.volume_name} (${reqMeta.backup_id}) is unverified in OpenStack Cinder. Do not assume deleted until verified.`,
            !isDialogOpen(),
            reqKey
          );
        }
        fetchLiveStatus(true);
        return;
      }

      // Recognized backend JSON error contract (400 / 403 / 409 / 503 with known reason)
      const isRecognizedBackendError =
        RECOGNIZED_ERROR_STATUSES.has(resp.status) &&
        !resp.redirected &&
        isJson &&
        payload !== null &&
        typeof payload === "object" &&
        (payload.status === "blocked" || payload.status === "rejected") &&
        typeof payload.reason === "string" &&
        Object.prototype.hasOwnProperty.call(DELETE_REASON_COPY, payload.reason);

      if (isRecognizedBackendError) {
        const friendly = DELETE_REASON_COPY[payload.reason];
        const titleText = resp.status === 409 ? "Blocked by safety check." : "Deletion blocked.";
        const outcomeEpoch = mutationEpoch + 1;
        mutationEpoch = outcomeEpoch;
        clientOutcomeMap.set(reqKey, {
          tone: "blocked",
          title: titleText,
          detail: friendly,
          status: "blocked",
          outcomeEpoch,
          taskId: reqMeta.task_id,
        });

        if (ownsDialog()) {
          activeDeleteHardBlocked = false;
          setDeleteBanner("blocked", titleText, friendly);
          if (deleteTitle) deleteTitle.textContent = "Delete Backup Blocked";
          setDialogResultControls(false, false, true);
          if (deleteConfirmInput) {
            deleteConfirmInput.value = "";
            deleteConfirmInput.disabled = false;
          }
          if (deleteConfirmSubmit) {
            deleteConfirmSubmit.textContent = "Delete Backup";
            deleteConfirmSubmit.disabled = true;
          }
          focusElementSafe(deleteTitle || deleteBanner);
        } else {
          showActionBanner(
            "blocked",
            titleText,
            `${reqMeta.volume_name} (${reqMeta.backup_id}): ${friendly}`,
            !isDialogOpen(),
            reqKey
          );
        }
        if (resp.status === 409) {
          fetchLiveStatus(true);
        }
        return;
      }

      // Any unexpected 200 (redirected, HTML, bad JSON, wrong status) or 500/502/504/unrecognized error
      const detailMsg =
        resp.status === 200
          ? "The server returned an unexpected response instead of confirming deletion. Do not assume deleted; check OpenStack Cinder and refresh status first."
          : `The server returned an unexpected error (HTTP ${resp.status}). Deletion may or may not have reached OpenStack Cinder. Check OpenStack Cinder and refresh status before retrying.`;
      handleUncertainDelete(reqMeta, reqKey, ownsDialog, detailMsg);
    } catch (_err) {
      handleUncertainDelete(
        reqMeta,
        reqKey,
        ownsDialog,
        "The request did not receive a server response. Deletion may or may not have reached OpenStack Cinder. Check OpenStack Cinder and refresh status before retrying."
      );
    } finally {
      if (inFlightDeletes.get(reqKey) === reqToken) {
        inFlightDeletes.delete(reqKey);
      }
      if (ownsDialog()) {
        activeDeleteSubmitting = false;
        updateDeleteSubmitState();
      }
    }
  }

  async function loadDetail(href, taskId, triggerEl) {
    if (!detailHost || !layoutEl) {
      window.location.href = href;
      return;
    }
    if (detailController) detailController.abort();
    const reqController = new AbortController();
    detailController = reqController;
    lastTriggerEl = triggerEl || lastTriggerEl;
    lastDetailTaskId = String(taskId);

    try {
      const resp = await fetch(href, {
        signal: reqController.signal,
        headers: { Accept: "text/html" },
        cache: "no-store",
      });
      if (detailController !== reqController) return;
      if (!resp.ok) {
        window.location.href = href;
        return;
      }
      const html = await resp.text();
      if (detailController !== reqController) return;
      const doc = new DOMParser().parseFromString(html, "text/html");
      const incoming = doc.getElementById("catalog-detail-host");
      if (!incoming) {
        window.location.href = href;
        return;
      }
      detailHost.replaceChildren(...Array.from(incoming.childNodes, (n) => document.importNode(n, true)));
      layoutEl.classList.add("has-detail");
      document.querySelectorAll(".catalog-row").forEach((row) => {
        row.classList.toggle("is-selected", String(row.dataset.taskId) === String(taskId));
      });
      syncHiddenDetailInput(taskId);
      const panel = document.getElementById("catalog-detail-panel");
      if (panel && panel.dataset.liveEligible === "1") {
        panelId = String(taskId);
      } else {
        panelId = "";
      }
      if (liveBar) liveBar.dataset.panelId = panelId;

      if (window.history && typeof window.history.replaceState === "function") {
        window.history.replaceState(null, "", href);
      }

      // Never stamp stale lastPayload over freshly rendered detail HTML.
      // Only re-apply a protected local deletion mutation, and trigger a fresh check when eligible.
      const prot = protectedStateByTaskId.get(String(taskId));
      if (prot) {
        applyLiveEntryToDetail(String(taskId), prot.entry);
      } else if (panelId) {
        fetchLiveStatus(false);
      }
      syncRefreshButtonState();
      if (panel) {
        const heading = panel.querySelector("#catalog-detail-title") || panel.querySelector("[data-catalog-close]");
        if (window.innerWidth <= 1220) {
          panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
        if (heading && typeof heading.focus === "function") {
          heading.focus({ preventScroll: window.innerWidth > 1220 });
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      window.location.href = href;
    } finally {
      if (detailController === reqController) {
        detailController = null;
      }
    }
  }

  function closeDetail(href, restoreFocus) {
    if (detailController) {
      detailController.abort();
      detailController = null;
    }
    if (!detailHost || !layoutEl) return;
    const prevTaskId = lastDetailTaskId;
    detailHost.replaceChildren();
    layoutEl.classList.remove("has-detail");
    document.querySelectorAll(".catalog-row.is-selected").forEach((r) => r.classList.remove("is-selected"));
    syncHiddenDetailInput("");
    panelId = "";
    if (liveBar) liveBar.dataset.panelId = "";
    if (window.history && typeof window.history.replaceState === "function" && href) {
      window.history.replaceState(null, "", href);
    }
    if (restoreFocus) {
      const target =
        (lastTriggerEl && lastTriggerEl.isConnected ? lastTriggerEl : null) ||
        (prevTaskId ? document.querySelector(`.catalog-row[data-task-id="${CSS.escape(prevTaskId)}"] a.btn[data-detail-link]`) : null);
      if (target && typeof target.focus === "function") {
        target.focus({ preventScroll: true });
      }
    }
    lastDetailTaskId = null;
    syncRefreshButtonState();
  }

  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => fetchLiveStatus(true));
  }

  if (searchInput && filterForm) {
    searchInput.addEventListener("input", () => {
      window.clearTimeout(debounceTimer);
      debounceTimer = window.setTimeout(() => {
        filterForm.submit();
      }, DEBOUNCE_MS);
    });
  }

  if (deleteConfirmInput) {
    deleteConfirmInput.addEventListener("input", updateDeleteSubmitState);
  }
  if (deleteForm) {
    deleteForm.addEventListener("submit", handleDeleteSubmit);
  }
  if (deleteDialog) {
    deleteDialog.addEventListener("close", restoreDeleteTriggerFocus);
    deleteDialog.addEventListener("click", (event) => {
      if (event.target === deleteDialog) {
        closeDeleteDialog();
      }
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      window.clearTimeout(refreshTimer);
      if (activeController) activeController.abort();
    } else if (!stopped) {
      fetchLiveStatus(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    if (isDialogOpen()) {
      event.preventDefault();
      closeDeleteDialog();
      return;
    }
    const panel = document.getElementById("catalog-detail-panel");
    if (!panel && !detailController) return;
    const closeLink = panel ? panel.querySelector("[data-catalog-close]") : null;
    let fallbackHref = closeLink ? closeLink.getAttribute("href") : "";
    if (!fallbackHref) {
      const currentUrl = new URL(window.location.href);
      currentUrl.searchParams.delete("detail");
      fallbackHref = `${currentUrl.pathname}${currentUrl.search}`;
    }
    event.preventDefault();
    closeDetail(fallbackHref, true);
  });

  document.addEventListener("click", (event) => {
    const cancelDeleteBtn = event.target.closest("[data-delete-cancel]");
    if (cancelDeleteBtn) {
      event.preventDefault();
      closeDeleteDialog();
      return;
    }

    const openDeleteBtn = event.target.closest("[data-delete-open]");
    if (openDeleteBtn && !openDeleteBtn.disabled) {
      event.preventDefault();
      openDeleteDialog(openDeleteBtn);
      return;
    }

    const closeLink = event.target.closest("[data-catalog-close]");
    if (closeLink) {
      event.preventDefault();
      closeDetail(closeLink.getAttribute("href"), true);
      return;
    }

    const detailLink = event.target.closest("a[data-detail-link]");
    if (detailLink && !event.metaKey && !event.ctrlKey && !event.shiftKey) {
      const href = detailLink.getAttribute("href");
      const taskId = detailLink.dataset.detailLink;
      if (href && taskId) {
        event.preventDefault();
        loadDetail(href, taskId, detailLink);
      }
      return;
    }

    const copyBtn = event.target.closest(".catalog-copy-btn");
    if (!copyBtn) return;
    const value = copyBtn.dataset.copy || "";
    const targetId = copyBtn.dataset.copyTarget || "";
    const markCopied = () => {
      const prev = copyBtn.dataset.defaultLabel || copyBtn.textContent;
      copyBtn.dataset.defaultLabel = prev;
      copyBtn.textContent = "Copied";
      setCopyFeedback(copyBtn, "Backup ID copied to clipboard.", false);
      window.setTimeout(() => {
        if (copyBtn.isConnected) copyBtn.textContent = prev;
      }, 1500);
    };
    const markFailed = () => {
      setCopyFeedback(copyBtn, "Copy failed. Select and copy the Backup ID manually.", true);
      selectCodeFallback(targetId);
    };
    if (!value) {
      markFailed();
      return;
    }
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(value).then(markCopied).catch(markFailed);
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
    if (ok) markCopied();
    else markFailed();
  });

  if (getLiveIds()) {
    fetchLiveStatus(false);
  }
})();
