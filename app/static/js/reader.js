(function () {
  "use strict";

  const reader = document.getElementById("reader");
  if (!reader) return;

  document.body.classList.add("is-reader-page");

  const imgs = [...reader.querySelectorAll(".reader-img")];
  const total = imgs.length;
  const mangaId = reader.dataset.mangaId || "";
  const detailUrl = reader.dataset.detailUrl || "/";

  const toolbar = document.getElementById("readerToolbar");
  const hud = document.getElementById("readerHud");
  const progressBar = document.getElementById("readerProgressBar");
  const scrubber = document.getElementById("readerScrubber");
  const hudPrevBtn = document.getElementById("hudPrevBtn");
  const hudNextBtn = document.getElementById("hudNextBtn");

  const curPageEls = [
    document.getElementById("curPage"),
    document.getElementById("hudCurPage"),
  ].filter(Boolean);

  const btnStrip = document.getElementById("modeStrip");
  const btnSingle = document.getElementById("modeSingle");
  const btnFit = document.getElementById("fitWidth");

  const initialPage = Math.max(1, parseInt(reader.dataset.initialPage || "1", 10));
  let currentIdx = Math.min(Math.max(0, total - 1), Math.max(0, initialPage - 1));
  let hudHidden = false;
  let lastSavedPage = initialPage;
  let saveTimer = null;
  let pendingPage = null;
  const preloadedSet = new Set();

  function getCsrfToken() {
    return window.DoujinHub?.getCsrfToken?.() ||
      document.querySelector('meta[name="csrf-token"]')?.content ||
      "";
  }

  function saveHistory(pageNum, useKeepalive) {
    if (!mangaId || !pageNum || pageNum === lastSavedPage) return;
    lastSavedPage = pageNum;
    pendingPage = null;
    try {
      fetch(`/api/history/${encodeURIComponent(mangaId)}`, {
        method: "POST",
        keepalive: Boolean(useKeepalive),
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": getCsrfToken(),
          "X-Requested-With": "XMLHttpRequest",
        },
        body: JSON.stringify({ page: pageNum }),
      }).catch(() => {});
    } catch (_err) {}
  }

  function scheduleHistorySave(pageNum) {
    if (!mangaId || pageNum === lastSavedPage) return;
    pendingPage = pageNum;
    window.clearTimeout(saveTimer);
    saveTimer = window.setTimeout(() => {
      saveHistory(pageNum, false);
    }, 650);
  }

  // Flush pending progress when user leaves page
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && pendingPage) {
      window.clearTimeout(saveTimer);
      saveHistory(pendingPage, true);
    }
  });

  function preloadUpcoming(idx) {
    for (let offset = 1; offset <= 2; offset++) {
      const targetIdx = idx + offset;
      if (targetIdx < total && !preloadedSet.has(targetIdx)) {
        const src = imgs[targetIdx]?.getAttribute("src");
        if (src) {
          preloadedSet.add(targetIdx);
          const preImg = new Image();
          preImg.referrerPolicy = "no-referrer";
          preImg.src = src;
        }
      }
    }
  }

  function syncHudButtons(pageNum) {
    if (hudPrevBtn) {
      hudPrevBtn.disabled = pageNum <= 1;
    }
    if (hudNextBtn) {
      const isLast = pageNum >= total;
      hudNextBtn.classList.toggle("btn-success", isLast);
      hudNextBtn.classList.toggle("btn-pink", !isLast);
      hudNextBtn.innerHTML = isLast
        ? '<i class="bi bi-check2-circle me-1"></i><span class="d-none d-sm-inline">จบเรื่อง</span>'
        : '<span class="d-none d-sm-inline">ถัดไป</span> <i class="bi bi-chevron-right"></i>';
    }
  }

  function updateProgress(pageNum, shouldSave) {
    const clamped = Math.min(total, Math.max(1, pageNum));
    curPageEls.forEach((el) => {
      el.textContent = String(clamped);
    });
    if (progressBar && total > 0) {
      progressBar.style.width = `${Math.round((clamped / total) * 100)}%`;
    }
    if (scrubber && document.activeElement !== scrubber) {
      scrubber.value = String(clamped);
    }
    syncHudButtons(clamped);
    if (shouldSave) {
      scheduleHistorySave(clamped);
    }
  }

  function toggleHud(force) {
    hudHidden = typeof force === "boolean" ? force : !hudHidden;
    toolbar?.classList.toggle("hud-hidden", hudHidden);
    hud?.classList.toggle("hud-hidden", hudHidden);
  }

  function showSinglePage(idx, shouldSave) {
    if (!total) return;
    currentIdx = Math.min(total - 1, Math.max(0, idx));
    imgs.forEach((img, i) => {
      img.style.display = i === currentIdx ? "block" : "none";
    });
    reader.dataset.idx = String(currentIdx);
    updateProgress(currentIdx + 1, shouldSave !== false);
    preloadUpcoming(currentIdx);
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function jumpToPage(pageNum, smoothScroll) {
    if (!total) return;
    const clamped = Math.min(total, Math.max(1, pageNum));
    const idx = clamped - 1;
    currentIdx = idx;
    if (reader.dataset.mode === "single") {
      showSinglePage(idx, true);
    } else {
      updateProgress(clamped, true);
      if (imgs[idx]) {
        imgs[idx].scrollIntoView({
          behavior: smoothScroll ? "smooth" : "instant",
          block: "start",
        });
      }
    }
  }

  function setMode(mode) {
    reader.dataset.mode = mode;
    btnStrip?.classList.toggle("active", mode === "strip");
    btnSingle?.classList.toggle("active", mode === "single");
    localStorage.setItem("reader_mode", mode);

    if (mode === "single") {
      showSinglePage(currentIdx, false);
    } else {
      imgs.forEach((img) => {
        img.style.display = "block";
      });
      updateProgress(currentIdx + 1, false);
      if (currentIdx > 0 && imgs[currentIdx]) {
        imgs[currentIdx].scrollIntoView({ behavior: "instant", block: "start" });
      }
    }
  }

  function toggleFitWidth() {
    const isFit = reader.classList.toggle("fit-width");
    btnFit?.classList.toggle("active", isFit);
    localStorage.setItem("reader_fit", isFit ? "1" : "0");
  }

  // Restore saved preferences
  if (localStorage.getItem("reader_fit") === "1") {
    reader.classList.add("fit-width");
    btnFit?.classList.add("active");
  }
  const savedMode = localStorage.getItem("reader_mode") === "single" ? "single" : "strip";
  setMode(savedMode);

  // Toolbar button events
  btnStrip?.addEventListener("click", (e) => {
    e.stopPropagation();
    setMode("strip");
  });
  btnSingle?.addEventListener("click", (e) => {
    e.stopPropagation();
    setMode("single");
  });
  btnFit?.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleFitWidth();
  });

  // Scrubber events
  if (scrubber) {
    scrubber.addEventListener("input", () => {
      const val = parseInt(scrubber.value, 10) || 1;
      curPageEls.forEach((el) => {
        el.textContent = String(val);
      });
      if (progressBar && total > 0) {
        progressBar.style.width = `${Math.round((val / total) * 100)}%`;
      }
      if (reader.dataset.mode === "single") {
        showSinglePage(val - 1, true);
      }
    });
    scrubber.addEventListener("change", () => {
      const val = parseInt(scrubber.value, 10) || 1;
      jumpToPage(val, false);
    });
  }

  // Bottom HUD Prev/Next buttons
  hudPrevBtn?.addEventListener("click", () => {
    if (currentIdx > 0) {
      jumpToPage(currentIdx, true);
    }
  });
  hudNextBtn?.addEventListener("click", () => {
    if (currentIdx < total - 1) {
      jumpToPage(currentIdx + 2, true);
    } else {
      window.location.href = detailUrl;
    }
  });

  // Keyboard navigation
  document.addEventListener("keydown", (e) => {
    if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
    if (document.body.classList.contains("quick-search-open")) return;

    if (e.key === "f" || e.key === "F") {
      toggleFitWidth();
      return;
    }
    if (e.key === "m" || e.key === "M") {
      setMode(reader.dataset.mode === "single" ? "strip" : "single");
      return;
    }
    if (e.key === "h" || e.key === "H") {
      toggleHud();
      return;
    }

    if (reader.dataset.mode === "single") {
      if (e.key === "ArrowRight" || e.key === " " || e.key === "d" || e.key === "D") {
        e.preventDefault();
        if (currentIdx < total - 1) showSinglePage(currentIdx + 1, true);
      } else if (e.key === "ArrowLeft" || e.key === "a" || e.key === "A") {
        e.preventDefault();
        if (currentIdx > 0) showSinglePage(currentIdx - 1, true);
      }
    }
  });

  // Track visible page in strip mode
  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver(
      (entries) => {
        if (reader.dataset.mode !== "strip") return;
        entries.forEach((en) => {
          if (en.isIntersecting) {
            const num = parseInt(en.target.dataset.num || "1", 10);
            if (num - 1 !== currentIdx) {
              currentIdx = Math.max(0, num - 1);
              updateProgress(num, true);
            }
          }
        });
      },
      { threshold: 0.35 }
    );
    imgs.forEach((img) => io.observe(img));
  }

  // Tap-to-toggle HUD (strip) or tap zones (single: left=prev, center=HUD, right=next)
  reader.addEventListener("click", (e) => {
    if (reader.dataset.mode === "strip") {
      toggleHud();
      return;
    }
    const rect = reader.getBoundingClientRect();
    const ratio = (e.clientX - rect.left) / Math.max(1, rect.width);
    if (ratio < 0.33) {
      if (currentIdx > 0) showSinglePage(currentIdx - 1, true);
    } else if (ratio > 0.67) {
      if (currentIdx < total - 1) showSinglePage(currentIdx + 1, true);
    } else {
      toggleHud();
    }
  });

  // Touch swipe navigation in single mode
  let touchStartX = 0;
  let touchStartY = 0;
  reader.addEventListener(
    "touchstart",
    (e) => {
      if (e.touches.length !== 1) return;
      touchStartX = e.touches[0].clientX;
      touchStartY = e.touches[0].clientY;
    },
    { passive: true }
  );

  reader.addEventListener(
    "touchend",
    (e) => {
      if (reader.dataset.mode !== "single" || e.changedTouches.length !== 1) return;
      const dx = e.changedTouches[0].clientX - touchStartX;
      const dy = e.changedTouches[0].clientY - touchStartY;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.4) {
        if (dx < 0 && currentIdx < total - 1) {
          showSinglePage(currentIdx + 1, true);
        } else if (dx > 0 && currentIdx > 0) {
          showSinglePage(currentIdx - 1, true);
        }
      }
    },
    { passive: true }
  );

  // Initial progress
  updateProgress(currentIdx + 1, false);
})();
