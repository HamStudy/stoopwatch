/** Owned UI loaded through Sentry's INJECTED_SCRIPT_ASSETS extension. */
const installations = new WeakMap();
const ordinaryClick = event => event.button === 0 && !event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey;

// Sentry uses organization-less URLs on customer domains. Read its published
// bootstrap identity rather than guessing an organization from the hostname.
export function scopedPath(pathname, config = {}) {
  const organization = config.customerDomain?.subdomain;
  return typeof organization === "string" && organization && /^\/(?:issues|seer)(?:\/|$)/.test(pathname)
    ? `/organizations/${encodeURIComponent(organization)}${pathname}` : pathname;
}
export function issueLocation(pathname, config) {
  const match = /^\/organizations\/([^/]+)\/issues\/([0-9]+)(?:\/.*)?$/.exec(scopedPath(pathname, config));
  return match ? {organization: match[1], issue: match[2], href: `/stoopwatch/${match[1]}/issues/${match[2]}/`} : null;
}
export function nativeSeerScope(pathname, search = "", config) {
  return new URLSearchParams(search).get("stoopwatchDiagnostics") !== "1" &&
    /^\/organizations\/[^/]+\/(?:issues\/[0-9]+(?:\/.*)?|seer(?:\/.*)?)$/.test(scopedPath(pathname, config));
}
function ownedPath(pathname, config) {
  return /^\/(?:organizations\/[^/]+\/seer\/(?:automations(?:\/.*)?)?|settings\/[^/]+\/(?:seer(?:\/.*)?|projects\/[^/]+\/seer(?:\/.*)?))$/.test(scopedPath(pathname, config));
}

// ConfigStore is initialized once per document. A real navigation across the
// scoped bootstrap boundary preserves the server's truthful mode elsewhere.
// This listens to standard URL events; it never replaces history, fetch or React.
export function installScopeNavigation(doc, win) {
  const initial = win.__initialData;
  if (!initial || initial.isAuthenticated !== true || initial.sentryMode !== "SELF_HOSTED") return () => {};
  if (initial.user?.isSuperuser && (initial.needsUpgrade || initial.shouldShowBeaconConsentPrompt)) return () => {};
  const originalScope = Boolean(initial.stoopwatch?.nativeSeerScope);
  const differs = (pathname, search) => nativeSeerScope(pathname, search, initial) !== originalScope;
  const click = event => {
    if (event.defaultPrevented || !ordinaryClick(event)) return;
    const link = event.target?.closest?.("a[href]");
    if (!link || link.download || (link.target && link.target !== "_self")) return;
    const url = new URL(link.href, win.location.href);
    if (url.origin !== win.location.origin || (!differs(url.pathname, url.search) && !ownedPath(url.pathname, initial))) return;
    event.preventDefault(); event.stopImmediatePropagation();
    url.pathname = scopedPath(url.pathname, initial);
    win.location.assign(url.href);
  };
  const check = () => {
    if (differs(win.location.pathname, win.location.search) || ownedPath(win.location.pathname, initial)) {
      const normalized = scopedPath(win.location.pathname, initial);
      if (ownedPath(win.location.pathname, initial) && normalized !== win.location.pathname) {
        const destination = new URL(win.location.href); destination.pathname = normalized;
        win.location.replace(destination.href);
      } else win.location.reload();
      return true;
    }
    return false;
  };
  doc.addEventListener("click", click, true);
  win.addEventListener("popstate", check);
  const cleanup = () => { doc.removeEventListener("click", click, true); win.removeEventListener("popstate", check); };
  cleanup.check = check;
  return cleanup;
}

