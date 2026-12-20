/** Owns one launcher node. No Sentry configuration, React internals or browser APIs are replaced. */
const installations = new WeakMap();
export function issueLocation(pathname) {
  const match = /^\/organizations\/([^/]+)\/issues\/([0-9]+)(?:\/.*)?$/.exec(pathname);
  if (!match) return null;
  return {organization: match[1], issue: match[2], href: `/organizations/${match[1]}/issues/${match[2]}/autofix/`};
}

export function installLauncher(doc = document, win = window) {
  if (installations.has(doc)) return installations.get(doc);
  if (doc.getElementById("hunch-app")) return () => {};
  let host = null, frame = null, warned = false;
  // Sentry 26.11's issue header exposes its action bar as role=banner. This is
  // deliberately a small, version-tested DOM contract, not a React extension.
  const findToolbar = () => [...doc.querySelectorAll('[role="banner"]')].find(node => node.querySelector("button"));
  const sync = () => {
    frame = null;
    const route = issueLocation(win.location.pathname), toolbar = route && findToolbar();
    if (!toolbar) {
      host?.remove(); host = null;
      return;
    }
    if (!host?.isConnected) {
      host = doc.createElement("span");
      host.setAttribute("data-stoopwatch-launcher", "");
      const root = host.attachShadow({mode: "open"});
      const style = doc.createElement("link");
      style.rel = "stylesheet"; style.href = "/stoopwatch/assets/launcher.css";
      const link = doc.createElement("a");
      link.textContent = "Hunch";
      link.setAttribute("aria-label", "Open Hunch investigation");
      link.title = "Investigate this issue with Hunch by Stoopwatch";
      link.addEventListener("click", event => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
        const current = issueLocation(win.location.pathname);
        if (!current) return;
        const popup = win.open(current.href, `stoopwatch-hunch-${current.organization}-${current.issue}`, "popup,width=1100,height=850");
        if (popup) { event.preventDefault(); popup.focus(); }
        // A blocked popup keeps the ordinary link usable in this tab.
      });
      root.append(style, link);
      toolbar.append(host);
    } else if (host.parentNode !== toolbar) toolbar.append(host);
    host.shadowRoot.querySelector("a").href = route.href;
    warned = false;
  };
  const schedule = () => {
    if (frame === null) frame = win.requestAnimationFrame(() => {
      try { sync(); } catch {
        if (!warned) { console.error("Stoopwatch: the Hunch launcher could not attach to this issue."); warned = true; }
      }
    });
  };
  const observer = new win.MutationObserver(schedule);
  const observe = () => { if (doc.body) { observer.observe(doc.body, {childList: true, subtree: true}); schedule(); } };
  const pause = () => { observer.disconnect(); if (frame !== null) win.cancelAnimationFrame(frame); frame = null; };
  if (doc.body) observe();
  else doc.addEventListener("DOMContentLoaded", observe, {once: true});
  win.addEventListener("popstate", schedule);
  win.addEventListener("pageshow", observe);
  win.addEventListener("pagehide", pause);
  const cleanup = () => {
    pause(); host?.remove();
    doc.removeEventListener("DOMContentLoaded", observe);
    win.removeEventListener("popstate", schedule);
    win.removeEventListener("pageshow", observe);
    win.removeEventListener("pagehide", pause);
    installations.delete(doc);
  };
  installations.set(doc, cleanup);
  return cleanup;
}
