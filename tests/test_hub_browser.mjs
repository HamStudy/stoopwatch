/** Localhost browser acceptance for the owned hub; native Sentry APIs are fixtures. */
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {readFileSync, existsSync, mkdirSync} from "node:fs";
import {fileURLToPath, pathToFileURL} from "node:url";
import path from "node:path";

const {chromium} = await import(process.env.STOOPWATCH_PLAYWRIGHT_MODULE
  ? pathToFileURL(process.env.STOOPWATCH_PLAYWRIGHT_MODULE).href : "playwright");
const assets = fileURLToPath(new URL("../shim/src/stoopwatch_sentry/", import.meta.url));
const prefix = "/api/0/organizations/41/", requests = [], errors = [], external = [];
const runId = "b21898a5-97b2-4194-913a-251c0b851c1c";
let revoked = false;
const server = createServer((request, response) => {
  const url = new URL(request.url, "http://fixture"), route = url.pathname;
  requests.push({method: request.method, route});
  if (route.startsWith("/stoopwatch/assets/")) {
    const name = route.slice("/stoopwatch/assets/".length), filename = path.join(assets, name);
    if (!/^[a-z-]+\.(?:js|css)$/.test(name) || !existsSync(filename)) {response.writeHead(404); return response.end();}
    response.writeHead(200, {"Content-Type": name.endsWith(".css") ? "text/css" : "text/javascript"});
    return response.end(readFileSync(filename));
  }
  if (route.startsWith(prefix)) {
    response.setHeader("Content-Type", "application/json");
    if (route === prefix + "seer/runs/") {
      if (revoked) {response.writeHead(403); return response.end(JSON.stringify({detail: "No access"}));}
      if (url.searchParams.has("cursor")) {
        response.setHeader("Link", `<${prefix}seer/runs/>; rel="previous"; results="true"`);
        return response.end("[]");
      }
      response.setHeader("Link", `<${prefix}seer/runs/?cursor=next>; rel="next"; results="true"`);
      return response.end(JSON.stringify([{id: runId, groupId: "123", projectId: "91", title: "Payment decline reported as an internal error", lastTriggeredAt: "2026-12-19T18:30:00Z"}]));
    }
    if (route === prefix + "issues/") return response.end(JSON.stringify(url.searchParams.get("query") === "no-match" ? [] : [
      {id: "123", shortId: "PAYMENTS-12", title: "Payment decline reported as an internal error", project: {id: "91", slug: "payments"}, lastSeen: "2026-12-19T18:30:00Z"},
      {id: "124", shortId: "PAYMENTS-13", title: '<img src="invalid" onerror="window.pwned=true">', project: {id: "91", slug: "payments"}},
    ]));
    if (route === prefix + "projects/") return response.end(JSON.stringify([{id: "91", slug: "payments", name: "Payment service"}]));
    response.writeHead(404); return response.end("{}");
  }
  let html = readFileSync(path.join(assets, "hub.html"), "utf8");
  for (const [key, value] of Object.entries({ORGANIZATION: "example", ORGANIZATION_ID: "41", RUNS: prefix + "seer/runs/", ISSUES: prefix + "issues/", PROJECTS: prefix + "projects/", NONCE: "hub-fixture"})) html = html.replaceAll(`@@${key}@@`, value);
  response.writeHead(200, {"Content-Type": "text/html", "Content-Security-Policy": "script-src 'nonce-hub-fixture' 'strict-dynamic'; object-src 'none'; base-uri 'self'"});
  response.end(html);
});

let browser;
try {
  await new Promise((resolve, reject) => {server.once("error", reject); server.listen(0, "127.0.0.1", resolve);});
  const origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({headless: true});
  const context = await browser.newContext({colorScheme: "light", serviceWorkers: "block", viewport: {width: 1180, height: 920}});
  await context.route("**/*", route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    external.push(route.request().url()); return route.abort();
  });
  const page = await context.newPage(); page.on("pageerror", error => errors.push(error.message));
  await page.goto(origin + "/organizations/example/seer/automations/");
  await page.locator("#runs-list li").waitFor();
  assert.equal(await page.locator("#runs-list .result-title").getAttribute("href"), `/organizations/example/issues/123/autofix/?explorerRunId=${runId}`);
  assert.equal(await page.locator("#projects-list .result-title").getAttribute("href"), "/stoopwatch/41/projects/91/settings/");
  assert.equal(await page.locator("#issues-list li").count(), 2);
  assert.equal(await page.locator("#issues-list img").count(), 0); assert.equal(await page.evaluate(() => window.pwned), undefined);
  assert.match(await page.locator(".identity").textContent(), /does not run scheduled automations/);
  await page.getByRole("navigation", {name: "Investigation pages"}).getByRole("button", {name: "Next"}).click();
  await page.waitForFunction(() => document.getElementById("runs-status").textContent.startsWith("No Hunch"));
  await page.getByRole("navigation", {name: "Investigation pages"}).getByRole("button", {name: "Previous"}).click();
  await page.locator("#runs-list li").waitFor();
  await page.getByLabel("Search Sentry issues").fill("no-match"); await page.getByRole("button", {name: "Search issues"}).click();
  await page.waitForFunction(() => document.getElementById("issues-status").textContent.includes("No accessible"));
  await page.getByLabel("Search Sentry issues").fill(""); await page.getByRole("button", {name: "Search issues"}).click();
  await page.locator("#issues-list li").first().waitFor();
  const output = process.env.STOOPWATCH_BROWSER_OUTPUT;
  if (output) {mkdirSync(output, {recursive: true}); await page.screenshot({path: path.join(output, "hunch-hub-light.png"), fullPage: true});}
  await page.emulateMedia({colorScheme: "dark"}); await page.setViewportSize({width: 390, height: 844});
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  if (output) await page.screenshot({path: path.join(output, "hunch-hub-mobile-dark.png"), fullPage: true});
  revoked = true; await page.getByRole("button", {name: "Refresh", exact: true}).click();
  await page.locator("#runs-error").waitFor({state: "visible"});
  assert.equal(await page.locator("#runs-list li").count(), 0);
  assert.match(await page.locator("#runs-error").textContent(), /session or permissions/);
  assert.equal(requests.every(item => item.method === "GET"), true, "Browsing must not start work or mutate configuration.");
  assert.deepEqual(external, []); assert.deepEqual(errors, []);
  console.log("PASS: hub navigation, native links, pagination, issue search, permission revocation, safe rendering, responsive themes and read-only traffic under strict CSP.");
} finally {
  await browser?.close();
  if (server.listening) await new Promise(resolve => server.close(resolve));
}
