(function () {
  const KEY = "theme";
  const root = document.documentElement;
  const saved = localStorage.getItem(KEY);
  if (saved) root.setAttribute("data-bs-theme", saved);
  const btn = document.getElementById("themeToggle");
  function syncIcon() {
    if (!btn) return;
    const cur = root.getAttribute("data-bs-theme");
    btn.innerHTML = cur === "dark"
      ? '<i class="bi bi-moon-stars"></i>'
      : '<i class="bi bi-sun"></i>';
  }
  syncIcon();
  if (btn) {
    btn.addEventListener("click", () => {
      const cur = root.getAttribute("data-bs-theme");
      const next = cur === "dark" ? "light" : "dark";
      root.setAttribute("data-bs-theme", next);
      localStorage.setItem(KEY, next);
      syncIcon();
    });
  }
})();
