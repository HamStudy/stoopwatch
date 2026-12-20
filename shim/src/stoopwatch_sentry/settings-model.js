/** Form state and transport, independent of the DOM. Credentials stay in memory. */
export const clone = value => JSON.parse(JSON.stringify(value));
const canonical = value => JSON.stringify(value, (_key, item) => item && typeof item === "object" && !Array.isArray(item) ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item);
export const same = (left, right) => canonical(left) === canonical(right);
export const present = value => value !== "" && value !== null && value !== undefined;
export const matching = (rows, query, fields = ["label", "id"]) => rows.filter(row => fields.some(key => String(row[key] || "").toLowerCase().includes(query.trim().toLowerCase())));
export const fieldId = path => `error-${path.replaceAll(".", "-")}`;
export function suggestedProfileName(provider, model, existingNames = []) {
  if (!model?.trim()) return "";
  const slug = value => String(value).normalize("NFKD").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  let base = [slug(provider), slug(model)].filter(Boolean).join("-") || "model";
  if (!/^[a-z]/.test(base)) base = `model-${base}`;
  const existing = new Set(existingNames.map(name => name.toLowerCase()));
  let name = base, suffix = 2;
  while (existing.has(name.toLowerCase())) name = `${base}-${suffix++}`;
  return name;
}
export function connectionNeedsAttention(profile, provider) {
  if (!provider) return false;
  const endpoint = value => String(value || "").trim().replace(/\/+$/, "");
  if (provider.base_url_required && !present(profile.base_url)) return true;
  if (profile.base_url && endpoint(profile.base_url) !== endpoint(provider.default_base_url)) return true;
  if (profile.api_mode !== provider.api_modes[0]?.value) return true;
  return (provider.option_fields || []).some(field =>
    field.required && !present(profile.provider_options?.[field.name]) ||
    present(profile.provider_options?.[field.name]) && profile.provider_options[field.name] !== field.default);
}
export function matchingModel(profile, models = []) {
  const matches = models.filter(model => (model.catalog_model || model.id) === (profile.catalog_model || profile.model) &&
    (!profile.catalog_provider || model.catalog_provider === profile.catalog_provider));
  return matches.length === 1 ? matches[0] : null;
}
export function modelDetailsMode(profile, provider) {
  if (present(profile.context_window) || present(profile.output_limit)) return "manual";
  if (provider?.catalog_selection_sets_model === false || profile.catalog_model && profile.catalog_model !== profile.model) return "catalog";
  return "auto";
}
export function hasModelLimits(model) {
  return [model?.context_window, model?.output_limit].every(value => Number.isSafeInteger(value) && value > 0) && model.output_limit <= model.context_window;
}
export class FormError extends Error {
  constructor(message, fields = {}, status = 0) { super(message); this.fields = fields; this.status = status; }
}
export function jsonObject(text, path, array = false) {
  let result;
  try { result = JSON.parse(text || (array ? "[]" : "{}")); } catch { throw new FormError("Review the highlighted fields.", {[path]: "Enter valid JSON."}); }
  if (array ? !Array.isArray(result) : !result || Array.isArray(result) || typeof result !== "object") throw new FormError("Review the highlighted fields.", {[path]: `Enter a JSON ${array ? "array" : "object"}.`});
  return result;
}
export function typedField(value, field, path, errors) {
  if (!present(value)) { if (field.required) errors[path] = `${field.label} is required.`; return undefined; }
  if (field.type === "number") {
    const numeric = Number(value);
    if (!Number.isFinite(numeric) || (present(field.min) && numeric < field.min) || (present(field.max) && numeric > field.max)) errors[path] = `Enter a number${present(field.min) ? ` of at least ${field.min}` : ""}${present(field.max) ? ` and at most ${field.max}` : ""}.`;
    return numeric;
  }
  if (field.type === "checkbox") return !!value;
  if (field.options && !field.options.some(option => String(option.value) === String(value))) errors[path] = "Choose an available option.";
  return value;
}
const budgets = ["context_window", "output_limit", "max_output_tokens", "max_iterations", "timeout_seconds", "output_validation_retries"];
export class ProfileDraft {
  constructor(providers, row = null, existingNames = []) {
    this.providers = providers; this.row = row ? clone(row) : null; this.name = row?.name || "";
    this.existingNames = existingNames; this.generatedName = "";
    const provider = providers.find(item => item.id === row?.profile.provider) || providers.find(item => item.available);
    this.profile = row ? clone(row.profile) : this.defaults(provider);
    for (const key of Object.keys(this.profile)) if (this.profile[key] === null) delete this.profile[key];
    this.profile.auth_mode ||= provider?.auth_modes[0]?.id || "api_key";
    this.profile.provider_options ||= {}; this.profile.settings ||= {}; this.profile.sdk_profile ||= {};
    this.credentials = {}; this.clearCredentials = new Set();
    this.stored = new Set(row?.credential_fields || []);
    this.baseline = this.snapshot();
  }
  defaults(provider) {
    return {provider: provider?.id || "", model: "", base_url: provider?.default_base_url || null,
      api_mode: provider?.api_modes[0]?.value || "chat", auth_mode: provider?.auth_modes[0]?.id || "api_key",
      provider_options: Object.fromEntries((provider?.option_fields || []).filter(field => present(field.default)).map(field => [field.name, field.default])),
      settings: {}, sdk_profile: {}, output_validation_retries: 2};
  }
  get provider() { return this.providers.find(item => item.id === this.profile.provider); }
  get auth() { return this.provider?.auth_modes.find(item => item.id === this.profile.auth_mode); }
  get deployment() { return this.row?.source === "deployment"; }
  snapshot() { return {name: this.name, profile: clone(this.profile), credentials: {...this.credentials}, clear: [...this.clearCredentials].sort()}; }
  get dirty() { return !same(this.snapshot(), this.baseline); }
  suggestName(existingNames = this.existingNames) {
    this.existingNames = existingNames;
    if (this.row || this.name && this.name !== this.generatedName) return;
    this.generatedName = suggestedProfileName(this.profile.provider, this.profile.model, existingNames);
    this.name = this.generatedName;
  }
  changeProvider(id) {
    const next = this.providers.find(item => item.id === id);
    if (!next || id === this.profile.provider) return;
    const keep = Object.fromEntries(budgets.filter(key => !["context_window", "output_limit"].includes(key) && present(this.profile[key])).map(key => [key, this.profile[key]]));
    this.profile = {...this.defaults(next), ...keep}; this.credentials = {}; this.clearCredentials = new Set(this.stored);
    this.suggestName();
  }
  changeAuth(id) {
    if (id === this.profile.auth_mode) return;
    this.profile.auth_mode = id; this.credentials = {}; this.clearCredentials = new Set(this.stored);
  }
  setCredential(name, value) { if (value) { this.credentials[name] = value; this.clearCredentials.delete(name); } else delete this.credentials[name]; }
  clearCredential(name, clear) { if (clear) { this.clearCredentials.add(name); delete this.credentials[name]; } else this.clearCredentials.delete(name); }
  retained(name) {
    return this.stored.has(name) && !this.clearCredentials.has(name) && this.profile.provider === this.row?.profile.provider && this.profile.auth_mode === (this.row?.profile.auth_mode || "api_key");
  }
  selectModel(model, {preserveIdentifier = false} = {}) {
    this.profile.catalog_provider = model.catalog_provider;
    this.profile.catalog_model = model.catalog_model || model.id;
    if (!preserveIdentifier && this.provider?.catalog_selection_sets_model !== false) this.profile.model = model.id;
    delete this.profile.context_window; delete this.profile.output_limit;
    this.suggestName();
  }
  setModelDetailsMode(mode) {
    if (mode !== "catalog") { delete this.profile.catalog_provider; delete this.profile.catalog_model; }
    if (mode !== "manual") { delete this.profile.context_window; delete this.profile.output_limit; }
  }
  payload({validate = true} = {}) {
    if (this.deployment) return {name: this.name, expected_revision: this.row.revision || 0};
    const errors = {}, profile = clone(this.profile), provider = this.provider;
    this.suggestName();
    this.name = this.name.trim();
    if ((present(this.name) || present(profile.model)) && !/^[A-Za-z][A-Za-z0-9_-]*$/.test(this.name)) errors.name = "Start with a letter; use letters, numbers, hyphens and underscores.";
    if (!provider?.available) errors["profile.provider"] = provider?.unavailable_reason || "Choose an available provider.";
    if (!profile.model?.trim()) errors["profile.model"] = `Enter or select a ${provider?.model_label?.toLowerCase() || "model ID"}.`;
    if (provider?.base_url_required && !profile.base_url) errors["profile.base_url"] = "This provider requires an API endpoint.";
    if (profile.base_url) {
      try { const url = new URL(profile.base_url); if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) throw new Error(); }
      catch { errors["profile.base_url"] = "Enter an HTTP(S) URL without credentials, query parameters or fragments."; }
    }
    if (!provider?.api_modes.some(mode => mode.value === profile.api_mode)) errors["profile.api_mode"] = "Choose an available API mode.";
    if (!this.auth) errors["profile.auth_mode"] = "Choose an authentication method.";
    for (const [group, fields] of [["provider_options", provider?.option_fields], ["settings", provider?.setting_fields]]) {
      profile[group] ||= {};
      for (const field of fields || []) {
        const value = typedField(profile[group][field.name], field, `profile.${group}.${field.name}`, errors);
        if (value === undefined) delete profile[group][field.name]; else profile[group][field.name] = value;
      }
    }
    for (const key of budgets) {
      if (!present(profile[key])) { delete profile[key]; continue; }
      const number = Number(profile[key]), minimum = key === "output_validation_retries" ? 0 : Number.MIN_VALUE;
      if (!Number.isFinite(number) || number < minimum || (key !== "timeout_seconds" && !Number.isSafeInteger(number))) errors[`profile.${key}`] = `Enter ${key === "timeout_seconds" ? "a positive number" : key === "output_validation_retries" ? "a nonnegative whole number" : "a positive whole number"}.`;
      profile[key] = number;
    }
    if (profile.max_output_tokens && profile.output_limit && profile.max_output_tokens > profile.output_limit) errors["profile.max_output_tokens"] = "The response limit exceeds the model's output capacity.";
    for (const field of this.auth?.fields || []) if (field.required && !this.credentials[field.name] && !this.retained(field.name)) errors[`credentials.${field.name}`] = `Enter ${field.label.toLowerCase()}.`;
    if (validate && Object.keys(errors).length) throw new FormError("Review the highlighted fields.", errors);
    return {name: this.name, expected_revision: this.row?.revision || 0, profile, credentials: {...this.credentials}, clear_credentials: [...this.clearCredentials].filter(name => this.auth?.fields.some(field => field.name === name))};
  }
}
export class ProjectDraft {
  constructor(configuration) { this.revision = configuration.revision; this.settings = clone(configuration.settings); this.baseline = clone(this.settings); }
  get dirty() { return !same(this.settings, this.baseline); }
  payload() {
    if (this.settings.enabled && !this.settings.profile) throw new FormError("Choose a default model profile before enabling Hunch.", {"project.profile": "Choose a default model profile."});
    return {expected_revision: this.revision, settings: clone(this.settings)};
  }
}
export function projectDraftAfterSelection(configuration, previous) {
  const next = new ProjectDraft(configuration);
  for (const [key, value] of Object.entries(previous.settings)) {
    if (!["enabled", "profile"].includes(key) && !same(value, previous.baseline[key])) next.settings[key] = clone(value);
  }
  return next;
}
export class SettingsApi {
  constructor(csrf, fetcher = globalThis.fetch) { this.csrf = csrf; this.fetcher = fetcher; }
  async request(url, method = "GET", body, signal) {
    return (await this.exchange(url, method, body, signal)).data;
  }
  async list(url, origin) {
    const rows = [], visited = new Set();
    while (url) {
      const target = new URL(url, origin);
      if (target.origin !== origin || target.username || target.password || visited.has(target.href)) throw new FormError("The repository list returned an invalid pagination link. Refresh and retry.");
      visited.add(target.href);
      const {data, headers} = await this.exchange(target.href);
      if (!Array.isArray(data)) throw new FormError("The service returned an unreadable repository list. Refresh and retry.");
      rows.push(...data);
      url = (headers?.get("Link") || "").split(",").find(part => /rel="next"/.test(part) && /results="true"/.test(part))?.match(/<([^>]+)>/)?.[1];
    }
    return rows;
  }
  async exchange(url, method = "GET", body, signal) {
    let response;
    try {
      response = await this.fetcher.call(globalThis, url, {method, credentials: "same-origin", signal,
        headers: {Accept: "application/json", ...(["GET", "HEAD"].includes(method) ? {} : {"X-CSRFToken": this.csrf}), ...(body === undefined ? {} : {"Content-Type": "application/json"})},
        ...(body === undefined ? {} : {body: JSON.stringify(body)})});
    } catch (error) {
      if (error.name === "AbortError") throw error;
      throw new FormError("The service could not be reached. Your edits have been kept. Check your connection and retry.");
    }
    let data;
    try { data = response.status === 204 ? null : await response.json(); } catch { throw new FormError("The service returned an unreadable response. Your edits have been kept."); }
    if (!response.ok) {
      const message = response.status === 409 ? "These settings changed elsewhere. Your edits have been kept. Copy any changes you need, then reload the saved settings."
        : response.status === 403 ? "Your current Sentry permissions do not allow this operation. Your edits have been kept."
          : data.message || data.detail || "The request failed. Your edits have been kept; retry or check the service logs.";
      throw new FormError(message, data.field_errors || {}, response.status);
    }
    return {data, headers: response.headers};
  }
}
export function probePayload(draft, timeout, iterations, billable) {
  const body = draft.payload();
  if (billable) {
    const errors = {};
    if (!Number.isFinite(Number(timeout)) || Number(timeout) <= 0) errors["test.timeout"] = "Enter a positive test timeout.";
    if (!Number.isSafeInteger(Number(iterations)) || Number(iterations) < 2) errors["test.iterations"] = "Allow at least two model calls to verify a tool result.";
    if (Object.keys(errors).length) throw new FormError("Review the test limits.", errors);
    return {...body, confirm_billable: true, timeout_seconds: Number(timeout), max_iterations: Number(iterations)};
  }
  return body;
}
