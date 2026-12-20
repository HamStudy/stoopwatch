/**
 * Real, UNMODIFIED compiled Sentry 26.11.0 UI, with synthetic local API responses.
 * This proves the native issue-page DOM/SPA launcher contract. It is not a full
 * installed-Sentry or real-model acceptance test. No container runtime is used.
 *
 * STOOPWATCH_SENTRY_ASSETS=/path/to/stock/src/sentry/static/sentry node tests/test_stock_sentry_browser.mjs
 * Install Playwright in your test environment, or set STOOPWATCH_PLAYWRIGHT_MODULE
 * to an existing Playwright index.mjs. No browser/product dependencies are bundled.
 */
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {readFileSync, readdirSync, statSync, existsSync, mkdirSync} from "node:fs";
import {createServer} from "node:http";
import path from "node:path";
import {fileURLToPath, pathToFileURL} from "node:url";

const assets = process.env.STOOPWATCH_SENTRY_ASSETS;
if (!assets) throw new Error("Set STOOPWATCH_SENTRY_ASSETS to pristine Sentry 26.11.0 static/sentry assets.");
const modulePath = process.env.STOOPWATCH_PLAYWRIGHT_MODULE;
const {chromium} = await import(modulePath ? pathToFileURL(modulePath).href : "playwright");
const root = fileURLToPath(new URL("../", import.meta.url));
const shim = path.join(root, "shim/src/stoopwatch_sentry");
const fixture = JSON.parse(readFileSync(new URL("stock_frontend_fixtures.json", import.meta.url), "utf8"));
const sha = value => createHash("sha256").update(value).digest("hex");
const distribution = path.join(assets, "dist");
const hashes = createHash("sha256");
const assetFiles = [];
function scan(directory) {
  for (const entry of readdirSync(directory, {withFileTypes: true})) {
    const filename = path.join(directory, entry.name);
    if (entry.isDirectory()) scan(filename);
    else if (entry.isFile()) assetFiles.push(filename);
    else throw new Error(`Stock assets must be regular files: ${filename}`);
  }
}
scan(distribution);
for (const filename of assetFiles.sort()) {
  hashes.update(path.relative(distribution, filename).split(path.sep).join("/") + "\0" + sha(readFileSync(filename)) + "\n");
}
assert.equal(assetFiles.length, 7897, "Unexpected native asset set; use the pinned stock image.");
assert.equal(hashes.digest("hex"), "e2c354be9dc81b2c196e5614346633cd50d966630ba3c7b5e87cb317c2a1f04d",
  "Native assets differ from the original stock image. This test must not use patched/rebuilt assets.");

const requests = [];
const unexpected = [];
const nativeCommands = [];
let runStarted = false, refined = false, handedOff = false, configured = true;
fixture.organization.features = ["autofix-page", "seer-added", "seer-primary-nav", "seer-automations", "scm-git-endpoint"];
let origin;
const settingsPath = "/stoopwatch/41/projects/4/settings/";
const markdown = "# Hunch browser fixture\n\nSynthetic evidence and proposed fix.\n";
const hunchArtifact = {run_id: 19, revision: 2, status: "completed", current_stage: "investigate",
  owner_user_id: 7, brief_available: true, can_cancel: false, can_refine: true, delivery_pending: false,
  report: {summary: "Synthetic evidence and proposed fix.", diagnosis: "The fixture deliberately supplies no production data.",
    confidence: "likely", proposed_fix: ["Verify the independently supplied assistant UI."]}};