export function installLauncher(doc = document, win = window) {
  if (installations.has(doc)) return installations.get(doc);
  if (doc.getElementById("hunch-app") || doc.getElementById("hunch-hub")) return () => {};
  const config = win.__initialData;
  if (config?.sentryMode !== "SELF_HOSTED" || config.isAuthenticated !== true) return () => {};
  const stopNavigation = installScopeNavigation(doc, win);
  let host = null, frame = null, observer = null, closed = false, request = null;
  let scopeKey = null, setup = null, health = [], loadedHealth = false, previousUrl = null;
  const popup = (url, event, name) => {
    if (!ordinaryClick(event)) return;
    const opened = win.open(url, name, "popup,width=1100,height=850");
    if (opened) {event.preventDefault(); opened.focus();}
  };
  const safeSettingsUrl = () => {
    if (typeof setup?.settings_url !== "string") return null;
    try {
      const url = new URL(setup.settings_url, win.location.origin);
      return url.origin === win.location.origin && url.pathname.startsWith("/stoopwatch/") ? url.href : null;
    } catch { return null; }
  };
  const render = () => {
    if (!host) return;
    const root = host.shadowRoot, target = root.getElementById("setup"), alerts = root.getElementById("health");
    target.replaceChildren(); alerts.replaceChildren();
    const href = safeSettingsUrl();
    if (href) {
      const link = doc.createElement("a"); link.href = href; link.textContent = "Project settings";
      link.addEventListener("click", event => popup(href, event, "stoopwatch-settings")); target.append(link);
    }
    if (setup?.ready === false) {
      root.getElementById("details").open = true;
      const message = doc.createElement("p"); message.textContent = "Configure Hunch for this project before starting analysis.";
      message.setAttribute("role", "status"); target.append(message);
    }
    for (const problem of health) {
      if (typeof problem.message !== "string") continue;
      const message = doc.createElement("p"); message.textContent = problem.message;
      message.setAttribute("role", problem.severity === "critical" ? "alert" : "status");
      try {
        const url = new URL(problem.url, win.location.origin);
        if (typeof problem.url === "string" && ["http:", "https:"].includes(url.protocol) && !url.username && !url.password) {
          const link = doc.createElement("a"); link.href = url.href; link.textContent = " More details";
          link.target = "_blank"; link.rel = "noopener noreferrer"; message.append(link);
        }
      } catch { /* Keep the health message even if its optional link is invalid. */ }
      alerts.append(message);
    }
  };
  const load = route => {
    const key = `${route.organization}/${route.issue}`;
    if (scopeKey === key) return;
    scopeKey = key; setup = null; request?.abort(); render();
    const controller = new AbortController(); request = controller;
    win.fetch(`/api/0/organizations/${route.organization}/issues/${route.issue}/autofix/setup/`,
      {credentials: "same-origin", headers: {Accept: "application/json"}, signal: controller.signal})
      .then(response => {if (!response.ok) throw new Error("setup_failed"); return response.json();})
      .then(data => {if (!closed && !controller.signal.aborted) {setup = data.stoopwatch; render();}})
      .catch(() => {if (!closed && !controller.signal.aborted) console.warn("Stoopwatch: Hunch readiness could not be checked. Open Hunch tools for details.");});
    if (!loadedHealth && config.stoopwatch?.nativeSeerScope) {
      loadedHealth = true;
      win.fetch("/api/0/internal/health/", {credentials: "same-origin", headers: {Accept: "application/json"}})
        .then(response => {if (!response.ok) throw new Error("health_failed"); return response.json();})
        .then(data => {if (!closed) {health = Array.isArray(data?.problems) ? data.problems : []; render();}})
        .catch(() => {if (!closed) console.warn("Stoopwatch: Sentry health status could not be loaded.");});
    }
  };
  const sync = () => {
    frame = null;
    if (closed || stopNavigation.check?.()) return;
    const route = issueLocation(win.location.pathname, config);
    if (!route || !doc.body) {host?.remove(); host = null; request?.abort(); scopeKey = null; return;}
    if (!host) {
      host = doc.createElement("aside"); host.setAttribute("data-stoopwatch-launcher", "");
      host.setAttribute("aria-label", "Hunch by Stoopwatch");
      const root = host.attachShadow({mode: "open"});
      const style = doc.createElement("link"); style.rel = "stylesheet"; style.href = "/stoopwatch/assets/launcher.css";
      const details = doc.createElement("details"), summary = doc.createElement("summary"), text = doc.createElement("p");
      details.id = "details"; summary.textContent = "Hunch by Stoopwatch";
      text.textContent = "Hunch investigates and proposes a fix. Code actions prepare a Markdown handoff for your coding agent.";
      const target = doc.createElement("div"); target.id = "setup";
      details.append(summary, text, target);
      const link = doc.createElement("a"); link.id = "tools"; link.textContent = "Hunch tools";
      link.setAttribute("aria-label", "Open Hunch investigation");
      link.addEventListener("click", event => {
        const current = issueLocation(win.location.pathname, config);
        if (current) popup(current.href, event, `stoopwatch-hunch-${current.organization}-${current.issue}`);
      });
      const diagnostics = doc.createElement("a"); diagnostics.id = "diagnostics"; diagnostics.textContent = "Self-hosted diagnostics";
      diagnostics.addEventListener("click", event => popup(diagnostics.href, event, `stoopwatch-diagnostics-${route.issue}`));
      const alerts = doc.createElement("div"); alerts.id = "health";
      root.append(style, details, link, diagnostics, alerts); doc.body.append(host);
    }
    host.shadowRoot.getElementById("tools").href = route.href;
    const diagnostics = new URL(win.location.href);
    diagnostics.pathname = diagnostics.pathname.replace(/\/autofix(?:\/.*)?$/, "/");
    diagnostics.searchParams.set("stoopwatchDiagnostics", "1");
    host.shadowRoot.getElementById("diagnostics").href = diagnostics.href;
    load(route);
  };
  const schedule = () => {
    if (frame === null) frame = win.requestAnimationFrame(() => {
      try {sync();} catch {console.error("Stoopwatch: the Hunch extension could not render.");}
    });
  };
  const changed = () => {
    const url = win.location.pathname + win.location.search;
    if (url !== previousUrl) {previousUrl = url; schedule();}
  };
  const ready = () => {
    if (win.navigation?.addEventListener) win.navigation.addEventListener("currententrychange", changed);
    else {
      // Older browsers have no event for pushState. Observe only URL changes;
      // no native element, label, hierarchy or React state is inspected.
      observer = new win.MutationObserver(changed);
      observer.observe(doc.body, {childList: true, subtree: true});
    }
    changed();
  };
  const refresh = () => {scopeKey = null; schedule();};
  win.addEventListener("popstate", changed); win.addEventListener("focus", refresh);
  if (doc.body) ready(); else doc.addEventListener("DOMContentLoaded", ready, {once: true});
  const cleanup = () => {
    closed = true; request?.abort(); observer?.disconnect(); stopNavigation(); host?.remove();
    if (frame !== null) win.cancelAnimationFrame(frame);
    win.navigation?.removeEventListener("currententrychange", changed);
    win.removeEventListener("popstate", changed); win.removeEventListener("focus", refresh);
    doc.removeEventListener("DOMContentLoaded", ready); installations.delete(doc);
  };
  installations.set(doc, cleanup); return cleanup;
}
