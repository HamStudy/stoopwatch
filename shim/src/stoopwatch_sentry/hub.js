/** Read-only organization navigation; all run mutations stay in the native issue UI. */
export function nativeIssueUrl(organization, issueId) {
  if (!/^[0-9]+$/.test(String(issueId))) throw new Error("Sentry returned an invalid issue identifier.");
  const base = `/organizations/${encodeURIComponent(organization)}/issues/${issueId}/autofix/`;
  return base;
}

export function savedRunUrl(organization, issueId, runId) {
  if (!/^[0-9]+$/.test(String(issueId)) || typeof runId !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(runId)) {
    throw new Error("Sentry returned an invalid investigation identifier.");
  }
  return `/stoopwatch/${encodeURIComponent(organization)}/issues/${issueId}/?run=${encodeURIComponent(runId)}`;
}

export function projectSettingsUrl(organization, projectId) {
  if (!/^[0-9]+$/.test(String(projectId))) throw new Error("Sentry returned an invalid project identifier.");
  return `/stoopwatch/${encodeURIComponent(organization)}/projects/${projectId}/settings/`;
}

export function paginationLinks(header, endpoint, origin) {
  const result = {previous: null, next: null}, base = new URL(endpoint, origin);
  for (const part of (header || "").split(",")) {
    const match = /<([^>]+)>;\s*rel="(previous|next)";\s*results="true"/.exec(part);
    if (!match) continue;
    try {
      const url = new URL(match[1], origin);
      if (url.origin === base.origin && url.pathname === base.pathname) result[match[2]] = url.pathname + url.search;
    } catch { /* Ignore invalid pagination URLs; records are still usable. */ }
  }
  return result;
}

export class HubApi {
  constructor(origin, fetcher = globalThis.fetch) { this.origin = origin; this.fetcher = fetcher; }
  async list(url, endpoint, signal) {
    const target = new URL(url, this.origin), base = new URL(endpoint, this.origin);
    if (target.origin !== this.origin || target.pathname !== base.pathname) throw new Error("Invalid Sentry collection URL.");
    const response = await this.fetcher.call(globalThis, target.pathname + target.search, {
      credentials: "same-origin", headers: {Accept: "application/json"}, signal,
    });
    if (!response.ok) {
      const error = new Error(response.status === 401 || response.status === 403
        ? "Your Sentry session or permissions no longer allow this view. Sign in again or check your access."
        : `Sentry could not load this list (HTTP ${response.status}). Retry or check the service logs.`);
      error.status = response.status; throw error;
    }
    let items;
    try { items = await response.json(); } catch { throw new Error("Sentry returned an unreadable list. Refresh to retry."); }
    if (!Array.isArray(items)) throw new Error("Sentry returned an unreadable list. Refresh to retry.");
    return {items, pages: paginationLinks(response.headers.get("Link"), endpoint, this.origin)};
  }
}

