(function () {
  const reader = document.getElementById("reader");
  if (!reader) return;
  const imgs = [...reader.querySelectorAll(".reader-img")];

  const setMode = (mode) => {
    if (mode === "single") {
      imgs.forEach((img, i) => img.style.display = i === 0 ? "block" : "none");
      reader.dataset.mode = "single";
      reader.dataset.idx = "0";
    } else {
      imgs.forEach(img => img.style.display = "block");
      reader.dataset.mode = "strip";
    }
  };

  document.getElementById("modeStrip")?.addEventListener("click", () => setMode("strip"));
  document.getElementById("modeSingle")?.addEventListener("click", () => setMode("single"));
  document.getElementById("fitWidth")?.addEventListener("click", () => reader.classList.toggle("fit-width"));

  // Keyboard navigation
  document.addEventListener("keydown", (e) => {
    if (reader.dataset.mode === "single") {
      let idx = parseInt(reader.dataset.idx || "0", 10);
      if (e.key === "ArrowRight" || e.key === " ") {
        if (idx < imgs.length - 1) { imgs[idx].style.display="none"; idx++; imgs[idx].style.display="block"; reader.dataset.idx=idx; }
      } else if (e.key === "ArrowLeft") {
        if (idx > 0) { imgs[idx].style.display="none"; idx--; imgs[idx].style.display="block"; reader.dataset.idx=idx; }
      }
    }
  });

  // Update current page indicator on scroll (strip mode)
  const cur = document.getElementById("curPage");
  const io = new IntersectionObserver((entries) => {
    entries.forEach(en => {
      if (en.isIntersecting && cur) cur.textContent = en.target.dataset.num;
    });
  }, { threshold: 0.5 });
  imgs.forEach(img => io.observe(img));

  // Click to advance in single mode
  reader.addEventListener("click", (e) => {
    if (reader.dataset.mode !== "single") return;
    const rect = reader.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const ev = new KeyboardEvent("keydown", { key: x > rect.width / 2 ? "ArrowRight" : "ArrowLeft" });
    document.dispatchEvent(ev);
  });
})();
