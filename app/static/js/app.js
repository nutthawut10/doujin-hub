(function () {
  "use strict";

  const THEME_KEY = "theme";
  const root = document.documentElement;
  const themeMeta = document.querySelector('meta[name="theme-color"]');

  function getCsrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || "";
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // ── Floating iOS Toast Notification System ──────────────
  function showToast(msg, type) {
    const container = document.getElementById("toastContainer");
    if (!container || !msg) return;

    const kind = type || "info";
    const iconMap = {
      success: "bi-check-circle-fill text-success",
      pink: "bi-heart-fill toast-icon-heart",
      heart: "bi-heart-fill toast-icon-heart",
      error: "bi-exclamation-circle-fill text-danger",
      warning: "bi-exclamation-triangle-fill text-warning",
      info: "bi-info-circle-fill toast-icon-accent",
    };
    const iconClass = iconMap[kind] || iconMap.info;

    // Cap visible toasts to 3
    while (container.children.length >= 3) {
      container.firstElementChild.remove();
    }

    const toast = document.createElement("div");
    toast.className = `editorial-toast editorial-toast-${kind}`;
    toast.setAttribute("role", "status");
    toast.innerHTML = `<i class="bi ${iconClass}"></i><span>${escapeHtml(msg)}</span>`;
    container.appendChild(toast);

    requestAnimationFrame(() => toast.classList.add("show"));

    const dismiss = () => {
      toast.classList.remove("show");
      toast.classList.add("hide");
      window.setTimeout(() => toast.remove(), 260);
    };

    const timer = window.setTimeout(dismiss, 2800);
    toast.addEventListener("click", () => {
      window.clearTimeout(timer);
      dismiss();
    });
  }

  window.showToast = showToast;
  window.DoujinHub = {
    getCsrfToken,
    showToast,
    escapeHtml,
  };

  // ── Theme Management (Dark / Light) ─────────────────────
  const saved = localStorage.getItem(THEME_KEY);
  if (saved === "light" || saved === "dark") {
    root.setAttribute("data-bs-theme", saved);
  }

  function syncThemeUI() {
    const cur = root.getAttribute("data-bs-theme") || "dark";
    const isDark = cur === "dark";
    const iconHtml = isDark
      ? '<i class="bi bi-moon"></i>'
      : '<i class="bi bi-sun"></i>';

    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.innerHTML = iconHtml;
      btn.setAttribute("aria-label", isDark ? "สลับเป็นโหมดสว่าง" : "สลับเป็นโหมดมืด");
    });

    if (themeMeta) {
      themeMeta.setAttribute("content", isDark ? "#0b0c0e" : "#fafafa");
    }
  }

  function toggleTheme() {
    const cur = root.getAttribute("data-bs-theme") || "dark";
    const next = cur === "dark" ? "light" : "dark";
    root.setAttribute("data-bs-theme", next);
    localStorage.setItem(THEME_KEY, next);
    syncThemeUI();
    document.dispatchEvent(new CustomEvent("doujinhub:themechange", { detail: { theme: next } }));
  }

  syncThemeUI();
  document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
    btn.addEventListener("click", toggleTheme);
  });

  // ── Floating Scroll-to-Top Button ───────────────────────
  const scrollBtn = document.getElementById("scrollTopBtn");
  if (scrollBtn) {
    const onScroll = () => {
      scrollBtn.classList.toggle("visible", window.scrollY > 320);
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
    scrollBtn.addEventListener("click", () => {
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  // ── Favorite Toggle Handler (Cards, Detail, Reader) ─────
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-fav-id]");
    if (!btn) return;

    e.preventDefault();
    e.stopPropagation();

    if (btn.dataset.busy === "1") return;
    const mangaId = btn.dataset.favId;
    if (!mangaId) return;

    btn.dataset.busy = "1";
    try {
      const res = await fetch(`/api/favorites/${encodeURIComponent(mangaId)}`, {
        method: "POST",
        headers: {
          "X-CSRFToken": getCsrfToken(),
          "X-Requested-With": "XMLHttpRequest",
        },
      });
      if (!res.ok) {
        if (res.status === 401) {
          showToast("กรุณาเข้าสู่ระบบก่อนบันทึกรายการโปรด", "warning");
        } else {
          showToast("ไม่สามารถอัปเดตรายการโปรดได้", "error");
        }
        return;
      }
      const data = await res.json();
      const favorited = Boolean(data.favorited);

      document.querySelectorAll(`[data-fav-id="${CSS.escape(mangaId)}"]`).forEach((el) => {
        el.classList.toggle("is-favorited", favorited);
        el.setAttribute("aria-pressed", favorited ? "true" : "false");
        const label = favorited ? "นำออกจากรายการโปรด" : "เพิ่มในรายการโปรด";
        el.setAttribute("aria-label", label);
        el.setAttribute("title", label);
        const icon = el.querySelector("i");
        if (icon) {
          icon.className = favorited ? "bi bi-heart-fill" : "bi bi-heart";
        }
        el.classList.remove("fav-pop");
        void el.offsetWidth;
        el.classList.add("fav-pop");
      });

      showToast(
        favorited ? "เพิ่มในรายการโปรดแล้ว" : "นำออกจากรายการโปรดแล้ว",
        favorited ? "pink" : "info"
      );

      // Update favorites page count if present
      const favCountEl = document.getElementById("favTotalCount");
      if (favCountEl && typeof data.count === "number") {
        favCountEl.textContent = String(data.count);
      }

      // Smoothly remove unfavorited card on /favorites page
      const favGrid = document.getElementById("favoritesGrid");
      if (favGrid && !favorited) {
        const card = favGrid.querySelector(`[data-manga-card-id="${CSS.escape(mangaId)}"]`);
        if (card) {
          card.style.transition = "opacity 0.24s ease, transform 0.24s ease";
          card.style.opacity = "0";
          card.style.transform = "scale(0.92)";
          window.setTimeout(() => {
            card.remove();
            if (favGrid.children.length === 0) {
              window.location.reload();
            }
          }, 240);
        }
      }
    } catch (_err) {
      showToast("เกิดข้อผิดพลาดในการเชื่อมต่อ", "error");
    } finally {
      delete btn.dataset.busy;
    }
  });

  // ── Reading History Delete & Clear All ──────────────────
  document.addEventListener("click", async (e) => {
    const delBtn = e.target.closest("[data-history-delete]");
    if (delBtn) {
      e.preventDefault();
      e.stopPropagation();
      const mangaId = delBtn.dataset.historyDelete;
      if (!mangaId || delBtn.dataset.busy === "1") return;
      delBtn.dataset.busy = "1";
      try {
        const res = await fetch(`/api/history/${encodeURIComponent(mangaId)}/delete`, {
          method: "POST",
          headers: {
            "X-CSRFToken": getCsrfToken(),
            "X-Requested-With": "XMLHttpRequest",
          },
        });
        if (!res.ok) {
          showToast("ไม่สามารถลบประวัติได้", "error");
          return;
        }
        const card = document.querySelector(`[data-history-item="${CSS.escape(mangaId)}"]`);
        if (card) {
          card.style.transition = "opacity 0.22s ease, transform 0.22s ease";
          card.style.opacity = "0";
          card.style.transform = "scale(0.95)";
          window.setTimeout(() => {
            card.remove();
            const grid = document.getElementById("historyGrid");
            const remaining = grid ? grid.querySelectorAll("[data-history-item]").length : 0;
            const countEl = document.getElementById("historyTotalCount");
            if (countEl) countEl.textContent = String(remaining);
            if (remaining === 0) {
              if (grid) grid.hidden = true;
              const clearBtn = document.getElementById("clearHistoryBtn");
              if (clearBtn) clearBtn.hidden = true;
              const emptyEl = document.getElementById("historyEmptyState");
              if (emptyEl) emptyEl.hidden = false;
            }
          }, 220);
        }
        showToast("ลบออกจากประวัติแล้ว", "info");
      } catch (_err) {
        showToast("เกิดข้อผิดพลาดในการเชื่อมต่อ", "error");
      } finally {
        delete delBtn.dataset.busy;
      }
      return;
    }

    const clearBtn = e.target.closest("#clearHistoryBtn");
    if (clearBtn) {
      e.preventDefault();
      if (!window.confirm("ต้องการล้างประวัติการอ่านทั้งหมดใช่หรือไม่?")) return;
      clearBtn.disabled = true;
      try {
        const res = await fetch("/api/history/clear", {
          method: "POST",
          headers: {
            "X-CSRFToken": getCsrfToken(),
            "X-Requested-With": "XMLHttpRequest",
          },
        });
        if (!res.ok) {
          showToast("ไม่สามารถล้างประวัติได้", "error");
          clearBtn.disabled = false;
          return;
        }
        const grid = document.getElementById("historyGrid");
        if (grid) {
          grid.innerHTML = "";
          grid.hidden = true;
        }
        clearBtn.hidden = true;
        const countEl = document.getElementById("historyTotalCount");
        if (countEl) countEl.textContent = "0";
        const emptyEl = document.getElementById("historyEmptyState");
        if (emptyEl) emptyEl.hidden = false;
        showToast("ล้างประวัติการอ่านทั้งหมดแล้ว", "success");
      } catch (_err) {
        showToast("เกิดข้อผิดพลาดในการเชื่อมต่อ", "error");
        clearBtn.disabled = false;
      }
    }
  });

  // ── Live Quick Search Modal (⌘K / Ctrl+K / /) ───────────
  const overlay = document.getElementById("quickSearchOverlay");
  const qsInput = document.getElementById("quickSearchInput");
  const qsForm = document.getElementById("quickSearchForm");
  const qsResults = document.getElementById("quickSearchResults");
  const qsSpinner = document.getElementById("quickSearchSpinner");
  const qsAllLink = document.getElementById("quickSearchAllLink");

  if (overlay && qsInput && qsResults) {
    let debounceTimer = null;
    let activeAbort = null;
    let activeIndex = -1;

    function openQuickSearch() {
      overlay.hidden = false;
      overlay.setAttribute("aria-hidden", "false");
      document.body.classList.add("quick-search-open");
      requestAnimationFrame(() => {
        overlay.classList.add("open");
        qsInput.focus();
        qsInput.select();
      });
    }

    function closeQuickSearch() {
      overlay.classList.remove("open");
      overlay.setAttribute("aria-hidden", "true");
      document.body.classList.remove("quick-search-open");
      window.setTimeout(() => {
        if (!overlay.classList.contains("open")) {
          overlay.hidden = true;
        }
      }, 200);
    }

    function setActiveResult(idx) {
      const items = [...qsResults.querySelectorAll(".quick-search-item")];
      if (!items.length) {
        activeIndex = -1;
        return;
      }
      activeIndex = ((idx % items.length) + items.length) % items.length;
      items.forEach((el, i) => {
        el.classList.toggle("active", i === activeIndex);
        if (i === activeIndex) {
          el.scrollIntoView({ block: "nearest" });
        }
      });
    }

    function renderHint() {
      activeIndex = -1;
      qsResults.innerHTML =
        '<div class="quick-search-hint">พิมพ์เพื่อค้นหาทันที หรือกด <kbd>Enter</kbd> เพื่อดูผลลัพธ์ทั้งหมด</div>';
    }

    function renderResults(items, q) {
      activeIndex = -1;
      if (!items || !items.length) {
        qsResults.innerHTML = `<div class="quick-search-empty"><i class="bi bi-search"></i><span>ไม่พบเรื่องที่ตรงกับ "${escapeHtml(q)}"</span></div>`;
        return;
      }
      qsResults.innerHTML = items
        .map((item) => {
          const cover = item.cover_url || "/static/img/placeholder.svg";
          const artist = item.artist
            ? `<span><i class="bi bi-person me-1"></i>${escapeHtml(item.artist)}</span>`
            : "";
          const pages = `<span><i class="bi bi-images me-1"></i>${Number(item.page_count || 0)} หน้า</span>`;
          return `
            <a class="quick-search-item" href="${escapeHtml(item.url || "#")}">
              <img class="quick-search-thumb" src="${escapeHtml(cover)}" alt="" loading="lazy" referrerpolicy="no-referrer">
              <div class="quick-search-meta">
                <div class="quick-search-title">${escapeHtml(item.title)}</div>
                <div class="quick-search-sub">${artist}${pages}</div>
              </div>
              <i class="bi bi-chevron-right quick-search-arrow"></i>
            </a>`;
        })
        .join("");
    }

    async function runSearch(q) {
      if (activeAbort) activeAbort.abort();
      if (!q) {
        if (qsSpinner) qsSpinner.hidden = true;
        renderHint();
        return;
      }
      activeAbort = new AbortController();
      if (qsSpinner) qsSpinner.hidden = false;
      try {
        const res = await fetch(`/api/search?q=${encodeURIComponent(q)}`, {
          signal: activeAbort.signal,
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (!res.ok) {
          renderResults([], q);
          return;
        }
        const data = await res.json();
        renderResults(data.results || [], q);
      } catch (err) {
        if (err && err.name === "AbortError") return;
      } finally {
        if (qsSpinner) qsSpinner.hidden = true;
      }
    }

    document.querySelectorAll("[data-quick-search]").forEach((trigger) => {
      trigger.addEventListener("click", (e) => {
        e.preventDefault();
        openQuickSearch();
      });
    });

    overlay.querySelectorAll("[data-quick-search-close]").forEach((el) => {
      el.addEventListener("click", closeQuickSearch);
    });

    qsInput.addEventListener("input", () => {
      const q = qsInput.value.trim();
      if (qsAllLink) {
        qsAllLink.href = q ? `/search?q=${encodeURIComponent(q)}` : "/search";
      }
      window.clearTimeout(debounceTimer);
      debounceTimer = window.setTimeout(() => runSearch(q), 200);
    });

    qsInput.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setActiveResult(activeIndex + 1);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setActiveResult(activeIndex - 1);
      } else if (e.key === "Enter" && activeIndex >= 0) {
        const activeEl = qsResults.querySelectorAll(".quick-search-item")[activeIndex];
        if (activeEl) {
          e.preventDefault();
          window.location.href = activeEl.getAttribute("href");
        }
      }
    });

    if (qsForm) {
      qsForm.addEventListener("submit", () => {
        closeQuickSearch();
      });
    }

    // Global keyboard shortcuts: Cmd/Ctrl + K or /
    document.addEventListener("keydown", (e) => {
      const tag = document.activeElement?.tagName;
      const isEditable =
        tag === "INPUT" ||
        tag === "TEXTAREA" ||
        tag === "SELECT" ||
        document.activeElement?.isContentEditable;

      if ((e.metaKey || e.ctrlKey) && (e.key === "k" || e.key === "K")) {
        e.preventDefault();
        if (overlay.classList.contains("open")) {
          closeQuickSearch();
        } else {
          openQuickSearch();
        }
        return;
      }

      if (e.key === "/" && !isEditable && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        openQuickSearch();
        return;
      }

      if (e.key === "Escape" && overlay.classList.contains("open")) {
        e.preventDefault();
        closeQuickSearch();
      }
    });
  }
})();