export class HunchHub {
  constructor(root, win = window, api = new HubApi(win.location.origin)) {
    this.root = root; this.doc = root.ownerDocument; this.win = win; this.api = api;
    this.organization = root.dataset.organization;
    this.collections = Object.fromEntries(["runs", "issues", "projects"].map(name => [name, {
      endpoint: root.dataset[name], url: root.dataset[name], pages: {}, request: null,
    }]));
  }
  node(id) { return this.doc.getElementById(id); }
  element(tag, className, text) {
    const node = this.doc.createElement(tag); if (className) node.className = className;
    if (text !== undefined) node.textContent = text; return node;
  }
  link(text, href, className) { const node = this.element("a", className, text); node.href = href; return node; }
  async load(name, url = this.collections[name].url) {
    const collection = this.collections[name]; collection.request?.abort();
    const controller = new AbortController(); collection.request = controller; collection.url = url;
    this.node(`${name}-error`).hidden = true; this.node(`${name}-status`).textContent = "Loading…";
    this.node(`${name}-list`).replaceChildren(); this.setPages(name, {});
    try {
      const result = await this.api.list(url, collection.endpoint, controller.signal);
      if (controller.signal.aborted) return;
      for (const item of result.items) this.node(`${name}-list`).append(this.row(name, item));
      this.node(`${name}-status`).textContent = result.items.length ? "" : {
        runs: "No Hunch investigations are available yet. Choose an issue below to begin.",
        issues: "No accessible issues match this search.", projects: "No accessible projects match this search.",
      }[name];
      this.setPages(name, result.pages);
    } catch (error) {
      if (controller.signal.aborted) return;
      this.node(`${name}-list`).replaceChildren();
      this.node(`${name}-status`).textContent = "";
      this.node(`${name}-error`).textContent = error instanceof Error ? error.message : "The list could not be loaded. Retry to check its current state.";
      this.node(`${name}-error`).hidden = false;
      console.warn(`Hunch: ${name} list could not load.`, {status: error.status || 0});
    } finally { if (collection.request === controller) collection.request = null; }
  }
  setPages(name, pages) {
    this.collections[name].pages = pages;
    for (const direction of ["previous", "next"]) {
      const button = this.root.querySelector(`[data-page="${name}:${direction}"]`);
      button.disabled = !pages[direction];
    }
  }
  row(name, item) {
    const row = this.element("li"), main = this.element("div", "result-main"), actions = this.element("div", "result-actions");
    const projectId = name === "projects" ? item.id : name === "runs" ? item.projectId : item.project?.id;
    const settings = projectId ? projectSettingsUrl(this.organization, projectId) : null;
    if (name === "projects") {
      main.append(this.link(item.slug || item.name || `Project ${item.id}`, settings, "result-title"));
      main.append(this.element("p", "result-meta", item.name && item.name !== item.slug ? item.name : "Models, repositories, skills and tools"));
    } else {
      const issueId = name === "runs" ? item.groupId : item.id;
      const title = item.title || item.shortId || `Issue ${issueId}`;
      main.append(this.link(title, (name === "runs" ? savedRunUrl(this.organization, issueId, item.id) : nativeIssueUrl(this.organization, issueId)), "result-title"));
      const parts = [name === "runs" ? `Issue ${issueId}` : item.shortId, name === "issues" ? item.project?.slug : null].filter(Boolean);
      const timestamp = name === "runs" ? item.lastTriggeredAt : item.lastSeen;
      const date = new Date(typeof timestamp === "string" ? timestamp : Number.NaN);
      if (!Number.isNaN(date.valueOf())) parts.push(`${name === "runs" ? "Last run" : "Last seen"} ${date.toLocaleString()}`);
      main.append(this.element("p", "result-meta", parts.join(" · ")));
    }
    if (settings) actions.append(this.link("Project settings →", settings));
    row.append(main, actions); return row;
  }
  search(name) {
    const query = this.node(`${name}-query`).value.trim(), url = new URL(this.collections[name].endpoint, this.win.location.origin);
    if (query) url.searchParams.set("query", query);
    return this.load(name, url.pathname + url.search);
  }
  start() {
    this.node("back-to-sentry").href = `/organizations/${encodeURIComponent(this.organization)}/issues/`;
    for (const name of ["issues", "projects"]) this.node(`${name}-search`).addEventListener("submit", event => {
      event.preventDefault(); void this.search(name);
    });
    this.root.addEventListener("click", event => {
      const button = event.target.closest("button"); if (!button || !this.root.contains(button) || button.disabled) return;
      if (button.dataset.refresh) void this.load(button.dataset.refresh);
      if (button.dataset.page) {
        const [name, direction] = button.dataset.page.split(":");
        const url = this.collections[name].pages[direction]; if (url) void this.load(name, url);
      }
    });
    this.win.addEventListener("pagehide", () => { for (const value of Object.values(this.collections)) value.request?.abort(); });
    return Promise.allSettled(Object.keys(this.collections).map(name => this.load(name)));
  }
}

if (typeof document !== "undefined") {
  const root = document.getElementById("hunch-hub");
  if (root) void new HunchHub(root).start();
}
