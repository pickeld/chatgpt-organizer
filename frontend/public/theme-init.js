// Apply the saved theme before first paint to avoid a flash (kept external so a strict CSP still allows it).
(function () {
  try {
    var t = localStorage.getItem("organizer.theme") || "system";
    var dark = t === "dark" || (t === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
    document.documentElement.classList.toggle("dark", dark);
  } catch (e) {
    /* storage unavailable: fall back to light */
  }
})();
