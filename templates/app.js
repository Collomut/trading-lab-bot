(() => {
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const source = input instanceof Request ? input : null;
    const url = new URL(source ? source.url : input, location.href);
    const method = (init?.method || source?.method || "GET").toUpperCase();
    if (url.origin !== location.origin || ["GET", "HEAD", "OPTIONS"].includes(method)) {
      return nativeFetch(input, init);
    }
    const name = location.protocol === "https:" ? "__Host-dashboard_csrf=" : "dashboard_csrf=";
    const cookie = document.cookie.split("; ").find(value => value.startsWith(name));
    if (!cookie) return nativeFetch(input, init);
    const headers = new Headers(init?.headers || source?.headers);
    headers.set("X-CSRF-Token", cookie.slice(name.length));
    return nativeFetch(input, { ...init, headers, mode: "same-origin" });
  };
  const logout = document.querySelector("[data-dashboard-logout]");
  logout?.addEventListener("click", async () => {
    logout.disabled = true;
    try {
      const response = await fetch("/logout", { method: "POST" });
      if (!response.ok) throw new Error("Sign-out failed");
      location.assign("/");
    } catch {
      logout.textContent = "Retry sign-out";
      logout.disabled = false;
    }
  });
  const storageKey = 'trading-lab-theme';
  const root = document.documentElement;
  const buttons = [...document.querySelectorAll('[data-theme-toggle]')];
  let savedTheme = 'light';
  try {
    const stored = localStorage.getItem(storageKey);
    if (stored === 'dark' || stored === 'light') savedTheme = stored;
  } catch (_) {}

  const applyTheme = (theme) => {
    root.dataset.theme = theme;
    const nextTheme = theme === 'dark' ? 'light' : 'dark';
    for (const button of buttons) {
      button.setAttribute('aria-label', `Switch to ${nextTheme} mode`);
      const label = button.querySelector('[data-theme-label]');
      if (label) label.textContent = `${nextTheme[0].toUpperCase()}${nextTheme.slice(1)} mode`;
    }
  };

  applyTheme(savedTheme);
  for (const button of buttons) {
    button.addEventListener('click', () => {
      const theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
      applyTheme(theme);
      try { localStorage.setItem(storageKey, theme); } catch (_) {}
    });
  }

  for (const link of document.querySelectorAll('[data-live-switch]')) {
    link.addEventListener('click', (event) => {
      const accepted = window.confirm(
        'Open Live trading?\nReal money is at risk. Orders remain locked until setup and checks are complete.'
      );
      if (!accepted) event.preventDefault();
    });
  }

  // Shimmer only placeholders that have not received their first real value.
  const placeholders = [...document.querySelectorAll('[data-skeleton]')];
  for (const item of placeholders) item.dataset.skeletonInitial = item.textContent.trim();
  const clearLoadedPlaceholder = (records) => {
    for (const record of records) {
      const target = record.target.nodeType === Node.ELEMENT_NODE
        ? record.target
        : record.target.parentElement;
      const item = target?.closest?.('[data-skeleton]');
      if (item && item.textContent.trim() !== item.dataset.skeletonInitial) {
        item.removeAttribute('data-skeleton');
        item.removeAttribute('aria-busy');
      }
    }
  };
  if (placeholders.length && document.body) {
    const observer = new MutationObserver(clearLoadedPlaceholder);
    observer.observe(document.body, { childList: true, characterData: true, subtree: true });
  }
})();
