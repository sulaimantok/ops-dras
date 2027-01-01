// Progressive enhancement for the Dashboard daily backup activity bar chart.
// Keeps full No-JS readability while adding 30/14/7-day range switching and clickable day inspection.
(function () {
  const chart = document.getElementById("dash-activity-chart");
  if (!chart) return;

  const rangeSelect = document.getElementById("dash-range-select");
  const totalEl = document.getElementById("dash-activity-total");
  const totalLabelEl = document.getElementById("dash-activity-range-label");
  const readoutEl = document.getElementById("dash-activity-readout");
  const footerScopeEl = document.getElementById("dash-activity-footer-scope");
  const bars = Array.from(chart.querySelectorAll(".dash-bar-btn"));
  const axisStart = document.getElementById("dash-axis-start");
  const axisMid = document.getElementById("dash-axis-mid");
  const axisEnd = document.getElementById("dash-axis-end");
  const scaleMax = document.getElementById("dash-scale-max");
  const scaleMid = document.getElementById("dash-scale-mid");

  if (!bars.length) return;

  function selectBar(btn) {
    bars.forEach((b) => {
      b.setAttribute("aria-pressed", b === btn ? "true" : "false");
    });
    if (readoutEl && btn) {
      const dateLabel = btn.dataset.dateLabel || "";
      const count = Number(btn.dataset.count || 0);
      const word = count === 1 ? "succeeded backup" : "succeeded backups";
      readoutEl.replaceChildren();
      const prefix = document.createTextNode("Selected day: ");
      const strong = document.createElement("strong");
      strong.textContent = dateLabel;
      const suffix = document.createTextNode(` · ${count} ${word} (UTC)`);
      readoutEl.append(prefix, strong, suffix);
    }
  }

  function applyRange(days) {
    const startIdx = Math.max(0, bars.length - days);
    const visible = bars.slice(startIdx);
    let maxCount = 0;
    let total = 0;
    visible.forEach((btn) => {
      const c = Number(btn.dataset.count || 0);
      if (c > maxCount) maxCount = c;
      total += c;
    });
    const denom = Math.max(1, maxCount);

    bars.forEach((btn, idx) => {
      const show = idx >= startIdx;
      btn.hidden = !show;
      if (show) {
        const c = Number(btn.dataset.count || 0);
        const fill = btn.querySelector(".dash-bar-fill");
        if (fill) {
          const pct = c === 0 ? 4 : Math.max(8, Math.round((c / denom) * 100));
          fill.style.height = `${pct}%`;
          fill.classList.toggle("is-empty", c === 0);
        }
      }
    });

    if (totalEl) totalEl.textContent = String(total);
    if (totalLabelEl) {
      const noun = total === 1 ? "succeeded backup" : "succeeded backups";
      totalLabelEl.textContent = `${noun} in last ${days} days`;
    }
    if (footerScopeEl) {
      footerScopeEl.textContent = `UTC · Last ${days} days`;
    }
    if (scaleMax) scaleMax.textContent = String(maxCount);
    if (scaleMid) scaleMid.textContent = String(Math.round(maxCount / 2));
    if (visible.length) {
      if (axisStart) axisStart.textContent = visible[0].dataset.shortLabel || "";
      if (axisMid) {
        const mid = visible[Math.floor((visible.length - 1) / 2)];
        axisMid.textContent = mid ? (mid.dataset.shortLabel || "") : "";
      }
      if (axisEnd) axisEnd.textContent = visible[visible.length - 1].dataset.shortLabel || "";
    }

    const active = visible.find((b) => b.getAttribute("aria-pressed") === "true");
    if (!active && visible.length) {
      const latestWithData = [...visible].reverse().find((b) => Number(b.dataset.count || 0) > 0);
      selectBar(latestWithData || visible[visible.length - 1]);
    }
  }

  bars.forEach((btn) => {
    btn.addEventListener("click", () => selectBar(btn));
  });

  if (rangeSelect) {
    rangeSelect.addEventListener("change", () => {
      const days = Number(rangeSelect.value) || 30;
      applyRange(days);
    });
    applyRange(Number(rangeSelect.value) || 30);
  }
})();
