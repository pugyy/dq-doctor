(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const panels = [...document.querySelectorAll(".panel")].map(panel => ({
    panel,
    name: panel.querySelector("h2").textContent.toLowerCase(),
    rows: [...panel.querySelectorAll("[data-check]")].map(row => ({
      row, text: row.textContent.toLowerCase()
    }))
  }));
  const buttons = document.querySelectorAll("[data-view]");
  let mode = "all";
  const apply = () => {
    const q = byId("query").value.trim().toLowerCase();
    let visible = 0, matches = 0;
    for (const {panel, name, rows} of panels) {
      let show = !rows.length && mode === "all" && name.includes(q);
      for (const {row, text} of rows) {
        const selected = mode === "all" ||
          (mode === "issues" ? row.dataset.issue === "1" : Boolean(row.dataset.change));
        row.hidden = !selected || !(name.includes(q) || text.includes(q));
        if (!row.hidden) { show = true; matches++; }
      }
      panel.hidden = !show;
      if (show) visible++;
    }
    byId("empty").hidden = visible > 0;
    byId("count").textContent = document.documentElement.lang === "zh" ?
      matches + " 项" : matches + (matches === 1 ? " check" : " checks");
  };
  buttons.forEach(button => button.addEventListener("click", () => {
    mode = button.dataset.view;
    buttons.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
    apply();
  }));
  const setLanguage = zh => {
    document.documentElement.lang = zh ? "zh" : "en";
    byId("lang").textContent = zh ? "English" : "简体中文";
    byId("query").placeholder = zh ? "搜索表名或规则" : "Search tables or rules";
    apply();
  };
  byId("filters").hidden = byId("lang").hidden = false;
  byId("lang").addEventListener("click", () => setLanguage(document.documentElement.lang !== "zh"));
  byId("query").addEventListener("input", apply);
  byId("filters").addEventListener("submit", event => event.preventDefault());
  setLanguage(navigator.language.toLowerCase().startsWith("zh"));
})();
