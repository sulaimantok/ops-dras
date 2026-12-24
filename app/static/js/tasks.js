// Poll /api/tasks and refresh task cards in place without reloading.
(function () {
  const list = document.getElementById("tasks-table");
  if (!list) return;

  async function refresh() {
    let tasks;
    try {
      const resp = await fetch("/api/tasks");
      if (!resp.ok) return;
      tasks = await resp.json();
    } catch (err) {
      return;
    }

    tasks.forEach((t) => {
      const card = list.querySelector(`[data-task-id="${t.id}"]`);
      if (!card) return;

      const statusCell = card.querySelector(".task-status");
      if (statusCell) {
        const badge = document.createElement("span");
        const safeStatus = String(t.status || "").replace(/[^a-z0-9_-]/gi, "");
        badge.className = `badge badge-${safeStatus}`;
        badge.textContent = t.status || "";
        statusCell.replaceChildren(badge);
      }
      const stageBadge = card.querySelector(".badge-stage");
      if (stageBadge) stageBadge.textContent = t.stage || t.status;
      const messageCell = card.querySelector(".task-message");
      if (messageCell) {
        messageCell.textContent = t.message || "";
        messageCell.title = t.message || "";
      }

      const cancelForm = card.querySelector('.task-cancel-form, form[action$="/cancel"]');
      if (cancelForm && (t.status !== "queued" || Boolean(t.restore_requested_at))) {
        cancelForm.remove();
      }

      const deleteForm = card.querySelector(".task-delete-form");
      if (deleteForm) {
        if (t.task_type === "backup" && t.status === "succeeded") {
          deleteForm.remove();
        } else {
          const deleteBtn = deleteForm.querySelector("button");
          if (deleteBtn) {
            deleteBtn.disabled = t.status === "queued" || t.status === "running";
          }
        }
      }
    });
  }

  setInterval(refresh, 4000);
})();