const jsonCopy = value => JSON.parse(JSON.stringify(value));
function renderOwned(name, values) {
  let html = readFileSync(path.join(shim, name), "utf8");
  for (const [key, value] of Object.entries(values)) html = html.replaceAll(`@@${key}@@`, String(value));
  assert.ok(!html.includes("@@"), `Missing ${name} fixture placeholder`);
  return html;
}
function bootstrap(location = "/") {
  const target = new URL(location, origin), pathname = target.pathname;
  const config = jsonCopy(fixture.config);
  config.urlPrefix = origin;
  config.links = {sentryUrl: origin};
  if (target.searchParams.get("stoopwatchDiagnostics") !== "1" && /^\/organizations\/[^/]+\/(?:issues\/[0-9]+(?:\/.*)?|seer(?:\/.*)?)$/.test(pathname)) {
    config.isSelfHosted = false;
    config.stoopwatch = {provider: "hunch", actualIsSelfHosted: true, nativeSeerScope: true};
  }
  return config;
}
function issue(id = "71") {
  return {...jsonCopy(fixture.group), id, shortId: id === "71" ? "FIXTURE-1" : "FIXTURE-2",
    title: id === "71" ? "Fixture error" : "Second fixture error", project: fixture.project,
    permalink: `${origin}/organizations/fixture-org/issues/${id}/`};
}
const server = createServer((request, response) => {
  try {
  const url = new URL(request.url, origin);
  const route = url.pathname;
  const send = (body, type = "application/json", status = 200) => {
    response.writeHead(status, {"Content-Type": type, "Cache-Control": "no-store",
      ...(type === "text/html" ? {"Content-Security-Policy": "script-src 'nonce-fixture-csp' 'strict-dynamic'; worker-src 'self'; object-src 'none'; base-uri 'self'"} : {})});
    response.end(type === "application/json" ? JSON.stringify(body) : body);
  };
  const serve = (directory, relative) => {
    const filename = path.resolve(directory, relative);
    if (!filename.startsWith(path.resolve(directory) + path.sep) || !existsSync(filename) || !statSync(filename).isFile()) {
      unexpected.push(route);
      return send({missing: route}, "application/json", 404);
    }
    const type = filename.endsWith(".js") ? "text/javascript" : filename.endsWith(".css") ? "text/css"
      : filename.endsWith(".svg") ? "image/svg+xml" : "application/octet-stream";
    return send(readFileSync(filename), type);
  };
  if (route === "/service-worker.js") return serve(assets, "dist/entrypoints/service-worker.js");
  if (route.startsWith("/static/sentry/")) return serve(assets, route.slice("/static/sentry/".length));
  if (route.startsWith("/stoopwatch/assets/")) return serve(shim, route.slice("/stoopwatch/assets/".length));
  if (route.startsWith("/api/")) {
    requests.push(route);
    if (route === "/api/client-config/") return send(bootstrap(request.headers.referer || origin));
    if (route === "/api/0/organizations/fixture-org/") return send({...fixture.organization, links: {organizationUrl: origin, regionUrl: origin}});
    if (route === "/api/0/organizations/") return send([{...fixture.organization, links: {organizationUrl: origin, regionUrl: origin}}]);
    if (["/api/0/organizations/fixture-org/projects/", "/api/0/organizations/41/projects/"].includes(route)) return send([fixture.project]);
    if (route === "/api/0/projects/fixture-org/fixture-project/") return send(fixture.project);
    if (/\/organizations\/fixture-org\/issues\/[0-9]+\/$/.test(route)) return send(issue(route.split("/").at(-2)));
    if (["/api/0/organizations/fixture-org/issues/", "/api/0/organizations/41/issues/"].includes(route)) return send([issue(), issue("72")]);
    if (route.endsWith("/owners/")) return send({owners: [], rules: []});
    if (route.endsWith("/actionable-items/")) return send({errors: []});
    if (route.endsWith("/pull-requests/")) return send({pullRequests: [], latestOpenPr: null});
    if (route.endsWith("/events-stats/")) return send({data: [], start: 0, end: 0});
    if (route === "/api/0/organizations/fixture-org/events/") return send({data: [], meta: {fields: {}}});
    if (route.includes("/events/")) return send({...fixture.event, groupID: /\/issues\/([0-9]+)\//.exec(route)?.[1] || "71"});
    if (route.endsWith("/details/")) return send({});
    if (route.endsWith("/stoopwatch/brief/")) {
      assert.equal(request.method, "POST");
      assert.equal(request.headers["x-csrftoken"], "fixture-csrf");
      response.setHeader("Content-Disposition", 'attachment; filename="hunch.md"');
      return send(markdown, "text/markdown; charset=utf-8");
    }
    if (route.endsWith("/autofix/")) {
      if (request.method === "POST") {
        let raw = "";
        request.on("data", part => raw += part);
        request.on("end", () => { const body = JSON.parse(raw); nativeCommands.push(body);
          runStarted = true; refined ||= body.step === "solution"; handedOff ||= body.step === "code_changes";
          send({run_id: 19, sentry_run_id: "ef3ae76a-93e3-4f21-b12c-ec589c699d55"}); });
        return;
      }
      if (!runStarted) return send({autofix: null});
      const blocks = [{id: "root", timestamp: "2026-12-19T12:00:00Z", loading: false,
        message: {role: "assistant", content: "Hunch diagnosis", metadata: {step: "root_cause"}},
        artifacts: [{key: "root_cause", reason: "Hunch investigation", data: {
          one_line_description: "Synthetic evidence and proposed fix.", five_whys: [],
          cause: "The fixture deliberately supplies no production data.", reproduction_steps: []}}]}];
      if (refined) blocks.push({id: "plan", timestamp: "2026-12-19T12:00:00Z", loading: false,
        message: {role: "assistant", content: "Hunch proposed fix", metadata: {step: "solution"}},
        artifacts: [{key: "solution", reason: "Hunch proposed fix", data: {one_line_summary: "Proposed correction", steps: [{title: "Step 1", description: "Check the failure condition."}]}}]});
      const handoffText = "## Hunch: ready for your coding agent\n\nHunch has not edited source, run tests, created a pull request, or launched a coding agent.\n\nOpen **Hunch tools**, then select **Download hunch.md**, and give it to your chosen coding agent.";
      if (handedOff) blocks.push({id: "handoff", timestamp: "2026-12-19T12:00:00Z", loading: false,
        message: {role: "assistant", content: handoffText, metadata: {step: "code_changes"}},
        artifacts: [{key: "hunch_handoff", reason: "Hunch Markdown handoff; no source changes", data: {brief_available: true}}]});
      blocks.push({id: "status", timestamp: "2026-12-19T12:00:00Z", loading: false,
        message: {role: "assistant", content: handedOff ? handoffText : "Hunch brief is ready", metadata: {step: handedOff ? "code_changes" : refined ? "solution" : "root_cause"}},
        artifacts: [{key: "hunch", data: {...hunchArtifact, current_stage: handedOff ? "handoff" : refined ? "refine" : "investigate", completed_stage: handedOff ? "handoff" : refined ? "refine" : "investigate"}}]});
      return send({autofix: {run_id: 19, sentry_run_id: "ef3ae76a-93e3-4f21-b12c-ec589c699d55",
        status: "completed", updated_at: "2026-12-19T12:00:00Z", owner_user_id: 7, repo_pr_states: {}, blocks}});
    }
    if (route.endsWith("/autofix/setup/")) return send({integration: {ok: configured}, billing: {hasAutofixQuota: true},
      setupAcknowledgement: {orgHasAcknowledged: true, userHasAcknowledged: true}, seerReposLinked: false,
      stoopwatch: {ready: configured, can_write: true, problems: [], settings_url: settingsPath}});
    if (route.endsWith("/seer/setup-check/")) return send({billing: {hasAutofixQuota: true, hasScannerQuota: false}, hasFreeAutofixAccess: true});
    if (route.endsWith("/seer/onboarding-check/")) return send({isSeerConfigured: true, hasSupportedScmIntegration: false});
    if (route.endsWith("/summarize/")) return send({headline: "", whatsWrong: null, possibleCause: null, trace: null});
    if (route.endsWith("/internal/health/")) return send({problems: [{id: "fixture-health", message: "Fixture health alert remains visible", severity: "warning"}]});
    if (route.endsWith("/seer/runs/")) return send([{id: "ef3ae76a-93e3-4f21-b12c-ec589c699d55", groupId: "71", projectId: "4", title: "Hunch fixture investigation"}]);
    if (route === "/api/fixture/settings/setup/") return send({providers: [], encryption_available: true,
      probe_defaults: {timeout_seconds: 60, max_iterations: 3}});
    if (route === "/api/fixture/settings/catalog/") return send({models: [], catalog_providers: [], available: true,
      source: "synthetic-browser-fixture"});
    if (route === "/api/fixture/settings/project/") return send({revision: 0, source: "unconfigured",
      encryption_available: true, can_edit_project: true, can_manage_profiles: true, profiles: [], mcp_servers: [],
      settings: {enabled: false, profile: null, stage_profiles: {}, instructions: "", mcp_servers: [],
        repositories: [], use_linked_repositories: true}});
    // Ancillary stock UI list queries have no data in this local fixture.
    return send([]);
  }
  if (route === "/stoopwatch/fixture-org/" || route === "/organizations/fixture-org/seer/automations/") return send(renderOwned("hub.html", {
    ORGANIZATION: "fixture-org", ORGANIZATION_ID: "41", RUNS: "/api/0/organizations/41/seer/runs/",
    ISSUES: "/api/0/organizations/41/issues/", PROJECTS: "/api/0/organizations/41/projects/",
    CSRF: "fixture-csrf", NONCE: "fixture-csp",
  }), "text/html");
  if (route === settingsPath) return send(renderOwned("settings.html", {
    API: "/api/fixture/settings/project/", PROFILES: "/api/fixture/settings/profiles/",
    SETUP: "/api/fixture/settings/setup/", CATALOG: "/api/fixture/settings/catalog/",
    VALIDATE: "/api/fixture/settings/validate/", TEST: "/api/fixture/settings/test/",
    REPOSITORIES: "/api/fixture/settings/repositories/", AVAILABLE_REPOSITORIES: "/api/fixture/settings/available/",
    PROJECT: "Fixture Project", ORGANIZATION: "Fixture Organization", CSRF: "fixture-csrf", NONCE: "fixture-csp",
  }), "text/html");
  if (/^\/stoopwatch\/fixture-org\/issues\/[0-9]+\/$/.test(route)) {
    return send(renderOwned("hunch.html", {
      API: "/api/0/organizations/fixture-org/issues/71/autofix/",
      EXTRAS: "/api/0/organizations/fixture-org/issues/71/stoopwatch/", CSRF: "fixture-csrf",
      NONCE: "fixture-csp", USER_ID: 7, ISSUE: "FIXTURE-1 · Synthetic issue", SELECTED_RUN: url.searchParams.get("run") || "",
      ISSUE_URL: "/organizations/fixture-org/issues/71/",
    }), "text/html");
  }
  const config = bootstrap(url.href);
  // Equivalent to the verified stock base-react.html/layout.html bootstrap:
  // unmodified app.js first, then the configured extension asset, then app root.
  return send(`<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="/static/sentry/dist/entrypoints/sentry.css"><script nonce="fixture-csp">window.__initialData=${JSON.stringify(config)};window.__onSentryInit=[];</script><script data-entry="true" nonce="fixture-csp" src="/static/sentry/dist/entrypoints/app.js"></script><script nonce="fixture-csp" src="/stoopwatch/assets/launcher.js"></script></head><body><div id="blk_router"></div></body></html>`, "text/html");
  } catch (error) {
    unexpected.push(error.stack || String(error));
    response.writeHead(500, {"Content-Type": "text/plain"});
    response.end("Invalid local fixture response");
  }
});

let browser;
try {
  await new Promise((resolve, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", resolve); });
  origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({headless: true});
  const context = await browser.newContext({serviceWorkers: "block"});
  // Never contact Sentry, a model provider, or any external service from fixtures.
  await context.route("**/*", route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  context.setDefaultTimeout(15000);
  const page = await context.newPage();
  const errors = [];
  function observe(current) {
    current.on("pageerror", error => errors.push(error.stack || String(error)));
    current.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  }
  observe(page);
  context.on("page", observe);
  await page.goto(`${origin}/organizations/fixture-org/issues/71/`);
  const launcher = page.getByRole("link", {name: "Open Hunch investigation"});
  await launcher.waitFor({state: "visible"});
  assert.equal(await page.locator('body > [data-stoopwatch-launcher]').count(), 1);
  assert.equal(await page.evaluate(() => window.__initialData.isSelfHosted), false);
  assert.equal(await page.evaluate(() => window.__initialData.sentryMode), "SELF_HOSTED");
  assert.equal(new URL(await launcher.getAttribute("href"), origin).href, `${origin}/stoopwatch/fixture-org/issues/71/`);
  await page.getByRole("button", {name: "Resolve", exact: true}).waitFor();
  const nativeTab = page.getByRole("tab", {name: "Autofix", exact: true});
  await nativeTab.first().click();
  await page.getByRole("button", {name: "Start Analysis", exact: true}).click();
  await page.getByText("Synthetic evidence and proposed fix.", {exact: true}).first().waitFor();
  assert.equal(nativeCommands[0].step, "root_cause");
  await page.getByRole("button", {name: "Yes, make a plan", exact: true}).click();
  await page.getByText("Proposed correction", {exact: true}).first().waitFor();
  assert.equal(nativeCommands.at(-1).step, "solution");
  await page.getByRole("button", {name: "Yes, write a code fix", exact: true}).click();
  await page.getByRole("heading", {name: "Hunch: ready for your coding agent"}).waitFor();
  assert.equal(nativeCommands.at(-1).step, "code_changes", "Native coding action uses the service contract, not a label interception.");
  const popupEvent = page.waitForEvent("popup");
  await launcher.click();
  const popup = await popupEvent;
  await popup.waitForLoadState();
  assert.equal(popup.url(), `${origin}/stoopwatch/fixture-org/issues/71/`);
  assert.equal(nativeCommands.length, 3);
  await popup.getByRole("heading", {name: "Latest findings"}).waitFor({state: "visible"});
  assert.match(await popup.title(), /^Hunch .* Stoopwatch$/);
  assert.equal(await popup.locator("#report").innerText().then(text => text.includes("Synthetic evidence and proposed fix.")), true);
  const settingsEvent = popup.waitForEvent("popup");
  await popup.getByRole("button", {name: "Settings", exact: true}).click();
  const settings = await settingsEvent;
  await settings.getByRole("heading", {name: "Give Hunch the right model."}).waitFor({state: "visible"});
  assert.equal(new URL(settings.url()).pathname, settingsPath);
  const settingsClosed = settings.waitForEvent("close");
  await settings.getByRole("button", {name: "Done — return to issue"}).click();
  await settingsClosed;
  const downloadEvent = popup.waitForEvent("download");
  await popup.getByRole("button", {name: "Download hunch.md"}).click();
  const download = await downloadEvent;
  assert.equal(download.suggestedFilename(), "hunch.md");
  assert.equal(readFileSync(await download.path(), "utf8"), markdown);
  if (process.env.STOOPWATCH_BROWSER_OUTPUT) {
    mkdirSync(process.env.STOOPWATCH_BROWSER_OUTPUT, {recursive: true});
    await popup.screenshot({path: path.join(process.env.STOOPWATCH_BROWSER_OUTPUT, "hunch-from-stock-issue.png"), fullPage: true});
  }
  await popup.close();
  await page.getByText("Fixture health alert remains visible", {exact: true}).waitFor();
  await page.getByRole("link", {name: "Seer", exact: true}).first().click();
  await page.getByRole("heading", {name: "Recent investigations"}).waitFor();
  const savedRun = page.getByRole("link", {name: "Hunch fixture investigation", exact: true});
  await savedRun.waitFor();
  assert.equal(new URL(page.url()).pathname, "/organizations/fixture-org/seer/automations/");
  assert.equal(await savedRun.getAttribute("href"), "/stoopwatch/fixture-org/issues/71/?run=ef3ae76a-93e3-4f21-b12c-ec589c699d55");
  assert.equal(await page.locator("[data-collection=projects] a").first().getAttribute("href"), "/stoopwatch/fixture-org/projects/4/settings/");
  if (process.env.STOOPWATCH_BROWSER_OUTPUT) await page.screenshot({path: path.join(process.env.STOOPWATCH_BROWSER_OUTPUT, "hunch-native-seer-hub.png"), fullPage: true});
  await savedRun.click();
  await page.locator("#selected-run").waitFor();
  await page.goto(`${origin}/organizations/fixture-org/issues/71/autofix/`);
  await launcher.waitFor();
  // Click a real stock React Router breadcrumb, not a handcrafted history event.
  const issueList = page.getByRole("link", {name: "Issues", exact: true}).filter({hasNot: page.locator("svg")});
  await issueList.last().click();
  await page.waitForURL("**/organizations/fixture-org/issues/**");
  await page.waitForFunction(() => !/^\/organizations\/[^/]+\/issues\/[0-9]+\//.test(location.pathname));
  assert.equal(await page.locator("[data-stoopwatch-launcher]").count(), 0);
  assert.equal(await page.evaluate(() => window.__initialData.isSelfHosted), true, "Leaving native AI scope restores ordinary self-hosted configuration.");
  const secondIssue = page.locator('a[href*="/issues/72/"]').first();
  await secondIssue.waitFor({state: "visible"});
  await secondIssue.click();
  await launcher.waitFor({state: "visible"});
  await page.waitForFunction(() => document.querySelector("[data-stoopwatch-launcher]")?.shadowRoot
    ?.querySelector("#tools")?.getAttribute("href") === "/stoopwatch/fixture-org/issues/72/");
  assert.equal(await page.locator('body > [data-stoopwatch-launcher]').count(), 1);
  await page.goBack();
  await page.waitForFunction(() => !document.querySelector("[data-stoopwatch-launcher]"));
  await page.goBack();
  await launcher.waitFor({state: "visible"});
  assert.equal(await page.locator('body > [data-stoopwatch-launcher]').count(), 1);
  assert.equal(await page.evaluate(() => window.__initialData.isSelfHosted), false);
  assert.equal(await page.evaluate(() => window.__initialData.sentryMode), "SELF_HOSTED");
  const screenshots = process.env.STOOPWATCH_BROWSER_OUTPUT;
  if (screenshots) {
    mkdirSync(screenshots, {recursive: true});
    await page.getByRole("button", {name: "Resolve", exact: true}).waitFor();
    await page.getByRole("heading", {name: "Hunch: ready for your coding agent"}).waitFor();
    await page.screenshot({path: path.join(screenshots, "stock-sentry-hunch.png"), fullPage: true});
  }
  const diagnostics = await context.newPage();
  await diagnostics.goto(`${origin}/organizations/fixture-org/issues/71/?stoopwatchDiagnostics=1&stoopwatchDiagnostics=0`);
  await diagnostics.getByRole("link", {name: "Self-hosted diagnostics", exact: true}).waitFor();
  assert.equal(await diagnostics.evaluate(() => window.__initialData.isSelfHosted), true);
  assert.equal(await diagnostics.getByRole("tab", {name: "Autofix", exact: true}).count(), 0);
  await diagnostics.close();
  configured = false; runStarted = false;
  const unconfigured = await context.newPage();
  await unconfigured.goto(`${origin}/organizations/fixture-org/issues/72/autofix/`);
  await unconfigured.getByRole("button", {name: "Resolve", exact: true}).waitFor();
  await unconfigured.getByText("Configure Hunch for this project before starting analysis.").waitFor();
  const configureEvent = unconfigured.waitForEvent("popup");
  await unconfigured.getByRole("link", {name: "Project settings", exact: true}).click();
  const configurePopup = await configureEvent;
  await configurePopup.getByRole("heading", {name: "Give Hunch the right model."}).waitFor();
  assert.equal(nativeCommands.length, 3, "Configuration opens from the script extension without starting a run.");
  await configurePopup.close(); await unconfigured.close();
  assert.deepEqual(unexpected, [], "A stock or shim asset was missing.");
  assert.deepEqual(errors, [], "The stock browser page reported errors.");
  assert.ok(requests.includes("/api/0/organizations/fixture-org/issues/71/"));
  console.log("PASS: pristine Sentry 26.11 native Autofix analysis/plan, native Seer hub, coding handoff, settings/unconfigured setup, health alerts, diagnostics, Markdown download and scoped navigation (synthetic APIs).");
} catch (error) {
  const current = browser?.contexts()?.[0]?.pages()?.[0];
  if (current) { console.error("Browser body:", (await current.locator("body").innerText()).slice(0,12000)); console.error("Requests:", requests); }
  throw error;
} finally {
  await browser?.close();
  if (server.listening) await new Promise(resolve => server.close(resolve));
}
