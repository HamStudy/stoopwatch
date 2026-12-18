"use strict";
const app = document.getElementById("settings-app");
const element = id => document.getElementById(id);
const state = {configuration: null, profiles: [], selected: null, busy: false};
const modelFields = {
  provider: "provider", model: "model", base_url: "base-url", api_mode: "api-mode",
  catalog_provider: "catalog-provider", catalog_model: "catalog-model",
  context_window: "context-window", output_limit: "output-limit", max_output_tokens: "max-output-tokens",
  max_iterations: "max-iterations", timeout_seconds: "timeout-seconds", output_validation_retries: "output-validation-retries"
};
const numericFields = new Set(["context_window", "output_limit", "max_output_tokens", "max_iterations", "timeout_seconds", "output_validation_retries"]);

async function request(url, method = "GET", body) {
  const response = await fetch(url, {method, credentials: "same-origin", headers: {
    "Accept": "application/json", ...(body === undefined ? {} : {"Content-Type": "application/json", "X-CSRFToken": app.dataset.csrf})
  }, ...(body === undefined ? {} : {body: JSON.stringify(body)})});
  let result;
  try { result = await response.json(); } catch { throw new Error("The service returned an invalid response. Inspect the service logs."); }
  if (!response.ok) {
    if (response.status === 409) throw new Error("These settings changed elsewhere. Reload saved settings before trying again; your current form has been kept.");
    if (response.status === 403) throw new Error("Your current Sentry permissions do not allow this operation. Reload settings to refresh access.");
    throw new Error(result.message || result.detail || result.error || `Request failed (${response.status}).`);
  }
  return result;
}

function option(select, value, label) {
  const node = document.createElement("option"); node.value = value; node.textContent = label; select.append(node);
}

function modelOptions(select, selected, empty) {
  select.replaceChildren(); option(select, "", empty);
  for (const profile of state.profiles) option(select, profile.name, `${profile.name} (${profile.source === "deployment" ? "deployment" : "organization"})`);
  if (selected && !state.profiles.some(profile => profile.name === selected)) option(select, selected, `${selected} (unavailable)`);
  select.value = selected || "";
}

function updatePermissions() {
  const config = state.configuration;
  const writable = config?.can_edit_project === true;
  const manages = config?.can_manage_profiles === true;
  const deployment = state.selected?.source === "deployment";
  element("project-fields").disabled = state.busy || !writable;
  element("model-fields").disabled = state.busy || !manages || deployment || !config;
  element("profile-editor-select").disabled = state.busy || !config;
  element("reload").disabled = state.busy;
  element("model-name").readOnly = !!state.selected;
  element("api-key").disabled = !config?.encryption_available;
  element("save-model").disabled = !state.selected && !config?.encryption_available;
  element("delete-model").disabled = !state.selected || deployment;
  element("project-permission").textContent = writable ? "You can edit this project's settings." : "Read-only: project settings write permission is required to save changes.";
  element("profile-permission").textContent = manages ? "You can manage organization model profiles." : "Read-only: organization write or admin permission is required to manage profiles.";
  element("encryption-status").textContent = config?.encryption_available ? "API keys are encrypted in backend storage and never returned to this page." : "API-key storage is unavailable. Configure STOOPWATCH_SETTINGS_ENCRYPTION_KEY on the backend before creating profiles or replacing keys. Deployment profiles and project settings remain available. Saved UI credentials require the original encryption key for model requests.";
}

function renderProfile(name) {
  state.selected = state.profiles.find(profile => profile.name === name) || null;
  const selected = state.selected;
  const profile = selected?.profile || {provider: "openai", api_mode: "chat", output_validation_retries: 2};
  element("model-name").value = selected?.name || "";
  for (const [key, id] of Object.entries(modelFields)) element(id).value = profile[key] ?? "";
  element("model-settings").value = JSON.stringify(profile.settings || {}, null, 2);
  element("sdk-profile").value = JSON.stringify(profile.sdk_profile || {}, null, 2);
  element("api-key").value = "";
  element("api-key").required = !selected;
  element("model-source").textContent = selected ? `${selected.source === "deployment" ? "Deployment profile — change it in deployment configuration." : "Organization profile"} · revision ${selected.revision}` : "New organization profile";
  element("credential-status").textContent = selected?.api_key_configured ? "A credential is configured. Leave this field blank to retain it." : "A provider API key is required for a new profile.";
  updatePermissions();
}

function renderConfiguration(configuration, editorName = element("profile-editor-select").value) {
  state.configuration = configuration; state.profiles = configuration.profiles;
  const project = configuration.settings;
  element("enabled").checked = project.enabled;
  element("instructions").value = project.instructions || "";
  element("use-linked").checked = project.use_linked_repositories;
  element("repository-policies").value = JSON.stringify(project.repositories || [], null, 2);
  modelOptions(element("profile"), project.profile, "Select a profile");
  for (const stage of ["investigate", "refine"]) modelOptions(element(`${stage}-profile`), project.stage_profiles[stage], "Use project default");
  const mcp = element("mcp-servers"); mcp.replaceChildren();
  for (const server of configuration.mcp_servers) {
    const label = document.createElement("label"); label.className = "check";
    const input = document.createElement("input"); input.type = "checkbox"; input.value = server.name;
    input.checked = project.mcp_servers.includes(server.name); input.dataset.mcp = server.name;
    const text = document.createElement("span"); text.textContent = `${server.name} · ${server.stages.join(", ")}${server.tools ? ` · tools: ${server.tools.join(", ")}` : ""}`;
    label.append(input, text); mcp.append(label);
  }
  if (!configuration.mcp_servers.length) mcp.textContent = "No MCP servers are configured by this deployment.";
  modelOptions(element("profile-editor-select"), editorName, "Create a new organization profile");
  renderProfile(element("profile-editor-select").value);
  element("status").textContent = `Loaded ${configuration.source} project settings · revision ${configuration.revision}.`;
}

