import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../shim/src/stoopwatch_sentry/settings.html", import.meta.url), "utf8");
const script = readFileSync(new URL("../shim/src/stoopwatch_sentry/settings.js", import.meta.url), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));
const plain = value => JSON.parse(JSON.stringify(value));

class Element {
  constructor(tag, id = "") {
    this.tag = tag; this.id = id; this.dataset = {}; this.children = []; this.handlers = {};
    this.textContent = ""; this.value = ""; this.checked = false; this.disabled = false;
  }
  set innerHTML(_value) { throw new Error("User-controlled content must be rendered as text"); }
  set value(value) { this._value = String(value); }
  get value() { return this._value; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(event, handler) { this.handlers[event] = handler; }
  querySelectorAll(selector) {
    assert.equal(selector, "input:checked");
    return this.children.flatMap(child => [child, ...child.querySelectorAll(selector)]).filter(child => child.tag === "input" && child.checked);
  }
}

const profile = (name, source = "database") => ({name, source, revision: 3, api_key_configured: true,
  profile: {provider: "openai", model: "test-model", base_url: "https://api.test/v1", api_mode: "chat",
    settings: {}, sdk_profile: {}, context_window: 128000, output_limit: 16000, output_validation_retries: 2}});

async function harness(overrides = {}) {
  const elements = new Map(Array.from(html.matchAll(/<([a-z-]+)[^>]*\bid="([^"]+)"/g), match => [match[2], new Element(match[1], match[2])]));
  elements.get("settings-app").dataset = {api: "/project/settings/", profiles: "/org/model-profiles/", csrf: "fixture-csrf"};
  const data = {revision: 4, source: "database", can_edit_project: true, can_manage_profiles: true, encryption_available: true,
    settings: {enabled: true, profile: "shared", stage_profiles: {refine: "team"}, instructions: "Read project conventions",
      use_linked_repositories: true, repositories: [{repository_id: 90, branch: "main", verification_commands: ["pytest"]}], mcp_servers: ["docs"]},
    profiles: [profile("shared", "deployment"), profile("team")], mcp_servers: [{name: "docs", stages: ["investigate", "refine"], tools: ["read"], read_only: true}],
    ...overrides};
  const calls = [], responses = [];
  const context = vm.createContext({URL, window: {confirm: () => true},
    document: {getElementById: id => elements.get(id), createElement: tag => new Element(tag)},
    fetch: async (url, options) => {
      calls.push({url, options, body: options.body ? JSON.parse(options.body) : undefined});
      const queued = responses.shift();
      return queued || {ok: true, status: 200, json: async () => plain(url.includes("model-profiles") ? {profiles: data.profiles, encryption_available: data.encryption_available} : data)};
    }});
  vm.runInContext(script, context);
  await flush();
  return {elements, data, calls, responses, context};
}

test("project selections and stage overrides submit their revision with CSRF and no browser scope", async () => {
  const h = await harness();
  assert.equal(h.elements.get("profile").value, "shared");
  assert.equal(h.elements.get("refine-profile").value, "team");
  h.elements.get("instructions").value = "Use project conventions";
  h.elements.get("project-form").handlers.submit({preventDefault() {}});
  await flush();
  const call = h.calls.find(call => call.options.method === "POST");
  assert.deepEqual(call.body, {expected_revision: 4, settings: {...h.data.settings, instructions: "Use project conventions"}});
  assert.equal(call.options.headers["X-CSRFToken"], "fixture-csrf");
  assert.equal(call.options.credentials, "same-origin");
  assert.match(h.elements.get("status").textContent, /Project settings saved/);
});

test("deployment profiles and project/org permissions have independent read-only controls", async () => {
  const h = await harness({can_manage_profiles: false});
  assert.equal(h.elements.get("project-fields").disabled, false);
  assert.equal(h.elements.get("model-fields").disabled, true);
  h.elements.get("model-form").handlers.submit({preventDefault() {}});
  assert.equal(h.calls.length, 1);
  h.context.renderConfiguration({...h.data, can_edit_project: false, can_manage_profiles: true}, "shared");
  assert.equal(h.elements.get("project-fields").disabled, true);
  assert.equal(h.elements.get("model-fields").disabled, true);
  assert.equal(h.elements.get("delete-model").disabled, true);
  h.context.renderProfile("team");
  assert.equal(h.elements.get("model-fields").disabled, false);
  assert.equal(h.elements.get("model-name").readOnly, true);
  assert.equal(h.elements.get("api-key").value, "");
});

test("blank existing API key is omitted and profile changes preserve unsaved project instructions", async () => {
  const h = await harness();
  h.context.renderProfile("team");
  h.elements.get("instructions").value = "Unsaved project changes";
  h.elements.get("model").value = "updated-model";
  h.elements.get("model-form").handlers.submit({preventDefault() {}});
  await flush();
  const call = h.calls.find(call => call.options.method === "POST");
  assert.equal(call.body.name, "team");
  assert.equal(call.body.expected_revision, 3);
  assert.equal(call.body.profile.model, "updated-model");
  assert.equal("api_key" in call.body, false);
  assert.equal("api_key" in call.body.profile, false);
  assert.equal(h.elements.get("instructions").value, "Unsaved project changes");
  assert.equal(h.elements.get("api-key").value, "");
});

test("new profiles require a credential and missing encryption explains deployment requirement", async () => {
  const h = await harness({encryption_available: false});
  assert.equal(h.elements.get("api-key").disabled, true);
  assert.equal(h.elements.get("save-model").disabled, true);
  assert.match(h.elements.get("encryption-status").textContent, /STOOPWATCH_SETTINGS_ENCRYPTION_KEY/);
  assert.equal(h.elements.get("project-fields").disabled, false);
  h.context.renderProfile("team");
  assert.equal(h.elements.get("save-model").disabled, false);
  h.context.renderProfile("");
  h.elements.get("model-name").value = "new-profile";
  h.elements.get("model").value = "model";
  h.elements.get("base-url").value = "https://api.test/v1";
  assert.throws(() => h.context.profilePayload(), /API key is required/);
});

test("conflicts retain edited fields and show a clear reload instruction", async () => {
  const h = await harness();
  h.elements.get("instructions").value = "Keep my edits";
  h.responses.push({ok: false, status: 409, json: async () => ({error: "conflict"})});
  h.elements.get("project-form").handlers.submit({preventDefault() {}});
  await flush();
  assert.match(h.elements.get("error").textContent, /Reload saved settings/);
  assert.equal(h.elements.get("error").hidden, false);
  assert.equal(h.elements.get("instructions").value, "Keep my edits");
});

test("model values and catalog labels use text and validate endpoint/numeric/JSON input", async () => {
  const h = await harness();
  const malicious = '<img src=x onerror="alert(1)">';
  h.data.profiles.push(profile(malicious));
  h.context.renderConfiguration(h.data, malicious);
  assert.equal(h.elements.get("model-name").value, malicious);
  assert.match(h.elements.get("profile").children.at(-1).textContent, /<img src=x/);
  h.context.renderProfile("team");
  h.elements.get("base-url").value = "https://secret:credential@api.test/v1";
  assert.throws(() => h.context.profilePayload(), /without credentials/);
  h.elements.get("base-url").value = "https://api.test/v1";
  h.elements.get("max-iterations").value = "1.5";
  assert.throws(() => h.context.profilePayload(), /invalid number/);
  h.elements.get("max-iterations").value = "";
  h.elements.get("model-settings").value = "[]";
  assert.throws(() => h.context.profilePayload(), /JSON object/);
  h.elements.get("model-settings").value = "{}";
  h.elements.get("repository-policies").value = "{}";
  assert.throws(() => h.context.projectPayload(), /JSON array/);
});

test("profile deletion uses organization API and revision, never a run action", async () => {
  const h = await harness();
  h.context.renderProfile("team");
  h.elements.get("delete-model").handlers.click();
  await flush();
  const call = h.calls.find(call => call.options.method === "DELETE");
  assert.equal(call.url, "/org/model-profiles/");
  assert.deepEqual(call.body, {name: "team", expected_revision: 3});
  assert.equal(call.options.headers["X-CSRFToken"], "fixture-csrf");
});
