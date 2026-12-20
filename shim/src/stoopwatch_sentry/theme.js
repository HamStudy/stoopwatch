/** Read the native page's public appearance; never change Sentry state or styles. */
export function inheritedTheme(win) {
  try {
    const source = win.opener && !win.opener.closed ? win.opener : win.parent !== win ? win.parent : null;
    if (!source || source.location.origin !== win.location.origin) return null;
    const doc = source.document;
    const chosen = doc.documentElement.dataset.theme;
    if (["light", "dark"].includes(chosen)) return {theme: chosen, document: doc};
    const scheme = doc.querySelector('meta[name="color-scheme"]')?.content;
    if (["light", "dark"].includes(scheme)) return {theme: scheme, document: doc};
    for (const theme of ["light", "dark"]) {
      if (doc.body?.classList.contains(`theme-${theme}`)) return {theme, document: doc};
    }
  } catch { /* A detached or cross-origin opener cannot provide appearance. */ }
  return null;
}

export function installTheme(doc = document, win = window) {
  const media = win.matchMedia("(prefers-color-scheme: dark)");
  let observer = null, observedDocument = null;
  const update = () => {
    const source = inheritedTheme(win);
    const theme = source?.theme || (media.matches ? "dark" : "light");
    doc.documentElement.dataset.theme = theme;
    if (observedDocument !== source?.document) {
      observer?.disconnect(); observer = null; observedDocument = source?.document || null;
    }
    if (source && !observer) {
      observer = new win.MutationObserver(update);
      observer.observe(source.document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});
      if (source.document.head) observer.observe(source.document.head, {attributes: true, childList: true, subtree: true, attributeFilter: ["content"]});
      if (source.document.body) observer.observe(source.document.body, {attributes: true, attributeFilter: ["class"]});
    }
  };
  const pause = () => { observer?.disconnect(); observer = null; observedDocument = null; };
  media.addEventListener("change", update);
  win.addEventListener("focus", update); win.addEventListener("pageshow", update); win.addEventListener("pagehide", pause);
  update();
  return () => {
    pause(); media.removeEventListener("change", update);
    win.removeEventListener("focus", update); win.removeEventListener("pageshow", update); win.removeEventListener("pagehide", pause);
  };
}

if (typeof document !== "undefined") installTheme();
