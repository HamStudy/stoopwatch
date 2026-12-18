import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../shim/src/stoopwatch_sentry/page.js", import.meta.url), "utf8");

class Element {
  constructor(tag, id = "", dataset = {}) {
    this.tag = tag; this.id = id; this.dataset = dataset; this.children = [];
    this.handlers = {}; this.textContent = ""; this.disabled = false; this.value = "";
  }
  set innerHTML(_value) { throw new Error("Untrusted content must not be interpreted as HTML"); }
  append(...values) { this.children.push(...values); }
  replaceChildren(...values) { this.children = values; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  get options() { return this.children; }
  click() { this.clicked = true; }
  remove() { this.removed = true; }
}

async function harness() {
  const elements = new Map();
  for (const id of ["app", "status", "error", "results", "refresh", "download", "instruction", "repositories", "repository", "repository-status", "link-repository"])
    elements.set(id, new Element("div", id));
  elements.get("app").dataset = {api:"/issues/12/stoopwatch/", csrf:"csrf-token", user:"7", repositories:"/linked/", available:"/available/"};
  const buttons = [new Element("button", "start", {action:"start", stage:"investigate"}),
    new Element("button", "refine", {action:"continue", stage:"refine"}),
    new Element("button", "retry", {action:"continue"}), new Element("button", "cancel", {action:"cancel"})];
  buttons.forEach(button => elements.set(button.id, button));
  const calls = [], downloads = [];
  const state = {run:{id:19, owner_user_id:7, revision:9, capability:"hunch", status:"completed",
    current_stage:"refine", completed_stage:"refine", artifacts:{refine:{brief:{content:"# Verified brief"}}},
    commands:[{stage:"refine", status:"completed", accepted_revision:7, updated_at:"2026-12-18T12:00:00Z"}]}};
  const body = new Element("body");
  class BrowserURL extends URL {
    static createObjectURL(blob) { downloads.push(blob); return "blob:download"; }
    static revokeObjectURL(_url) {}
  }
  const context = vm.createContext({
    document:{getElementById:id => elements.get(id), querySelectorAll:() => buttons,
      createElement:tag => new Element(tag), body},
    URL:BrowserURL, location:{href:"https://sentry.test/stoopwatch/org/12/?run=19"},
    history:{replaceState() {}}, crypto:{randomUUID:() => "uuid"}, setTimeout:() => 1, clearTimeout() {},
    fetch:async (url, options = {}) => {
      const target = String(url);
      calls.push({url:target, options, payload:options.body ? JSON.parse(options.body) : undefined});
      if (target.endsWith("/state/")) return {ok:true, json:async () => state};
      if (target.endsWith("/continue/")) return {ok:true, json:async () => ({run_id:19, revision:10})};
      if (target.endsWith("/brief/")) return {ok:true, blob:async () => ({serverContent:"# Server-owned brief"})};
      return {ok:true, status:200, json:async () => [], headers:{get:() => null}};
    },
  });
  vm.runInContext(source, context);
  await new Promise(resolve => setImmediate(resolve));
  return {context, elements, calls, downloads, state, body};
}

test("shows the completed brief as text while a refinement is unfinished", async () => {
  const h = await harness();
  h.state.run.status = "running";
  h.state.run.artifacts.refine.brief.content = '<script>stealCredentials()</script>\n# Prior report';
  h.context.show(h.state.run); h.context.controls();
  const article = h.elements.get("results").children[0];
  assert.match(article.children[1].textContent, /previous completed brief/);
  assert.match(article.children[1].textContent, /request revision 7/);
  assert.equal(article.children[2].textContent, '<script>stealCredentials()</script>\n# Prior report');
  assert.equal(h.elements.get("download").disabled, false);
  assert.equal(h.elements.get("refine").disabled, true);
  assert.equal(h.elements.get("cancel").disabled, false);
});

test("retry dispatches the failed Hunch stage with the current run revision", async () => {
  const h = await harness();
  h.state.run.status = "failed";
  h.state.run.current_stage = "investigate";
  h.context.show(h.state.run); h.context.controls();
  await h.elements.get("retry").handlers.click();
  const call = h.calls.find(item => item.url.endsWith("/continue/"));
  assert.deepEqual(call.payload, {request_id:"uuid", run_id:"19", capability:"hunch", stage:"investigate", instruction:null, expected_revision:9});
  assert.equal(call.options.headers["X-CSRFToken"], "csrf-token");
});

test("downloads a newly authorized server response rather than the displayed text", async () => {
  const h = await harness();
  h.state.run.artifacts.refine.brief.content = "Locally changed preview";
  await h.elements.get("download").handlers.click();
  const call = h.calls.find(item => item.url.endsWith("/brief/"));
  assert.deepEqual(call.payload, {run_id:"19"});
  assert.equal(call.options.credentials, "same-origin");
  assert.equal(call.options.headers["X-CSRFToken"], "csrf-token");
  assert.deepEqual(h.downloads, [{serverContent:"# Server-owned brief"}]);
  assert.equal(h.body.children[0].download, "hunch.md");
  assert.equal(h.body.children[0].clicked, true);
});

test("viewers can read the brief but cannot operate another user's run", async () => {
  const h = await harness();
  h.state.run.owner_user_id = 99;
  h.context.show(h.state.run); h.context.controls();
  assert.equal(h.elements.get("download").disabled, false);
  assert.equal(h.elements.get("refine").disabled, true);
  assert.equal(h.elements.get("retry").disabled, true);
  assert.equal(h.elements.get("cancel").disabled, true);
});
