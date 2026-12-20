import assert from "node:assert/strict";
import {test} from "node:test";
import {HubApi, HunchHub, nativeIssueUrl, savedRunUrl, projectSettingsUrl, paginationLinks} from "../shim/src/stoopwatch_sentry/hub.js";

test("hub uses native Autofix for latest issues and exact saved-run tools for history", () => {
  assert.equal(nativeIssueUrl("my org", "9223372036854775807"), "/organizations/my%20org/issues/9223372036854775807/autofix/");
  assert.equal(savedRunUrl("org", "12", "c4f417fe-7a90-44d1-a36f-cd15342b0ab1"), "/stoopwatch/org/issues/12/?run=c4f417fe-7a90-44d1-a36f-cd15342b0ab1");
  assert.throws(() => savedRunUrl("org", "12", "invalid"));
  assert.equal(projectSettingsUrl("org/id", "14"), "/stoopwatch/org%2Fid/projects/14/settings/");
  for (const value of ["../other", "javascript:alert(1)", "12/other", null]) assert.throws(() => nativeIssueUrl("org", value));
});

test("pagination follows native headers only for the same authorized collection", () => {
  const endpoint = "/api/0/organizations/org/seer/runs/";
  const header = `<${endpoint}?cursor=previous>; rel="previous"; results="false"; cursor="previous", <https://local.test${endpoint}?cursor=next>; rel="next"; results="true"; cursor="next"`;
  assert.deepEqual(paginationLinks(header, endpoint, "https://local.test"), {previous: null, next: endpoint + "?cursor=next"});
  for (const foreign of ["https://foreign.test" + endpoint, "/api/0/organizations/other/seer/runs/", "javascript:alert(1)"]) {
    assert.equal(paginationLinks(`<${foreign}>; rel="next"; results="true"`, endpoint, "https://local.test").next, null);
  }
});

test("hub transport performs session-authenticated reads and retains pagination", async () => {
  const endpoint = "/api/0/organizations/org/seer/runs/", calls = [];
  const api = new HubApi("https://local.test", async function(url, options) {
    calls.push({url, options, receiver: this});
    return {ok: true, headers: new Headers({Link: `<${endpoint}?cursor=page2>; rel="next"; results="true"`}), json: async () => [{id: "run"}]};
  });
  const result = await api.list(endpoint, endpoint);
  assert.equal(calls[0].receiver, globalThis); assert.equal(calls[0].options.credentials, "same-origin");
  assert.equal(calls[0].options.method, undefined); assert.equal(calls[0].options.body, undefined);
  assert.deepEqual(result, {items: [{id: "run"}], pages: {previous: null, next: endpoint + "?cursor=page2"}});
  await assert.rejects(api.list("https://other.test" + endpoint, endpoint), /Invalid/);
  await assert.rejects(api.list("/api/0/organizations/other/seer/runs/", endpoint), /Invalid/);
  assert.equal(calls.length, 1);
});

test("failed reads expose useful safe errors rather than server HTML or malformed data", async () => {
  for (const [response, message] of [
    [{ok: false, status: 403}, /session or permissions/],
    [{ok: false, status: 502}, /HTTP 502/],
    [{ok: true, json: async () => {throw new Error("secret response HTML");}}, /unreadable list/],
    [{ok: true, json: async () => ({bad: true})}, /unreadable list/],
  ]) {
    const api = new HubApi("https://local.test", async () => response);
    await assert.rejects(api.list("/list/", "/list/"), error => message.test(error.message) && !error.message.includes("secret"));
  }
});

function pageFixture(api) {
  const nodes = new Map();
  const makeNode = () => ({children: [], hidden: false, disabled: false, value: "", textContent: "",
    append(...items) {this.children.push(...items);}, replaceChildren(...items) {this.children = items;}});
  const node = name => {if (!nodes.has(name)) nodes.set(name, makeNode()); return nodes.get(name);};
  const document = {getElementById: node, createElement: makeNode};
  const root = {ownerDocument: document, dataset: {organization: "org", organizationId: "41", runs: "/runs/", issues: "/issues/", projects: "/projects/"}, querySelector: node};
  return {page: new HunchHub(root, {location: {origin: "https://local.test"}}, api), node};
}

test("search preserves native query syntax and replaces cursor state", async () => {
  let called;
  const {page, node} = pageFixture({list: async (...args) => {called = args; return {items: [], pages: {}};}});
  node("issues-query").value = " project:backend is:unresolved ";
  page.collections.issues.url = "/issues/?cursor=old";
  await page.search("issues");
  assert.equal(called[0], "/issues/?query=project%3Abackend+is%3Aunresolved");
  assert.match(node("issues-status").textContent, /No accessible issues/);
});

test("permission revocation clears visible results and pagination instead of keeping stale evidence", async () => {
  const {page, node} = pageFixture({list: async () => {throw Object.assign(new Error("Access revoked"), {status: 403});}});
  node("runs-list").children = ["private prior row"];
  const warn = console.warn; console.warn = () => {};
  try {await page.load("runs");} finally {console.warn = warn;}
  assert.deepEqual(node("runs-list").children, []);
  assert.equal(node("runs-error").textContent, "Access revoked"); assert.equal(node("runs-error").hidden, false);
  assert.deepEqual(page.collections.runs.pages, {});
});

test("a slower superseded search cannot overwrite the current result", async () => {
  let finish;
  const {page, node} = pageFixture({list: async url => url.includes("old") ? new Promise(resolve => {finish = resolve;}) : {items: [], pages: {}}});
  const old = page.load("issues", "/issues/?query=old");
  await page.load("issues", "/issues/?query=new");
  finish({items: [{id: "12", title: "stale"}], pages: {next: "/issues/?cursor=stale"}}); await old;
  assert.deepEqual(node("issues-list").children, []);
  assert.deepEqual(page.collections.issues.pages, {});
});