async function refreshProfiles(name) {
  const result = await request(app.dataset.profiles);
  state.profiles = result.profiles;
  state.configuration.profiles = result.profiles;
  state.configuration.encryption_available = result.encryption_available;
  modelOptions(element("profile"), element("profile").value, "Select a profile");
  for (const stage of ["investigate", "refine"]) {
    const select = element(`${stage}-profile`);
    modelOptions(select, select.value, "Use project default");
  }
  modelOptions(element("profile-editor-select"), name, "Create a new organization profile");
  renderProfile(name);
}

async function perform(work, message = "Loading settings…") {
  if (state.busy) return;
  state.busy = true; updatePermissions(); element("error").hidden = true;
  element("status").textContent = message;
  try { await work(); } catch (error) {
    element("error").textContent = error.message; element("error").hidden = false;
    element("status").textContent = "The operation did not complete. Review the error before continuing.";
  } finally { state.busy = false; updatePermissions(); }
}

function jsonField(id, array = false) {
  let value;
  try { value = JSON.parse(element(id).value); } catch { throw new Error(`${id.replaceAll("-", " ")} must contain valid JSON.`); }
  if (array ? !Array.isArray(value) : value === null || Array.isArray(value) || typeof value !== "object") {
    throw new Error(`${id.replaceAll("-", " ")} must be a JSON ${array ? "array" : "object"}.`);
  }
  return value;
}

function projectPayload() {
  const profile = element("profile").value || null;
  if (element("enabled").checked && !profile) throw new Error("Select a default model profile before enabling Hunch.");
  const stageProfiles = {};
  for (const stage of ["investigate", "refine"]) if (element(`${stage}-profile`).value) stageProfiles[stage] = element(`${stage}-profile`).value;
  return {expected_revision: state.configuration.revision, settings: {
    enabled: element("enabled").checked, profile, stage_profiles: stageProfiles,
    instructions: element("instructions").value, use_linked_repositories: element("use-linked").checked,
    repositories: jsonField("repository-policies", true),
    mcp_servers: Array.from(element("mcp-servers").querySelectorAll("input:checked")).map(input => input.value)
  }};
}

function profilePayload() {
  const name = element("model-name").value.trim();
  if (!/^[A-Za-z][A-Za-z0-9_-]*$/.test(name)) throw new Error("Use a profile name beginning with a letter and containing letters, digits, hyphens or underscores.");
  const profile = {};
  for (const [key, id] of Object.entries(modelFields)) {
    const value = element(id).value.trim();
    if (!value) continue;
    profile[key] = numericFields.has(key) ? Number(value) : value;
    if (numericFields.has(key) && (!Number.isFinite(profile[key]) || (key !== "timeout_seconds" && !Number.isSafeInteger(profile[key])) || profile[key] < (key === "output_validation_retries" ? 0 : Number.MIN_VALUE))) {
      throw new Error(`${id.replaceAll("-", " ")} has an invalid number.`);
    }
  }
  if (!profile.model || !profile.base_url) throw new Error("Model ID and API endpoint are required.");
  let endpoint;
  try { endpoint = new URL(profile.base_url); } catch { throw new Error("Enter a valid HTTP(S) API endpoint."); }
  if (!["https:", "http:"].includes(endpoint.protocol) || endpoint.username || endpoint.password || endpoint.search || endpoint.hash) throw new Error("Use an HTTP(S) API endpoint without credentials, query parameters or fragments.");
  profile.settings = jsonField("model-settings"); profile.sdk_profile = jsonField("sdk-profile");
  const body = {name, expected_revision: state.selected?.revision || 0, profile};
  if (element("api-key").value) body.api_key = element("api-key").value;
  else if (!state.selected) throw new Error("An API key is required for a new profile.");
  return body;
}

element("reload").addEventListener("click", () => perform(async () => renderConfiguration(await request(app.dataset.api))));
element("profile-editor-select").addEventListener("change", event => renderProfile(event.target.value));
element("project-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!state.configuration?.can_edit_project) return;
  perform(async () => {
    renderConfiguration(await request(app.dataset.api, "POST", projectPayload()));
    element("status").textContent = "Project settings saved. New stages use the updated settings.";
  }, "Saving project settings…");
});
element("model-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!state.configuration?.can_manage_profiles || state.selected?.source === "deployment") return;
  perform(async () => {
    const body = profilePayload();
    await request(app.dataset.profiles, "POST", body);
    element("api-key").value = "";
    await refreshProfiles(body.name);
    element("status").textContent = "Model profile saved. New stages use the updated profile.";
  }, "Saving model profile…");
});
element("delete-model").addEventListener("click", () => {
  if (!state.configuration?.can_manage_profiles || !state.selected || state.selected.source === "deployment") return;
  if (!window.confirm(`Delete model profile ${state.selected.name}? Profiles used by a project cannot be deleted.`)) return;
  perform(async () => {
    await request(app.dataset.profiles, "DELETE", {name: state.selected.name, expected_revision: state.selected.revision});
    await refreshProfiles("");
    element("status").textContent = "Model profile deleted.";
  }, "Deleting model profile…");
});
perform(async () => renderConfiguration(await request(app.dataset.api)));
