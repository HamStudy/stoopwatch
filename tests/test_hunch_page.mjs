import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {createHash} from "node:crypto";

const asset = name => readFileSync(new URL(`../shim/src/stoopwatch_sentry/${name}`, import.meta.url), "utf8");
const moduleUrl = source => `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
const modelUrl = moduleUrl(asset("hunch-model.js"));
const {HunchApi, HunchError, PendingAction, hunchState, setupState, isActive, needsPolling, runIdentity} = await import(modelUrl);
const {HunchPage} = await import(new URL("../shim/src/stoopwatch_sentry/hunch.js", import.meta.url));
const {issueLocation, installLauncher, nativeSeerScope, installScopeNavigation} = await import(moduleUrl(asset("launcher-module.js")));
const report = {summary: "Observed failure", diagnosis: "Verified cause", confidence: "likely", evidence: [{id: "E1", source: "repository:file", observation: "Actual evidence"}], proposed_fix: ["Proposed fix"], unknowns: []};
const state = (changes = {}) => ({run_id: 19, revision: 3, status: "completed", current_stage: "investigate", owner_user_id: 7, brief_available: true, can_cancel: false, can_refine: true, delivery_pending: false, report, ...changes});
const response = value => ({autofix: {run_id: value.run_id, sentry_run_id: "native-id", blocks: [{artifacts: [{key: "hunch", data: value}]}]}});
const setup = {ready: true, can_write: true, settings_url: "/stoopwatch/org/projects/project/settings/", problems: []};

test("native report artifact is used intact, including failed-stage saved evidence", () => {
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
  const failed = hunchState({autofix: {run_id: null, sentry_run_id: "native-failed", status: "error", blocks: [], stoopwatch: {mirror_pending: false, mirror_failed: true, message: "Start failed", owner_user_id: 7}}});
  assert.equal(failed.status, undefined); assert.equal(isActive(failed), false); assert.equal(needsPolling(failed), false);
  const acknowledgedFailure = hunchState({autofix: {run_id: 19, sentry_run_id: "native-acknowledged", status: "error", blocks: [], stoopwatch: {mirror_pending: false, mirror_failed: true, message: "Mirror flush failed"}}});
  assert.equal(acknowledgedFailure.run_id, undefined); assert.equal(acknowledgedFailure.revision, undefined); assert.equal(acknowledgedFailure.mirror_failed, true);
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
  assert.equal(calls[1].options.headers.Accept, "text/markdown");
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
  const win = {crypto: {randomUUID: () => "uuid"}, setTimeout: () => 1, clearTimeout() {}, location: {origin: "http://fixture"}, confirm: () => false};
  const page = new HunchPage({dataset: {userId: "7"}, ownerDocument: document}, win, api);
  page.setup = setup; page.state = state(); page.loaded = true;
  page.renderReport = value => {page.renderedReport = value;};
  return {page, node, win};
}

test("readonly viewers retain saved report/download but cannot start, refine or cancel", () => {
  const {page, node} = pageFixture(); page.setup = {...setup, can_write: false}; page.render();
  assert.equal(node("start").disabled, true); assert.equal(node("refine").disabled, true); assert.equal(node("instruction-field").hidden, true);
  assert.equal(node("download").hidden, false); assert.equal(node("download").disabled, false); assert.deepEqual(page.renderedReport, report);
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
  assert.equal(node("start").disabled, false); assert.equal(node("status").textContent, "Delivery failed");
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

test("launcher owns only its host, follows SPA route/toolbar replacement, and respects blocked popups", () => {
  let callback, nextFrame, opened, prevented = false;
  const events = new Map();
  const makeNode = () => ({attributes: {}, isConnected: false, children: [], setAttribute(key, value) {this.attributes[key] = value;},
    addEventListener(type, fn) {this[type] = fn;}, append(...children) {for (const child of children) {child.parentNode = this; child.isConnected = true; this.children.push(child);}},
    querySelector(selector) {return selector === "button" ? {} : this.children.find(child => child.tag === "a");},
    attachShadow() {this.shadowRoot = makeNode(); return this.shadowRoot;}, remove() {this.isConnected = false; this.removed = true;}});
  let toolbar = makeNode();
  const doc = {body: {}, getElementById: () => null, querySelectorAll: () => [toolbar], createElement: tag => Object.assign(makeNode(), {tag}), removeEventListener() {}};
  const win = {location: {pathname: "/organizations/team/issues/71/"}, MutationObserver: class {constructor(fn) {callback = fn;} observe() {} disconnect() {}},
    requestAnimationFrame(fn) {nextFrame = fn; return 1;}, cancelAnimationFrame() {}, addEventListener(type, fn) {events.set(type, fn);}, removeEventListener(type) {events.delete(type);},
    open(url) {opened = url; return null;}};
  const cleanup = installLauncher(doc, win); nextFrame();
  assert.equal(installLauncher(doc, win), cleanup);
  const host = toolbar.children[0], link = host.shadowRoot.querySelector("a"); assert.equal(link.href, "/stoopwatch/team/issues/71/");
  link.click({button: 0, preventDefault() {prevented = true;}}); assert.equal(opened, link.href); assert.equal(prevented, false);
  win.open = () => ({focus() {}}); link.click({button: 0, preventDefault() {prevented = true;}}); assert.equal(prevented, true);
  toolbar = makeNode(); win.location.pathname = "/organizations/team/issues/72/"; callback(); nextFrame();
  assert.equal(toolbar.children[0], host); assert.equal(link.href, "/stoopwatch/team/issues/72/");
  win.location.pathname = "/organizations/team/issues/"; events.get("popstate")(); nextFrame(); assert.equal(host.removed, true);
  cleanup(); assert.equal(events.size, 0);
});

test("launcher can load from the stock head before body exists and cleans up its ready listener", () => {
  const events = new Map(); let observed = 0, frames = 0;
  const doc = {body: null, getElementById: () => null, addEventListener(type, callback) {events.set(type, callback);}, removeEventListener(type) {events.delete(type);}};
  const win = {MutationObserver: class {observe(body) {assert.ok(body); observed++;} disconnect() {}},
    requestAnimationFrame() {frames++; return 1;}, cancelAnimationFrame() {}, addEventListener() {}, removeEventListener() {}};
  const cleanup = installLauncher(doc, win); assert.equal(observed, 0); assert.equal(frames, 0);
  doc.body = {}; events.get("DOMContentLoaded")(); assert.equal(observed, 1); assert.equal(frames, 1);
  cleanup(); assert.equal(events.size, 0);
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
