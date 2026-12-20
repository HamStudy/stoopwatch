import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {createHash} from "node:crypto";

const asset = name => readFileSync(new URL(`../shim/src/stoopwatch_sentry/${name}`, import.meta.url), "utf8");
const moduleUrl = source => `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
const modelUrl = moduleUrl(asset("hunch-model.js"));
const {HunchApi, HunchError, PendingAction, hunchState, setupState, isActive, needsPolling, runIdentity} = await import(modelUrl);
const {HunchPage, copyMarkdown} = await import(new URL("../shim/src/stoopwatch_sentry/hunch.js", import.meta.url));
const {issueLocation, installLauncher, nativeSeerScope, installScopeNavigation} = await import(moduleUrl(asset("launcher-module.js")));
const report = {summary: "Observed failure", diagnosis: "Verified cause", confidence: "likely", evidence: [{id: "E1", source: "repository:file", observation: "Actual evidence"}], proposed_fix: ["Proposed fix"], unknowns: []};
const state = (changes = {}) => ({run_id: 19, revision: 3, status: "completed", current_stage: "investigate", owner_user_id: 7, brief_available: true, can_cancel: false, can_refine: true, delivery_pending: false, report, ...changes});
const response = value => ({autofix: {run_id: value.run_id, sentry_run_id: "native-id", blocks: [], stoopwatch: value}});
const setup = {ready: true, can_write: true, settings_url: "/stoopwatch/org/projects/project/settings/", problems: []};

test("owned state extension is used intact, including failed-stage saved evidence", () => {
  const value = state({status: "failed", error: {kind: "provider_error", message: "Provider rejected response"}});
  const parsed = hunchState(response(value));
  assert.deepEqual(parsed.report, report); assert.equal(parsed.error.kind, "provider_error");
  assert.equal(parsed.sentry_run_id, "native-id"); assert.equal(hunchState({autofix: null}), null);
  assert.throws(() => hunchState({autofix: {blocks: []}}), /no readable Hunch/);
  assert.throws(() => hunchState(response({...value, revision: -1})), /no readable Hunch/);
});

test("pending and failed native admission have no fabricated Hunch run or revision", () => {
  const pending = hunchState({autofix: {run_id: null, sentry_run_id: "native-pending", status: "processing", blocks: [], stoopwatch: {mirror_pending: true, mirror_failed: false, message: "Starting", owner_user_id: 7}}});
  assert.equal(pending.run_id, undefined); assert.equal(pending.revision, undefined); assert.equal(isActive(pending), true); assert.equal(needsPolling(pending), true);
  assert.equal(runIdentity(pending), "native-pending");
  const failed = hunchState({autofix: null, stoopwatch: {sentry_run_id: "native-failed", mirror_failed: true, message: "Start failed"}});
  assert.equal(failed.status, undefined); assert.equal(isActive(failed), false); assert.equal(needsPolling(failed), false);
  assert.equal(failed.run_id, undefined); assert.equal(failed.revision, undefined); assert.equal(failed.mirror_failed, true);
});

test("a missing service state retains its identity without a fabricated report or revision", () => {
  const missing = hunchState({autofix: null, stoopwatch: {sentry_run_id: "native-missing", state_missing: true, message: "Saved state is unavailable. Start a new investigation."}});
  assert.equal(missing.state_missing, true); assert.equal(runIdentity(missing), "native-missing");
  assert.equal(missing.run_id, undefined); assert.equal(missing.revision, undefined); assert.equal(missing.report, undefined);
  assert.equal(isActive(missing), false); assert.equal(needsPolling(missing), false);
  assert.throws(() => hunchState({autofix: null, stoopwatch: {state_missing: true}}), /unreadable investigation/);
});

test("setup requires explicit readiness and permissions; terminal delivery still polls", () => {
  assert.deepEqual(setupState({stoopwatch: setup}), setup);
  assert.throws(() => setupState({ready: true}), /setup is unavailable/);
  assert.equal(needsPolling(state()), false); assert.equal(needsPolling(state({delivery_pending: true})), true);
});

test("continuation retries retain their request key until context, revision or acceptance changes", () => {
  let counter = 0; const action = new PendingAction(() => `id-${++counter}`);
  const body = action.body("refine", state(), " Context ");
  assert.deepEqual(body, {step: "solution", user_context: "Context", run_id: 19, hunch_request_id: "id-1", hunch_expected_revision: 3});
  assert.deepEqual(action.body("refine", state(), " Context "), body);
  assert.equal(action.body("refine", state({revision: 4}), "Context").hunch_request_id, "id-2");
  action.accepted(); assert.equal(action.body("refine", state({revision: 4}), "Context").hunch_request_id, "id-3");
  assert.equal(action.body("refine", state({revision: 4}), "New context").hunch_request_id, "id-4");
});

test("new investigations use stock admission identity; retry and cancel bind current run revision", () => {
  const action = new PendingAction(() => "uuid");
  assert.deepEqual(action.body("start", state(), ""), {step: "root_cause"});
  assert.deepEqual(action.body("cancel", state(), ""), {run_id: 19, request_id: "uuid", expected_revision: 3});
  assert.equal(action.body("retry", state({current_stage: "refine"}), "").step, "solution");
});

test("transport uses native endpoint, browser session and native CSRF; markdown is explicit", async () => {
  const calls = [];
  const api = new HunchApi({api: "/native/", extras: "/extras/", csrf: "csrf"}, async function(url, options) {
    assert.equal(this, globalThis); calls.push({url, options});
    return {ok: true, status: 200, headers: new Headers({"Content-Type": "text/markdown"}), text: async () => "# Brief", json: async () => ({run_id: 19})};
  });
  await api.start({step: "root_cause"}); assert.equal(await api.brief(19), "# Brief");
  assert.equal(calls[0].url, "/native/?mode=explorer"); assert.equal(calls[0].options.credentials, "same-origin");
  assert.equal(calls[0].options.headers["X-CSRFToken"], "csrf"); assert.deepEqual(JSON.parse(calls[1].options.body), {run_id: 19});
  assert.equal(calls[1].options.headers.Accept, "text/markdown, application/json");
});

test("transport distinguishes conflicts, permissions and uncertain admission without leaking response HTML", async () => {
  for (const [status, match] of [[409, /changed elsewhere/], [403, /permissions/], [503, /Gateway failed/]]) {
    const api = new HunchApi({}, async () => ({ok: false, status, json: async () => ({message: "Gateway failed"})}));
    await assert.rejects(api.request("/", {method: "POST", body: {}}), error => error.status === status && match.test(error.message) && error.uncertain === (status >= 500));
  }
  const api = new HunchApi({}, async () => ({ok: true, status: 200, json: async () => { throw new Error("<html>private failure</html>"); }}));
  await assert.rejects(api.request("/", {method: "POST"}), error => error.uncertain && !error.message.includes("private"));
});

function pageFixture(api = {}) {
  const nodes = new Map();
  const node = id => { if (!nodes.has(id)) nodes.set(id, {value: "Context remains", textContent: "", hidden: false, disabled: false, dataset: {}, replaceChildren() {}, append() {}}); return nodes.get(id); };
  const document = {hidden: false, getElementById: node, createElement: () => ({set textContent(value) {this.text = value;}, append() {}})};
  const win = {crypto: {randomUUID: () => "uuid"}, setTimeout: () => 1, clearTimeout() {}, location: {origin: "http://fixture", href: "http://fixture/stoopwatch/org/issues/71/"}, history: {replaceState() {}}, confirm: () => false};
  const page = new HunchPage({dataset: {userId: "7"}, ownerDocument: document}, win, api);
  page.setup = setup; page.state = state(); page.loaded = true;
  page.renderReport = value => {page.renderedReport = value;};
  return {page, node, win};
}

test("readonly viewers retain saved report/download but cannot start, refine or cancel", () => {
  const {page, node} = pageFixture(); page.setup = {...setup, can_write: false}; page.render();
  assert.equal(node("start").disabled, true); assert.equal(node("refine").disabled, true); assert.equal(node("instruction-field").hidden, true);
  assert.equal(node("download").hidden, false); assert.equal(node("download").disabled, false); assert.deepEqual(page.renderedReport, report);
  assert.equal(node("copy").hidden, false); assert.equal(node("copy").disabled, false);
});

test("failed refinement preserves completed findings with clear saved-report and failure notices", () => {
  const {page, node} = pageFixture(); page.state = state({status: "failed", current_stage: "refine", error: {message: "Model request failed"}}); page.render();
  assert.equal(node("saved-report").hidden, false); assert.equal(node("run-error").textContent, "Model request failed");
  assert.equal(node("retry").hidden, false); assert.deepEqual(page.renderedReport, report);
  page.currentUser = 8; page.render(); assert.equal(node("retry").hidden, true);
});

test("native outbox pending blocks mutations and failed admission exposes a new investigation", () => {
  const {page, node} = pageFixture(); page.state = {mirror_pending: true, mirror_failed: false, message: "Starting"}; page.render();
  assert.equal(node("start").disabled, true); assert.equal(node("status").textContent, "Starting"); assert.equal(node("download").hidden, true);
  page.state = {mirror_pending: false, mirror_failed: true, message: "Delivery failed"}; page.render();
  assert.equal(node("start").disabled, false); assert.equal(node("status").textContent, "Investigation could not be started");
  assert.equal(node("run-error").textContent, "Delivery failed");
});


test("lost start response is polled, never automatically resubmitted, and requires consent to repeat", async () => {
  let posts = 0;
  const {page, node} = pageFixture({start: async () => {posts++; throw new HunchError("Connection interrupted", 0, true);}, setup: async () => setup, state: async () => state()});
  await page.perform("start"); assert.equal(posts, 1); assert.ok(page.uncertainStart.checked);
  assert.equal(node("instruction").value, "Context remains");
  await page.perform("start"); assert.equal(posts, 1);
  page.api.state = async () => state({run_id: 20}); await page.refresh();
  assert.equal(page.uncertainStart, null);
});

test("permission revocation clears cached evidence and stops actions", async () => {
  const {page, node} = pageFixture({setup: async () => setup, state: async () => {throw new HunchError("Permission revoked", 403);}});
  await page.refresh(); assert.equal(page.state, null); assert.equal(page.renderedReport, null); assert.equal(node("start").disabled, true);
});

test("missing backend state allows an explicit fresh investigation without continuing or replacing its report", async () => {
  const missingId = "11111111-1111-4111-8111-111111111111", acceptedId = "22222222-2222-4222-8222-222222222222";
  const missing = hunchState({autofix: null, stoopwatch: {state_missing: true, sentry_run_id: missingId, message: "Saved state is unavailable; a new investigation makes new model calls."}});
  const calls = []; let current = missing;
  const {page, node} = pageFixture({setup: async () => setup, state: async () => current,
    start: async body => {calls.push(body); current = state({sentry_run_id: acceptedId, run_id: 20, status: "running"}); return {sentry_run_id: acceptedId};}});
  page.selectedRun = missingId;
  await page.refresh();
  assert.equal(calls.length, 0); assert.equal(node("start").disabled, false); assert.equal(node("start").textContent, "New investigation");
  assert.equal(node("next-title").textContent, "Start a new investigation");
  assert.equal(node("run-error").textContent, missing.message); assert.equal(page.renderedReport, null);
  assert.equal(node("download").hidden, true); assert.equal(node("refine").hidden, true); assert.equal(node("retry").hidden, true);
  assert.equal(page.selectedRun, missingId);
  await page.perform("start");
  assert.deepEqual(calls, [{step: "root_cause", user_context: "Context remains"}]);
  assert.equal(page.selectedRun, acceptedId); assert.equal(page.awaitingRun, null);
});

test("missing state does not bypass readiness or write access", async () => {
  for (const unavailable of [{...setup, ready: false}, {...setup, can_write: false}]) {
    const {page, node} = pageFixture({setup: async () => unavailable,
      state: async () => ({state_missing: true, sentry_run_id: "missing", message: "Unavailable"})});
    await page.refresh(); assert.equal(node("start").disabled, true);
  }
});

test("unclassified missing routes and transient failures cannot be mistaken for missing run recovery", async () => {
  for (const status of [401, 403, 404, 502]) {
    const {page, node} = pageFixture({setup: async () => setup, state: async () => {throw new HunchError("Cannot read current state", status);}});
    await page.refresh(); assert.equal(node("start").disabled, true); assert.equal(page.loaded, false);
  }
});

test("concurrent refresh callers share one read and settings refresh preserves draft context", async () => {
  let reads = 0, release;
  const delayed = new Promise(resolve => {release = resolve;});
  const {page, node} = pageFixture({setup: async () => setup, state: async () => {reads++; await delayed; return state();}});
  const first = page.refresh(), second = page.refresh(); release(); await Promise.all([first, second]);
  assert.equal(reads, 1); assert.equal(node("instruction").value, "Context remains");
});

test("launcher resolves ordinary issue routes and preserves org and issue across tabs", () => {
  assert.deepEqual(issueLocation("/organizations/team/issues/71/events/"), {organization: "team", issue: "71", href: "/stoopwatch/team/issues/71/"});
  assert.equal(issueLocation("/organizations/team/issues/"), null);
  assert.equal(issueLocation("/settings/team/"), null);
});

function launcherFixture({navigation = true, body = true} = {}) {
  const handlers = new Map(), frames = [], callbacks = new Map(); let opened = null;
  const events = target => ({addEventListener(name, fn) {handlers.set(`${target}:${name}:${handlers.size}`, fn);}, removeEventListener(name, fn) {for (const [key, value] of handlers) if (key.startsWith(`${target}:${name}:`) && value === fn) handlers.delete(key);}});
  const node = tag => ({tag, attributes: {}, isConnected: false, children: [], setAttribute(key, value) {this.attributes[key] = value;},
    addEventListener(name, fn) {this[name] = fn;}, append(...items) {for (const item of items) {item.parentNode = this; item.isConnected = true; this.children.push(item);}},
    replaceChildren(...items) {this.children = []; this.append(...items);}, getElementById(id) {for (const item of this.children) {if (item.id === id) return item; const found = item.getElementById?.(id); if (found) return found;} return null;},
    attachShadow() {this.shadowRoot = node("shadow"); return this.shadowRoot;}, remove() {this.isConnected = false; this.removed = true;}});
  const doc = {body: body ? node("body") : null, getElementById: () => null, createElement: node, ...events("doc")};
  const win = {__initialData: {isAuthenticated: true, sentryMode: "SELF_HOSTED", stoopwatch: {nativeSeerScope: true}},
    location: {origin: "https://fixture", pathname: "/organizations/team/issues/71/", search: "", href: "https://fixture/organizations/team/issues/71/", reload() {callbacks.set("reload", true);}},
    MutationObserver: class {constructor(fn) {callbacks.set("mutation", fn);} observe() {callbacks.set("observed", true);} disconnect() {}},
    requestAnimationFrame(fn) {frames.push(fn); return frames.length;}, cancelAnimationFrame() {}, ...events("win"),
    fetch: async () => ({ok: true, json: async () => ({stoopwatch: setup})}), open(url) {opened = url; return null;}};
  if (navigation) win.navigation = events("navigation");
  const emit = (target, name) => {for (const [key, fn] of [...handlers]) if (key.startsWith(`${target}:${name}:`)) fn();};
  return {doc, win, handlers, callbacks, frames, node, emit, opened: () => opened, flush: () => {while (frames.length) frames.shift()();}};
}

test("launcher mounts owned body UI and tracks URL events without native DOM inspection", () => {
  const fixture = launcherFixture(), {doc, win, flush, emit} = fixture;
  const cleanup = installLauncher(doc, win); flush();
  assert.equal(installLauncher(doc, win), cleanup);
  const host = doc.body.children[0], link = host.shadowRoot.getElementById("tools");
  assert.equal(link.href, "/stoopwatch/team/issues/71/"); assert.equal(fixture.callbacks.has("observed"), false);
  let prevented = false;
  link.click({button: 0, preventDefault() {prevented = true;}}); assert.equal(fixture.opened(), link.href); assert.equal(prevented, false);
  win.open = () => ({focus() {}}); link.click({button: 0, preventDefault() {prevented = true;}}); assert.equal(prevented, true);
  win.location.pathname = "/organizations/team/issues/72/"; win.location.href = "https://fixture/organizations/team/issues/72/";
  emit("navigation", "currententrychange"); flush(); assert.equal(link.href, "/stoopwatch/team/issues/72/");
  assert.equal(doc.body.children.length, 1);
  cleanup(); assert.equal(host.removed, true); assert.equal(fixture.handlers.size, 0);
});

test("legacy route observation reads only URLs and waits for body", () => {
  const fixture = launcherFixture({navigation: false, body: false});
  const cleanup = installLauncher(fixture.doc, fixture.win);
  assert.equal(fixture.callbacks.has("observed"), false); assert.equal(fixture.frames.length, 0);
  fixture.doc.body = fixture.node("body"); fixture.emit("doc", "DOMContentLoaded"); fixture.flush();
  assert.equal(fixture.callbacks.get("observed"), true);
  fixture.callbacks.get("mutation")(); assert.equal(fixture.frames.length, 0, "Unchanged URL never schedules native DOM work");
  cleanup(); assert.equal(fixture.handlers.size, 0);
});

test("report fields use the shared safe Markdown renderer while source IDs and commands remain literal", () => {
  const nodes = [];
  const makeNode = tag => ({tag, children: [], append(child) {this.children.push(child);}, replaceChildren() {this.children = [];}});
  const target = makeNode("div"), fields = {report: target, findings: {}, confidence: {}};
  const page = Object.create(HunchPage.prototype);
  page.el = id => fields[id]; page.text = (id, value) => {fields[id].textContent = value;};
  page.doc = {createElement(tag) {const node = makeNode(tag); nodes.push(node); return node;}};
  page.markdown = (target, value) => {target.markdown = value;};
  page.renderReport({...report, summary: "<img src=x onerror=steal()>", verification_commands: ["rm -rf / # proposed text only"]});
  assert.ok(nodes.some(node => node.markdown === "<img src=x onerror=steal()>"));
  assert.ok(nodes.some(node => node.tag === "code" && node.textContent === "repository:file"));
  assert.ok(nodes.some(node => node.tag === "pre" && node.textContent === "rm -rf / # proposed text only"));
  assert.equal(nodes.some(node => ["img", "script"].includes(node.tag)), false);
});

const {inheritedTheme, installTheme} = await import(new URL("../shim/src/stoopwatch_sentry/theme.js", import.meta.url));

test("appearance reads the native opener's color scheme without modifying its document", () => {
  const source = {documentElement: {dataset: {}}, querySelector: () => ({content: "dark"}), body: {classList: {contains: () => false}}};
  const win = {location: {origin: "http://fixture"}, opener: {closed: false, location: {origin: "http://fixture"}, document: source}};
  assert.deepEqual(inheritedTheme(win), {theme: "dark", document: source});
  assert.deepEqual(source.documentElement.dataset, {});
  win.opener.location.origin = "https://other-host"; assert.equal(inheritedTheme(win), null);
  Object.defineProperty(win.opener, "location", {get() {throw new Error("Cross-origin access");}});
  assert.equal(inheritedTheme(win), null);
});

test("direct-open pages follow system appearance and remove listeners on cleanup", () => {
  const listeners = new Map(); const events = new Map();
  const media = {matches: false, addEventListener(name, callback) {listeners.set(name, callback);}, removeEventListener(name) {listeners.delete(name);}};
  const doc = {documentElement: {dataset: {}}};
  const win = {location: {origin: "http://fixture"}, opener: null, matchMedia: () => media,
    addEventListener(name, callback) {events.set(name, callback);}, removeEventListener(name) {events.delete(name);}};
  win.parent = win;
  const cleanup = installTheme(doc, win); assert.equal(doc.documentElement.dataset.theme, "light");
  media.matches = true; listeners.get("change")(); assert.equal(doc.documentElement.dataset.theme, "dark");
  cleanup(); assert.equal(listeners.size, 0); assert.equal(events.size, 0);
});

test("vendored presentation libraries match their pinned distribution hashes and carry licenses", () => {
  const manifest = JSON.parse(asset("vendor-manifest.json"));
  assert.deepEqual(manifest.map(item => item.package).sort(), ["dompurify", "marked"]);
  for (const item of manifest) {
    assert.equal(createHash("sha256").update(asset(item.asset)).digest("hex"), item.sha256);
    assert.ok(asset(item.license).includes("Copyright") || asset(item.license).includes("Apache License"));
  }
});


test("native browser scope respects first diagnostics value and leaves other routes alone", () => {
  assert.equal(nativeSeerScope("/organizations/team/issues/71/autofix/"), true);
  assert.equal(nativeSeerScope("/organizations/team/issues/71/", "?stoopwatchDiagnostics=1&stoopwatchDiagnostics=0"), false);
  assert.equal(nativeSeerScope("/organizations/team/issues/71/", "?stoopwatchDiagnostics=&stoopwatchDiagnostics=1"), true);
  assert.equal(nativeSeerScope("/settings/team/seer/"), false);
});

test("scope navigation refreshes programmatic route changes and shim-owned destinations", () => {
  const events = new Map(); let reloads = 0;
  const doc = {addEventListener(name, fn) {events.set(name, fn);}, removeEventListener(name) {events.delete(name);}};
  const win = {__initialData: {isAuthenticated: true, sentryMode: "SELF_HOSTED", stoopwatch: {nativeSeerScope: true}},
    location: {pathname: "/organizations/team/issues/71/", search: "", reload() {reloads++;}},
    addEventListener(name, fn) {events.set(name, fn);}, removeEventListener(name) {events.delete(name);}};
  const cleanup = installScopeNavigation(doc, win);
  assert.equal(cleanup.check(), false);
  win.location.pathname = "/organizations/team/issues/";
  assert.equal(cleanup.check(), true); assert.equal(reloads, 1);
  win.location.pathname = "/organizations/team/seer/automations/new/";
  assert.equal(cleanup.check(), true); assert.equal(reloads, 2);
  cleanup(); assert.equal(events.size, 0);
});

test("anonymous and pending native setup documents do not enter scope-reload loops", () => {
  for (const config of [
    {sentryMode: "SELF_HOSTED", isAuthenticated: false},
    {sentryMode: "SELF_HOSTED", isAuthenticated: true, user: {isSuperuser: true}, needsUpgrade: true},
    {sentryMode: "SELF_HOSTED", isAuthenticated: true, user: {isSuperuser: true}, shouldShowBeaconConsentPrompt: true},
  ]) assert.equal(installScopeNavigation({}, {__initialData: config}).check, undefined);
});

test("customer-domain issue paths derive scope only from Sentry bootstrap identity", () => {
  const config = {customerDomain: {subdomain: "team"}};
  assert.deepEqual(issueLocation("/issues/71/autofix/", config), {organization: "team", issue: "71", href: "/stoopwatch/team/issues/71/"});
  assert.equal(nativeSeerScope("/issues/71/autofix/", "", config), true);
  assert.equal(issueLocation("/issues/71/autofix/"), null);
});

test("saved-run transport forwards exact native UUID instead of silently showing latest", async () => {
  const calls = [];
  const api = new HunchApi({api: "/native/", selectedRun: "c4f417fe-7a90-44d1-a36f-cd15342b0ab1"}, async url => {
    calls.push(url); return {ok: true, json: async () => response(state())};
  });
  await api.state();
  assert.equal(calls[0], "/native/?mode=explorer&sentry_run_id=c4f417fe-7a90-44d1-a36f-cd15342b0ab1");
});

test("only a typed missing-state response can recover an explicitly selected run", async () => {
  const selectedRun = "c4f417fe-7a90-44d1-a36f-cd15342b0ab1", calls = [];
  let code = "investigation_state_missing";
  const api = new HunchApi({api: "/native/", selectedRun}, async url => {
    calls.push(url); return {ok: false, status: 404, json: async () => ({detail: "Saved state is unavailable", code, sentry_run_id: selectedRun})};
  });
  assert.deepEqual(await api.state(), {state_missing: true, sentry_run_id: selectedRun, message: "Saved state is unavailable"});
  assert.equal(calls.length, 1, "Recovery never falls back to another run");
  code = "investigation_state_mismatch";
  assert.deepEqual(await api.state(), {state_mismatch: true, sentry_run_id: selectedRun, message: "Saved state is unavailable"});
  await assert.rejects(api.state({latest: true}), error => error.status === 404);
  code = "not_found";
  await assert.rejects(api.state(), error => error.status === 404);
});


test("handoff state stays readable and retries the packaging stage without a new investigation", () => {
  const value = state({current_stage: "handoff", status: "failed"});
  assert.equal(hunchState(response(value)).current_stage, "handoff");
  assert.equal(new PendingAction(() => "uuid").body("retry", value, "").step, "code_changes");
});


test("lost admission from a saved run checks latest identity without replaying the command", async () => {
  const oldId = "11111111-1111-4111-8111-111111111111", latestId = "22222222-2222-4222-8222-222222222222", acceptedId = "33333333-3333-4333-8333-333333333333";
  let posts = 0, current = latestId; const reads = [];
  const {page, win} = pageFixture({
    start: async () => {posts++; throw new HunchError("Connection interrupted", 0, true);}, setup: async () => setup,
    state: async options => {reads.push(options); return state({sentry_run_id: options?.latest ? current : oldId});},
  });
  page.selectedRun = oldId; page.state = state({sentry_run_id: oldId});
  await page.perform("start");
  assert.equal(posts, 1); assert.equal(page.uncertainStart.previousRun, latestId); assert.ok(page.uncertainStart.checked);
  assert.deepEqual(reads, [{latest: true}, {latest: true}]);
  let replaced; win.history.replaceState = (_data, _title, url) => {replaced = url;};
  current = acceptedId; await page.refresh();
  assert.equal(page.uncertainStart, null); assert.equal(page.api.selectedRun, acceptedId);
  assert.equal(new URL(replaced).searchParams.get("run"), acceptedId); assert.equal(posts, 1);
});


test("Copy Markdown exports the complete authorized report, including content absent from the visible summary", async () => {
  const complete = "# Complete hunch.md\n\n## Exact repository pins\ncommit: 123\n\n## Detailed evidence\n" + "Full report evidence. ".repeat(5000);
  const calls = [], copied = [];
  const api = new HunchApi({api:"/native/", extras:"/extras/", csrf:"csrf"}, async (url, options) => {
    calls.push({url, options});
    return {ok:true, status:200, headers:new Headers({"Content-Type":"text/markdown; charset=utf-8"}), text:async()=>complete};
  });
  const {page, node, win} = pageFixture(api);
  win.navigator = {clipboard:{writeText:async text=>copied.push(text)}};
  page.render(); await page.perform("copy");
  assert.deepEqual(copied, [complete]);
  assert.equal(calls.length, 1); assert.equal(calls[0].url, "/extras/brief/");
  assert.equal(calls[0].options.method, "POST"); assert.equal(calls[0].options.credentials, "same-origin");
  assert.equal(calls[0].options.headers["X-CSRFToken"], "csrf");
  assert.deepEqual(JSON.parse(calls[0].options.body), {run_id:19});
  assert.equal(node("copy-status").textContent, "Full Markdown report copied.");
  assert.equal(node("instruction").value, "Context remains");
});

test("clipboard activation begins immediately but receives data only after the authorized export resolves", async () => {
  const events = []; let release;
  const exported = new Promise(resolve=>{release=resolve;});
  const win = {Blob, ClipboardItem:class {constructor(data) {this.data=data;}}, navigator:{clipboard:{write:async items=>{
    events.push("clipboard opened"); const blob=await items[0].data["text/plain"];
    events.push(await blob.text()); assert.equal(blob.type, "text/plain");
  }}}};
  const copying = copyMarkdown(win, ()=>{events.push("authorized export requested");return exported;});
  assert.deepEqual(events, ["clipboard opened"]);
  await Promise.resolve(); assert.deepEqual(events, ["clipboard opened", "authorized export requested"]);
  release("# Complete report"); await copying;
  assert.deepEqual(events, ["clipboard opened", "authorized export requested", "# Complete report"]);
});

test("clipboard denial preserves download and never reports a successful copy", async () => {
  const {page, node, win} = pageFixture({brief:async()=>"# Authorized report"});
  win.navigator={clipboard:{writeText:async()=>{throw new Error("Permission denied");}}};
  page.render(); await page.perform("copy");
  assert.match(node("error").textContent, /Allow clipboard access.*Download report/);
  assert.equal(node("copy-status").hidden, true); assert.equal(page.copyMessage, "");
  assert.equal(node("download").disabled, false); assert.equal(page.busy, false);
});

test("export authorization failure cannot copy cached visible findings", async () => {
  let writes=0;
  const denied=new HunchError("Permission revoked",403);
  const {page, node, win}=pageFixture({brief:async()=>{throw denied;},setup:async()=>setup,state:async()=>{throw denied;}});
  win.navigator={clipboard:{writeText:async()=>{writes++;}}};
  page.render(); await page.perform("copy");
  assert.equal(writes,0); assert.equal(page.state,null); assert.equal(node("copy").hidden,true);
  assert.equal(page.copyMessage, "");
});

test("promise-based clipboard path preserves export errors even if the browser also refuses", async () => {
  const denied=new HunchError("Permission revoked",403);
  const win={Blob, ClipboardItem:class {constructor(data){this.data=data;}},navigator:{clipboard:{write(){throw new Error("Blocked");}}}};
  await assert.rejects(copyMarkdown(win,async()=>{throw denied;}),error=>error===denied);
});

test("copy is available for a prior completed brief during refinement, but not missing state", async () => {
  const calls=[], copied=[];
  const {page,node,win}=pageFixture({brief:async run=>{calls.push(run);return "# Previous completed brief";}});
  win.navigator={clipboard:{writeText:async text=>copied.push(text)}};
  page.state=state({status:"running",current_stage:"refine"}); page.render();
  assert.equal(node("copy").disabled,false); assert.equal(node("saved-report").hidden,false);
  await page.perform("copy"); assert.deepEqual(copied,["# Previous completed brief"]);
  page.state={state_missing:true,sentry_run_id:"missing",message:"Unavailable"}; page.render();
  assert.equal(node("copy").hidden,true); await page.perform("copy"); assert.deepEqual(calls,[19]);
});

test("unsupported clipboard directs the user to download without fetching or false success", async () => {
  let fetched=false;
  await assert.rejects(copyMarkdown({},async()=>{fetched=true;return "# Report";}),/Download report/);
  assert.equal(fetched,false);
  assert.match(asset("hunch.html"), /Latest findings<\/h2>.*id="copy"[^>]*>Copy Markdown<\/button>/);
  assert.match(asset("hunch.html"), /id="download"[^>]*>Download report<\/button>/);
});

test("a rejected report export shows an error without attempting a file download", async () => {
  let downloads = 0;
  const {page, node, win} = pageFixture({brief: async () => {throw new HunchError("The report export is unavailable.", 406);}});
  win.URL = {createObjectURL() {downloads++; throw new Error("An unsuccessful export must not create a download");}};
  page.render();
  await page.perform("download");
  assert.equal(downloads, 0);
  assert.equal(node("error").textContent, "The report export is unavailable.");
  assert.equal(node("error").hidden, false);
  assert.equal(node("download").disabled, false);
  assert.equal(page.busy, false);
});
