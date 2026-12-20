/** Owned extension UI. Native React components, stores and network APIs stay intact. */
const installed = new WeakMap();
const issue = pathname => /^\/organizations\/([^/]+)\/issues\/([0-9]+)(?:\/.*)?$/.exec(pathname);
const ordinaryClick = event => event.button === 0 && !event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey;

export function installNativeEnhancements(doc = document, win = window) {
  if (installed.has(doc)) return installed.get(doc);
  const config = win.__initialData;
  if (config?.sentryMode !== "SELF_HOSTED") return () => {};
  const adapted = config.stoopwatch?.nativeSeerScope === true;
  const params = new URLSearchParams(win.location.search);
  let notice = null, observer = null, closed = false, frame = null, health = [];
  let setup = null, setupIssue = null, setupRequest = null;
  const settingsUrl = () => {
    try {
      const target = new URL(setup?.settings_url, win.location.origin);
      return target.origin === win.location.origin && target.pathname.startsWith("/stoopwatch/") ? target.href : null;
    } catch { return null; }
  };
  const renderSetup = () => {
    const target = notice?.shadowRoot.getElementById("setup");
    if (!target) return;
    target.replaceChildren();
    if (setup?.ready !== false) return;
    const message = doc.createElement("p"); message.setAttribute("role", "status");
    message.textContent = "Configure Hunch for this project before starting analysis. ";
    const href = settingsUrl();
    if (href) {
      const link = doc.createElement("a"); link.href = href; link.textContent = "Open Hunch settings";
      link.addEventListener("click", event => { if (ordinaryClick(event)) popup(href, event, "stoopwatch-settings"); });
      message.append(link);
    }
    target.append(message);
  };
  const loadSetup = scope => {
    const key = scope && `${scope[1]}/${scope[2]}`;
    if (!adapted || !key || key === setupIssue) return;
    setupIssue = key; setup = null; setupRequest?.abort(); renderSetup();
    const controller = new AbortController(); setupRequest = controller;
    win.fetch(`/api/0/organizations/${scope[1]}/issues/${scope[2]}/autofix/setup/`,
      {credentials: "same-origin", headers: {Accept: "application/json"}, signal: controller.signal})
      .then(response => { if (!response.ok) throw new Error("setup_failed"); return response.json(); })
      .then(data => { if (!closed && !controller.signal.aborted) { setup = data.stoopwatch; renderSetup(); } })
      .catch(() => { if (!closed && !controller.signal.aborted) console.warn("Stoopwatch: Hunch readiness could not be checked. Open Hunch tools for details."); });
  };
  const renderHealth = () => {
    const target = notice?.shadowRoot.getElementById("health");
    if (!target) return;
    target.replaceChildren();
    for (const problem of health) {
      if (typeof problem.message !== "string") continue;
      const alert = doc.createElement("p"); alert.textContent = problem.message;
      alert.setAttribute("role", problem.severity === "critical" ? "alert" : "status");
      try {
        const url = new URL(problem.url, win.location.origin);
        if (typeof problem.url === "string" && ["http:", "https:"].includes(url.protocol) && !url.username && !url.password) {
          const link = doc.createElement("a"); link.href = url.href; link.textContent = " More details";
          link.target = "_blank"; link.rel = "noopener noreferrer"; alert.append(link);
        }
      } catch { /* Health text remains useful without a valid URL. */ }
      target.append(alert);
    }
  };
  const popup = (url, event, name) => {
    event.preventDefault(); event.stopImmediatePropagation();
    const opened = win.open(url, name, "popup,width=1100,height=850");
    if (opened) opened.focus(); else win.location.assign(url);
  };
  const click = event => {
    if (!ordinaryClick(event)) return;
    const link = event.target?.closest?.("a[href]");
    if (link) {
      const target = new URL(link.href, win.location.href);
      const main = /^\/organizations\/([^/]+)\/seer\/(?:automations(?:\/.*)?)?$/.exec(target.pathname);
      if (target.origin === win.location.origin && main) {
        popup(`/stoopwatch/${main[1]}/`, event, `stoopwatch-${main[1]}`);
        return;
      }
      if (target.origin === win.location.origin && /^\/settings\/[^/]+\/(?:seer(?:\/.*)?|projects\/[^/]+\/seer(?:\/.*)?)$/.test(target.pathname)) {
        popup(target.href, event, "stoopwatch-settings"); return;
      }
    }
    const scope = issue(win.location.pathname), button = event.target?.closest?.("button");
    if (!scope || !button || !adapted) return;
    const label = button.textContent.trim();
    if (label === "Start Analysis" && setupIssue === `${scope[1]}/${scope[2]}` && setup?.ready === false && settingsUrl()) {
      popup(settingsUrl(), event, "stoopwatch-settings"); return;
    }
    // Native analysis and proposed-fix actions are deliberately left intact.
    // Hunch's output at the coding boundary is a handoff, not a fabricated patch.
    if (/^(?:Yes, |Nevermind, )?(?:write a code fix|write the code|make code changes|draft a PR)$/i.test(label)) {
      popup(`/stoopwatch/${scope[1]}/issues/${scope[2]}/?handoff=1`, event, `stoopwatch-hunch-${scope[1]}-${scope[2]}`);
    } else if (label === "Unminify Code") {
      const target = new URL(win.location.href);
      target.searchParams.set("stoopwatchDiagnostics", "1");
      popup(target.href, event, `stoopwatch-diagnostics-${scope[2]}`);
    }
  };
  const sync = () => {
    frame = null;
    if (closed || !doc.body) return;
    loadSetup(issue(win.location.pathname));
    if (!adapted && params.get("stoopwatchDiagnostics") !== "1") return;
    if (!notice?.isConnected) {
      const anchor = doc.querySelector('[role="banner"]');
      if (!anchor) return;
      notice = doc.createElement("aside"); notice.dataset.stoopwatchNotice = "";
      notice.setAttribute("aria-label", "Hunch provider information");
      const root = notice.attachShadow({mode: "open"});
      const style = doc.createElement("link"); style.rel = "stylesheet"; style.href = "/stoopwatch/assets/launcher.css";
      const text = doc.createElement("span");
      text.textContent = adapted
        ? "Hunch by Stoopwatch investigates and proposes a fix. Code actions open the handoff for your coding agent."
        : "Self-hosted Sentry diagnostics. Select Unminify Code on the frame you want to inspect; wizard commands use your self-hosted configuration.";
      const alerts = doc.createElement("div"); alerts.id = "health"; alerts.setAttribute("role", "status");
      const configuration = doc.createElement("div"); configuration.id = "setup";
      root.append(style, text, configuration, alerts); anchor.after(notice);
      renderHealth(); renderSetup();
    }
  };
  const schedule = () => { if (frame === null) frame = win.requestAnimationFrame(sync); };
  const ready = () => {
    observer = new win.MutationObserver(schedule);
    observer.observe(doc.body, {childList: true, subtree: true}); sync();
    if (adapted) win.fetch("/api/0/internal/health/", {credentials: "same-origin", headers: {Accept: "application/json"}})
      .then(response => { if (!response.ok) throw new Error("health_request_failed"); return response.json(); })
      .then(data => {
        if (closed) return;
        health = Array.isArray(data?.problems) ? data.problems : [];
        renderHealth();
      }).catch(() => { if (!closed) console.warn("Stoopwatch: Sentry health status could not be loaded."); });
  };
  // Register before the boundary navigator; native Seer opens its Hunch hub.
  doc.addEventListener("click", click, true);
  const refresh = () => { setupIssue = null; schedule(); };
  win.addEventListener("focus", refresh);
  if (doc.body) ready(); else doc.addEventListener("DOMContentLoaded", ready, {once: true});
  const cleanup = () => {
    closed = true; setupRequest?.abort(); observer?.disconnect(); notice?.remove();
    if (frame !== null) win.cancelAnimationFrame(frame);
    doc.removeEventListener("click", click, true); doc.removeEventListener("DOMContentLoaded", ready);
    win.removeEventListener("focus", refresh);
    installed.delete(doc);
  };
  installed.set(doc, cleanup); return cleanup;
}
