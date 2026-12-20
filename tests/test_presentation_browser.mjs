/** Real browser checks for the owned presentation modules; no Sentry/model service. */
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {readFileSync, existsSync, mkdirSync} from "node:fs";
import {fileURLToPath, pathToFileURL} from "node:url";
import path from "node:path";

const modulePath = process.env.STOOPWATCH_PLAYWRIGHT_MODULE;
const {chromium} = await import(modulePath ? pathToFileURL(modulePath).href : "playwright");
const assets = fileURLToPath(new URL("../shim/src/stoopwatch_sentry/", import.meta.url));
const payload = `# Evidence

**Confirmed** handling of \`PaymentDeclinedError\`.

- First observation
- Second observation

| Case | Outcome |
| --- | --- |
| Decline | Expected error |

[Documentation](https://docs.example.test/reference) and [unsafe](javascript:window.__pwned=true).
[Encoded](java&#x73;cript:window.__pwned=true) and [data](data:text/html,unsafe).

<img src="https://invalid.example.test/raw.png" onerror="window.__pwned=true">
<script>window.__pwned=true</script>
![External image](https://invalid.example.test/image.png)

\`\`\`html
<script>literal example</script>
\`\`\`
`;
const server = createServer((request, response) => {
  const route = new URL(request.url, "http://fixture").pathname;
  if (route.startsWith("/stoopwatch/assets/")) {
    const name = route.slice("/stoopwatch/assets/".length);
    const filename = path.join(assets, name);
    if (!/^[a-z-]+\.(?:js|css)$/.test(name) || !existsSync(filename)) {response.writeHead(404); return response.end();}
    response.writeHead(200, {"Content-Type": name.endsWith(".css") ? "text/css" : "text/javascript"});
    return response.end(readFileSync(filename));
  }
  response.writeHead(200, {"Content-Type": "text/html", "Content-Security-Policy": "script-src 'nonce-presentation' 'strict-dynamic'; object-src 'none'; base-uri 'self'"});
  if (route === "/native/") return response.end('<!doctype html><meta name="color-scheme" content="light"><button id="open">Open Hunch</button><script nonce="presentation">document.getElementById("open").onclick=()=>window.open("/", "presentation")</script>');
  response.end('<!doctype html><html><head><link rel="stylesheet" href="/stoopwatch/assets/theme.css"><link rel="stylesheet" href="/stoopwatch/assets/hunch.css"><script type="module" nonce="presentation" src="/stoopwatch/assets/theme.js"></script></head><body><main><section id="findings"><h2>Rendered evidence fixture</h2><div id="report"><div id="markdown" class="markdown"></div></div></section></main></body></html>');
});
let browser;
try {
  await new Promise((resolve, reject) => {server.once("error", reject); server.listen(0, "127.0.0.1", resolve);});
  const origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({headless: true});
  const context = await browser.newContext({colorScheme: "dark", serviceWorkers: "block"});
  const external = [], errors = [];
  context.on("page", page => page.on("pageerror", error => errors.push(error.message)));
  await context.route("**/*", route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    external.push(route.request().url()); return route.abort();
  });
  const native = await context.newPage(); await native.goto(origin + "/native/");
  const opening = native.waitForEvent("popup"); await native.getByRole("button", {name: "Open Hunch"}).click();
  const page = await opening; await page.waitForLoadState();
  await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
  await page.evaluate(async text => {
    const {renderMarkdown} = await import("/stoopwatch/assets/markdown.js");
    renderMarkdown(document.getElementById("markdown"), text);
  }, payload);
  assert.equal(await page.locator("#report strong").textContent(), "Confirmed");
  assert.equal(await page.locator("#report ul li").count(), 2);
  assert.equal(await page.locator("#report table tbody td").count(), 2);
  assert.equal(await page.locator("#report pre code").textContent(), "<script>literal example</script>\n");
  assert.equal(await page.locator("#report img, #report script, #report svg, #report iframe, #report [onerror], #report [onclick]").count(), 0);
  assert.equal(await page.locator("#report a[href]").count(), 1);
  assert.equal(await page.locator("#report a[href]").getAttribute("href"), "https://docs.example.test/reference");
  assert.equal(await page.locator("#report a[href]").getAttribute("rel"), "noopener noreferrer");
  assert.equal(await page.evaluate(() => window.__pwned), undefined);
  assert.ok((await page.locator("#report").textContent()).includes('<img src="https://invalid.example.test/raw.png"'));
  const background = () => page.locator("body").evaluate(node => getComputedStyle(document.documentElement).backgroundColor);
  const light = await background();
  await native.locator('meta[name="color-scheme"]').evaluate(node => {node.content = "dark";});
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  assert.notEqual(await background(), light);
  const output = process.env.STOOPWATCH_BROWSER_OUTPUT;
  if (output) {
    mkdirSync(output, {recursive: true}); await page.screenshot({path: path.join(output, "hunch-markdown-dark.png"), fullPage: true});
    await native.locator('meta[name="color-scheme"]').evaluate(node => {node.content = "light";});
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
    await page.screenshot({path: path.join(output, "hunch-markdown-light.png"), fullPage: true});
  }
  const direct = await context.newPage(); await direct.goto(origin + "/");
  await direct.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  await direct.emulateMedia({colorScheme: "light"});
  await direct.waitForFunction(() => document.documentElement.dataset.theme === "light");
  assert.deepEqual(external, [], "Rendering evidence must not fetch external images/resources.");
  assert.deepEqual(errors, [], "Presentation scripts must report no browser errors.");
  console.log("PASS: real Markdown, code/tables, unsafe content, link policy, native theme changes and system appearance under strict CSP.");
} finally {
  await browser?.close();
  if (server.listening) await new Promise(resolve => server.close(resolve));
}
