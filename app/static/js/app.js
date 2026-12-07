(function () {
  "use strict";

  const THEME_KEY = "theme";
  const root = document.documentElement;
  const themeMeta = document.querySelector('meta[name="theme-color"]');

  // Shared helper for CSRF-protected fetch calls
  window.DoujinHub = {
    getCsrfToken: function () {
      return document.querySelector('meta[name="csrf-token"]')?.content || "";
    }
  };

  // Restore saved theme (default dark)
  const saved = localStorage.getItem(THEME_KEY);
  if (saved === "light" || saved === "dark") {
    root.setAttribute("data-bs-theme", saved);
  }

  function syncThemeUI() {
    const cur = root.getAttribute("data-bs-theme") || "dark";
    const isDark = cur === "dark";
    const iconHtml = isDark
      ? '<i class="bi bi-moon-stars-fill"></i>'
      : '<i class="bi bi-sun-fill"></i>';

    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.innerHTML = iconHtml;
      btn.setAttribute("aria-label", isDark ? "สลับเป็นโหมดสว่าง" : "สลับเป็นโหมดมืด");
    });

    if (themeMeta) {
      themeMeta.setAttribute("content", isDark ? "#07090f" : "#eef2f9");
    }
  }

  function toggleTheme() {
    const cur = root.getAttribute("data-bs-theme") || "dark";
    const next = cur === "dark" ? "light" : "dark";
    root.setAttribute("data-bs-theme", next);
    localStorage.setItem(THEME_KEY, next);
    syncThemeUI();
  }

  syncThemeUI();
  document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
    btn.addEventListener("click", toggleTheme);
  });

  // Floating Scroll-to-Top button
  const scrollBtn = document.getElementById("scrollTopBtn");
  if (scrollBtn) {
    const onScroll = () => {
      if (window.scrollY > 320) {
        scrollBtn.classList.add("visible");
      } else {
        scrollBtn.classList.remove("visible");
      }
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
    scrollBtn.addEventListener("click", () => {
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }
})();
