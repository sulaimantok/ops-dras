// Progressive enhancement for DR Topology milestone inspection.
(function () {
  const cards = Array.from(document.querySelectorAll(".topo-ms-card"));
  const detail = document.getElementById("topo-ms-detail");
  if (!cards.length || !detail) return;

  cards.forEach((btn) => {
    btn.addEventListener("click", () => {
      cards.forEach((c) => {
        const active = c === btn;
        c.classList.toggle("is-current", active);
        c.setAttribute("aria-pressed", active ? "true" : "false");
      });
      detail.replaceChildren();
      const strong = document.createElement("strong");
      strong.textContent = btn.dataset.msTitle || "";
      const meta = ` (${btn.dataset.msTime || "Not recorded"} · ${btn.dataset.msCluster || ""}): ${btn.dataset.msDetail || ""}`;
      detail.append(strong, document.createTextNode(meta));
    });
  });
})();
