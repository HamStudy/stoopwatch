import {ProfileDraft, ProjectDraft, SettingsApi, FormError, clone, matching, fieldId, jsonObject, present, probePayload, connectionNeedsAttention, projectDraftAfterSelection, matchingModel, modelDetailsMode, hasModelLimits} from "./settings-model.js";

const scalarFields = {model: "model", base_url: "base-url", api_mode: "api-mode", auth_mode: "auth-mode",
  context_window: "context-window",
  output_limit: "output-limit", max_output_tokens: "max-output-tokens", max_iterations: "max-iterations",
  timeout_seconds: "timeout-seconds", output_validation_retries: "output-validation-retries"};
const numeric = new Set(["context_window", "output_limit", "max_output_tokens", "max_iterations", "timeout_seconds", "output_validation_retries"]);
const displayTokens = value => present(value) ? `${Number(value).toLocaleString()} tokens` : "Not published";

export class SettingsPage {
  constructor(app, {document: doc = document, window: win = window, fetcher = globalThis.fetch} = {}) {
    this.app = app; this.doc = doc; this.win = win; this.api = new SettingsApi(app.dataset.csrf, fetcher);
    this.configuration = null; this.setup = null; this.profiles = []; this.draft = null; this.project = null;
    this.busy = false; this.catalog = null; this.catalogBusy = false; this.catalogSequence = 0; this.custom = false;
    this.invalidModelJSON = false; this.invalidProjectJSON = false; this.activeProbe = null;
    this.repositories = {linked: [], available: [], loaded: false, busy: false, linkedReady: false, availableReady: false};
    this.popup = new URL(win.location.href).searchParams.get("popup") === "1" && !!win.opener;
    this.closingPopup = false; this.el("return-to-issue").hidden = !this.popup;
    this.on = (id, event, handler) => this.el(id).addEventListener(event, handler);
    this.bind();
  }
  el(id) { return this.doc.getElementById(id); }
  node(tag, text, attrs = {}) {
    const node = this.doc.createElement(tag); if (text !== undefined) node.textContent = text;
    for (const [key, value] of Object.entries(attrs)) key === "class" ? node.className = value : node.setAttribute(key, value);
    return node;
  }
  option(select, value, label, disabled = false) { const node = this.node("option", label); node.value = value; node.disabled = disabled; node.title = label; select.append(node); }
  status(message) { this.el("status").textContent = message; }
  get modelDirty() { return !!this.draft?.dirty || this.invalidModelJSON; }
  get projectDirty() { return !!this.project?.dirty || this.invalidProjectJSON; }
  get canManage() { return this.configuration?.can_manage_profiles === true; }
  get canEdit() { return this.configuration?.can_edit_project === true; }
  get needsProjectSelection() { return !!this.configuration && (!this.configuration.settings.enabled || !this.configuration.settings.profile); }
  guard(message, dirty) { return !dirty || this.win.confirm(message); }
  bind() {
    this.on("models-tab", "click", () => this.tab("models")); this.on("project-tab", "click", () => this.tab("project"));
    for (const current of ["models", "project"]) this.on(`${current}-tab`, "keydown", event => {
      if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) { event.preventDefault(); const target = event.key === "Home" ? "models" : event.key === "End" ? "project" : current === "models" ? "project" : "models"; this.tab(target); this.el(`${target}-tab`).focus(); }
    });
    this.on("go-project", "click", () => this.tab("project")); this.on("go-models", "click", () => this.tab("models"));
    this.on("return-to-issue", "click", () => this.closePopup());
    this.on("refresh-repositories", "click", () => this.loadRepositories());
    this.on("repository-search", "input", () => this.renderRepositories());
    this.on("repository-picker", "change", () => this.repositoryPermissions());
    this.on("link-repository", "click", () => this.linkRepository(this.el("repository-picker").value));
    this.on("reload", "click", () => { if (this.guard("Discard unsaved profile and project changes and reload saved settings?", this.modelDirty || this.projectDirty)) this.load(); });
    this.on("profile-search", "input", () => this.renderProfileList());
    this.on("profile-editor-select", "change", event => this.switchProfile(event.target.value));
    this.on("new-profile", "click", () => this.switchProfile(""));
    this.on("provider-search", "input", () => this.renderProviders());
    this.on("provider", "change", event => {
      const value = event.target.value;
      if (!this.draft || value === this.draft.profile.provider) return;
      if (!this.guard("Changing provider resets this profile's model, credentials and provider-specific settings. Continue?", !!this.draft.profile.model || this.draft.stored.size > 0 || Object.keys(this.draft.credentials).length > 0)) { event.target.value = this.draft.profile.provider; return; }
      this.draft.changeProvider(value); this.metadataMode = modelDetailsMode(this.draft.profile, this.draft.provider);
      this.custom = this.draft.provider?.catalog_selection_sets_model === false; this.modelChoiceTouched = false;
      this.renderDraft(); this.fetchCatalog(); this.changed();
    });
    this.on("auth-mode", "change", event => {
      const value = event.target.value;
      if (!this.guard("Changing authentication requires new credentials. Continue?", this.draft.stored.size > 0 || Object.keys(this.draft.credentials).length > 0)) { event.target.value = this.draft.profile.auth_mode; return; }
      this.draft.changeAuth(value); this.renderCredentials(); this.changed();
    });
    this.on("reset-endpoint", "click", () => { this.el("base-url").value = this.draft.provider?.default_base_url || ""; this.collectModel(); this.changed(); });
    this.on("catalog-mode", "click", () => this.setCustom(false)); this.on("custom-mode", "click", () => this.setCustom(true));
    this.on("model-details-source", "change", event => {
      this.metadataMode = event.target.value; this.draft.setModelDetailsMode(this.metadataMode);
      for (const key of ["context_window", "output_limit"]) this.el(scalarFields[key]).value = this.draft.profile[key] ?? "";
      this.renderCatalog(); this.renderCapabilities(this.selectedModel()); this.changed();
    });
    this.on("model-search", "input", () => this.renderCatalog());
    this.on("catalog-provider", "change", event => this.fetchCatalog({source: event.target.value}));
    this.on("refresh-catalog", "click", () => this.fetchCatalog({source: this.el("catalog-provider").value, refresh: true}));
    this.on("model-picker", "change", event => {
      const model = this.catalog?.models.find(item => this.modelKey(item) === event.target.value); if (!model) return;
      this.draft.selectModel(model, {preserveIdentifier: this.custom});
      this.renderProfileName();
      for (const key of ["model", "context_window", "output_limit"]) this.el(scalarFields[key]).value = this.draft.profile[key] ?? "";
      this.clearErrors(); this.renderModelDetails(); this.renderCapabilities(model); this.changed();
    });
    this.on("model-form", "input", event => {
      if (["provider-search", "model-search", "provider", "auth-mode", "model-picker", "catalog-provider", "model-details-source", "test-timeout", "test-iterations"].includes(event.target.id)) return;
      this.collectModel(); this.renderModelDetails(); this.renderCapabilities(this.selectedModel()); this.changed();
    });
    this.on("model-form", "change", event => {
      if (["provider", "auth-mode", "model-picker", "catalog-provider", "model-details-source"].includes(event.target.id) || event.target.dataset.credentialClear) return;
      this.collectModel(); this.changed();
    });
    this.on("model-form", "submit", event => { event.preventDefault(); this.saveProfile(); });
    this.on("save-and-use", "click", () => this.saveAndUse());
    this.on("discard-model", "click", () => { if (this.guard("Discard unsaved changes to this profile?", this.modelDirty)) this.openProfile(this.draft?.row?.name || ""); });
    this.on("delete-model", "click", () => this.deleteProfile());
    this.on("validate-model", "click", () => this.probe(false)); this.on("test-model", "click", () => this.probe(true));
    this.on("stop-test", "click", () => this.activeProbe?.abort());
    this.on("use-profile", "click", () => {
      if (!this.canEdit || !this.draft?.row) return;
      this.el("profile").value = this.draft.name; this.collectProject(); this.permissions(); this.tab("project");
      this.status(`Selected ${this.draft.name} for this project. Save project settings to apply it.`);
    });
    for (const event of ["input", "change"]) this.on("project-form", event, () => { this.collectProject(); this.permissions(); });
    this.on("project-form", "submit", event => { event.preventDefault(); this.saveProject(); });
    this.on("discard-project", "click", () => {
      if (this.guard("Discard unsaved project changes?", this.projectDirty)) { this.project = new ProjectDraft(this.configuration); this.invalidProjectJSON = false; this.renderProject(); this.permissions(); }
    });
    this.win.addEventListener("beforeunload", event => { if (!this.closingPopup && (this.modelDirty || this.projectDirty || this.activeProbe || this.repositories.mutating)) { event.preventDefault(); event.returnValue = ""; } });
  }
  notifySaved(scope) {
    if (!this.popup || !this.win.opener) return;
    // This is a refresh notification only. Never send settings or credentials.
    try { this.win.opener.postMessage({type: "stoopwatch:configuration-saved", scope}, this.win.location.origin); }
    catch { /* A closed opener must not turn an acknowledged save into a failure. */ }
  }
  closePopup() {
    if (!this.popup || this.busy || this.repositories?.mutating || !this.guard("Close settings and discard unsaved changes?", this.modelDirty || this.projectDirty)) return;
    this.closingPopup = true; this.win.close();
  }
  tab(name) {
    for (const section of ["models", "project"]) {
      this.el(`${section}-tab`).setAttribute("aria-selected", String(section === name)); this.el(`${section}-tab`).tabIndex = section === name ? 0 : -1;
      this.el(`${section}-panel`).hidden = section !== name;
    }
    if (name === "project" && this.configuration && !this.repositories.loaded) this.loadRepositories();
  }
  clearErrors() {
    this.pendingErrorFocus = null;
    this.el("error").hidden = true;
    for (const node of this.app.querySelectorAll(".field-error")) { node.hidden = true; node.textContent = ""; }
    for (const node of this.app.querySelectorAll('[aria-invalid="true"]')) node.removeAttribute("aria-invalid");
  }
  showError(error) {
    this.el("error").textContent = error.message || "The service could not be reached. Your edits have been kept. Check your connection and retry.";
    this.el("error").hidden = false;
    let focus;
    for (const [path, message] of Object.entries(error.fields || {})) {
      let node = this.el(fieldId(path));
      if (!node && path.startsWith("profile.settings.")) node = this.el("error-profile-settings");
      if (!node && path.startsWith("profile.sdk_profile.")) node = this.el("error-profile-sdk_profile");
      if (node) {
        node.textContent = String(message); node.hidden = false;
        const input = Array.from(this.app.querySelectorAll(`[aria-describedby~="${node.id}"]`)).find(field => !field.closest("[hidden]"));
        if (input) { input.setAttribute("aria-invalid", "true"); focus ||= input; }
        let parent = node.parentElement;
        while (parent && parent !== this.app) { if (parent.tagName === "DETAILS") parent.open = true; parent = parent.parentElement; }
      }
    }
    this.pendingErrorFocus = focus;
    this.focusError();
  }
  focusError() {
    const field = this.pendingErrorFocus;
    // Saving disables the fieldset. Native focus is ignored until its controls
    // are enabled again; keep the target through the operation's finally block.
    if (!field || this.busy || field.matches?.(":disabled")) return;
    field.focus(); this.pendingErrorFocus = null;
  }
  async work(fn, message, errorContext) {
    if (this.busy) return;
    this.busy = true; this.clearErrors(); this.status(message); this.permissions();
    try { await fn(); } catch (error) {
      if (errorContext === "project" && error.fields) {
        error.fields = Object.fromEntries(Object.entries(error.fields).map(([path, value]) => {
          path = path.replace(/^settings\./, "");
          if (path === "profile" || path === "profile.profile") path = "project.profile";
          else if (path.startsWith("repositories") || path.startsWith("profile.repositories")) path = "project.repositories";
          return [path, value];
        }));
      }
      this.showError(error); this.status("The operation did not complete. Your current edits have been kept.");
    }
    finally { this.busy = false; this.permissions(); this.focusError(); }
  }
  async load() {
    await this.work(async () => {
      const selected = this.draft?.row?.name;
      const [project, setup] = await Promise.allSettled([this.api.request(this.app.dataset.api), this.api.request(this.app.dataset.setup)]);
      if (project.status !== "fulfilled") throw project.reason;
      this.configuration = project.value; this.project = new ProjectDraft(project.value); this.profiles = project.value.profiles || [];
      this.invalidProjectJSON = false; this.renderProject();
      if (setup.status === "fulfilled") {
        this.setup = setup.value; this.el("test-timeout").value = setup.value.probe_defaults.timeout_seconds;
        this.el("test-iterations").value = setup.value.probe_defaults.max_iterations;
        this.openProfile(selected || this.profiles[0]?.name || "");
        this.status("Settings loaded. Model checks run only when you request them.");
      } else { this.setup = null; this.draft = null; this.renderProfileList(); this.showError(setup.reason); this.status("Project settings loaded. Model setup is unavailable; reload to retry."); }
    }, "Loading your configuration…");
    if (this.configuration && !this.el("project-panel").hidden) await this.loadRepositories();
  }
  renderProfileList() {
    const select = this.el("profile-editor-select"), selected = this.draft?.row?.name || "";
    select.replaceChildren();
    const filtered = matching(this.profiles, this.el("profile-search").value, ["name"]);
    for (const row of this.profiles) if (filtered.includes(row) || row.name === selected) this.option(select, row.name, `${row.name}${row.source === "deployment" ? " · deployment" : ""}`);
    select.value = selected;
    this.el("profile-count").textContent = this.profiles.length;
    this.el("profiles-empty").hidden = filtered.length > 0;
    this.el("profiles-empty").textContent = this.profiles.length ? "No matching profiles." : "No profiles yet. Create one to connect your first model.";
  }
  switchProfile(name) {
    if (this.busy || !this.setup) return;
    if (!this.guard("Discard unsaved changes to this profile? Project changes will be kept.", this.modelDirty)) { this.el("profile-editor-select").value = this.draft?.row?.name || ""; return; }
    this.openProfile(name);
  }
  openProfile(name) {
    this.draft = new ProfileDraft(this.setup.providers, this.profiles.find(row => row.name === name), this.profiles.map(row => row.name));
    this.metadataMode = modelDetailsMode(this.draft.profile, this.draft.provider);
    this.invalidModelJSON = false; this.modelChoiceTouched = false;
    this.custom = this.metadataMode !== "auto" || !!this.draft.profile.model && !this.draft.profile.catalog_model;
    this.catalog = null; this.el("provider-search").value = ""; this.el("model-search").value = "";
    this.clearErrors(); this.el("test-result").hidden = true; this.renderProfileList(); this.renderDraft(); this.fetchCatalog(); this.permissions();
  }
  renderProviders() {
    const select = this.el("provider"), current = this.draft.profile.provider; select.replaceChildren();
    const rows = matching(this.setup.providers, this.el("provider-search").value, ["id", "label", "description"]);
    for (const provider of this.setup.providers) if (rows.includes(provider) || provider.id === current) this.option(select, provider.id, provider.label + (!provider.available ? " · unavailable" : ""), !provider.available);
    select.value = current;
    const search = this.el("provider-search").value.trim();
    const unavailable = rows.filter(provider => !provider.available && (search || provider.id === current)), reasons = this.el("unavailable-providers");
    reasons.hidden = !unavailable.length; reasons.replaceChildren();
    if (unavailable.length) {
      const details = this.node("details"), summary = this.node("summary", `Why ${unavailable.length === 1 ? "this provider is" : "these providers are"} unavailable`);
      details.open = !!search || unavailable.some(provider => provider.id === current);
      details.append(summary);
      for (const provider of unavailable) details.append(this.node("p", `${provider.label}: ${provider.unavailable_reason}`, {class: "help"}));
      reasons.append(details);
    }
  }
  renderDraft() {
    const {profile, provider, row} = this.draft; this.renderProviders();
    this.renderProfileName();
    this.el("model-source").textContent = row ? `${this.draft.deployment ? "Deployment profile · read only" : "Organization profile"} · revision ${row.revision}` : "New organization profile";
    this.el("editor-title").textContent = row?.name || "Connect a model";
    this.el("provider-help").textContent = provider?.unavailable_reason || provider?.description || "Provider unavailable. Choose a supported provider.";
    for (const [id, options] of [["api-mode", provider?.api_modes], ["auth-mode", provider?.auth_modes?.map(mode => ({value: mode.id, label: mode.label}))]]) {
      this.el(id).replaceChildren(); for (const option of options || []) this.option(this.el(id), option.value, option.label);
    }
    this.el("api-mode-field").hidden = (provider?.api_modes.length || 0) < 2;
    this.el("auth-mode-field").hidden = (provider?.auth_modes.length || 0) < 2;
    this.el("authentication-details").hidden = (provider?.auth_modes.length || 0) < 2;
    this.el("authentication-details").open = profile.auth_mode !== provider?.auth_modes[0]?.id;
    for (const [key, id] of Object.entries(scalarFields)) this.el(id).value = profile[key] ?? "";
    this.el("endpoint-field").hidden = provider?.base_url_supported === false;
    this.el("endpoint-optional").textContent = provider?.base_url_required ? "required" : "optional override";
    this.el("endpoint-help").textContent = provider?.default_base_url ? `Provider default: ${provider.default_base_url}` : "Use the API base URL for this deployment. Credentials belong in the fields below.";
    this.el("reset-endpoint").disabled = !provider?.default_base_url;
    this.el("connection-details").open = connectionNeedsAttention(profile, provider);
    this.el("custom-model-help").textContent = provider?.model_help || "The exact model or deployment ID accepted by your endpoint. Hunch looks up recognized models automatically.";
    const label = this.app.querySelector('label[for="model"]'); label.textContent = provider?.model_label || "Model ID";
    this.renderFields("provider-options", provider?.option_fields || [], profile.provider_options, "option", "profile.provider_options");
    this.renderFields("generation-settings", provider?.setting_fields || [], profile.settings, "setting", "profile.settings");
    const regular = new Set(provider?.setting_fields.map(field => field.name));
    this.el("model-settings").value = JSON.stringify(Object.fromEntries(Object.entries(profile.settings || {}).filter(([key]) => !regular.has(key))), null, 2);
    this.el("sdk-profile").value = JSON.stringify(profile.sdk_profile || {}, null, 2);
    this.el("sdk-details").open = Object.keys(profile.sdk_profile || {}).length > 0 || Object.keys(profile.settings || {}).some(key => !regular.has(key));
    this.el("behavior-details").open = Object.keys(profile.settings || {}).length > 0 || Object.keys(profile.sdk_profile || {}).length > 0 ||
      ["max_output_tokens", "max_iterations", "timeout_seconds"].some(key => present(profile[key])) ||
      present(profile.output_validation_retries) && profile.output_validation_retries !== 2;
    this.renderCredentials(); this.setCustom(this.custom, false); this.renderCapabilities(null);
  }
  renderProfileName() {
    this.el("model-name").value = this.draft.name;
    this.el("profile-name-preview").textContent = this.draft.name || "chosen automatically";
  }
  renderFields(containerId, fields, values, prefix, pathPrefix) {
    const container = this.el(containerId); container.replaceChildren();
    for (const field of fields) {
      const path = `${pathPrefix}.${field.name}`, id = `${prefix}-${field.name}`, error = fieldId(path), helpId = `${id}-help`;
      const wrapper = this.node("div", undefined, {class: "field"});
      const label = this.node("label", `${field.label}${field.required ? "" : " · optional"}`, {for: id});
      const input = this.node(field.type === "select" ? "select" : field.type === "textarea" ? "textarea" : "input", undefined, {id, "aria-describedby": `${helpId} ${error}`});
      if (input.tagName === "INPUT") input.type = field.type;
      if (field.type === "select") { this.option(input, "", field.required ? "Choose…" : "Provider default"); for (const choice of field.options || []) this.option(input, choice.value, choice.label); }
      if (field.type === "textarea") input.rows = 5;
      input.autocomplete = "off"; input.dataset.path = path;
      for (const key of ["min", "max", "step", "placeholder"]) if (present(field[key])) input.setAttribute(key, field[key]);
      if (field.type === "number" && !present(field.step)) input.step = "any";
      if (field.type === "checkbox") input.checked = !!values?.[field.name]; else input.value = values?.[field.name] ?? "";
      const help = this.node("p", field.help || "", {id: helpId, class: "help"});
      const errorNode = this.node("p", "", {id: error, class: "field-error"}); errorNode.hidden = true;
      wrapper.append(label, input, help, errorNode); container.append(wrapper);
    }
  }
  renderCredentials() {
    const auth = this.draft.auth; this.el("auth-help").textContent = auth?.description || "";
    this.renderFields("credential-fields", auth?.fields || [], this.draft.credentials, "credential", "credentials");
    for (const field of auth?.fields || []) {
      const input = this.el(`credential-${field.name}`), wrapper = input.parentElement;
      input.autocomplete = "new-password"; input.spellcheck = false;
      if (field.type === "password" || field.type === "text") {
        input.type = "password";
        const reveal = this.node("button", "Show", {type: "button", class: "text-button reveal-secret", "aria-label": `Show entered ${field.label.toLowerCase()}`, "aria-pressed": "false"});
        reveal.addEventListener("click", () => { const show = input.type === "password"; input.type = show ? "text" : "password"; reveal.textContent = show ? "Hide" : "Show"; reveal.setAttribute("aria-pressed", String(show)); reveal.setAttribute("aria-label", `${show ? "Hide" : "Show"} entered ${field.label.toLowerCase()}`); });
        wrapper.append(reveal);
      }
      const retained = this.draft.retained(field.name);
      input.placeholder = retained ? "Stored securely — leave blank to keep" : `Enter ${field.label.toLowerCase()}`;
      input.disabled = !this.setup.encryption_available;
      if (this.draft.stored.has(field.name) && this.draft.profile.provider === this.draft.row?.profile.provider && this.draft.profile.auth_mode === (this.draft.row?.profile.auth_mode || "api_key")) {
        const status = this.node("p", retained ? "● Credential stored" : "Credential will be removed", {class: "secret-status"});
        const label = this.node("label", undefined, {class: "check clear-secret"}), checkbox = this.node("input");
        checkbox.type = "checkbox"; checkbox.id = `clear-${field.name}`; checkbox.checked = this.draft.clearCredentials.has(field.name); checkbox.dataset.credentialClear = field.name;
        checkbox.addEventListener("change", () => { this.draft.clearCredential(field.name, checkbox.checked); if (checkbox.checked) input.value = ""; status.textContent = checkbox.checked ? "Credential will be removed" : "● Credential stored"; input.placeholder = checkbox.checked ? `Enter ${field.label.toLowerCase()}` : "Stored securely — leave blank to keep"; this.changed(); });
        label.append(checkbox, this.node("span", "Remove stored credential when saving")); wrapper.append(status, label);
      }
      input.addEventListener("input", () => { this.draft.setCredential(field.name, input.value); const clear = this.el(`clear-${field.name}`); if (clear && input.value) clear.checked = false; });
    }
    this.el("credential-notice").textContent = auth?.fields.length ? "Leave a stored credential blank to keep it. New values replace it only when you save; tests use the unsaved values." : "This provider configuration does not use stored credentials.";
  }
  setCustom(custom, user = true) {
    if (user) this.modelChoiceTouched = true;
    this.custom = custom || this.draft?.provider?.catalog_selection_sets_model === false;
    if (user && !this.custom) {
      const model = this.selectedModel();
      this.metadataMode = "auto";
      if (model) this.draft.selectModel(model);
      else this.draft.setModelDetailsMode("auto");
      for (const key of ["model", "context_window", "output_limit"]) this.el(scalarFields[key]).value = this.draft.profile[key] ?? "";
      this.renderProfileName(); this.changed();
    }
    this.renderModelDetails();
    if (this.custom && user) this.el("model").focus();
  }
  selectedModel() {
    return this.metadataMode === "manual" ? null : matchingModel(this.draft?.profile || {}, this.catalog?.models);
  }
  renderModelDetails() {
    const profile = this.draft?.profile || {}, alias = this.draft?.provider?.catalog_selection_sets_model === false;
    const custom = this.custom || alias, metadataMode = this.metadataMode || "auto";
    this.el("catalog-mode").setAttribute("aria-pressed", String(!custom)); this.el("custom-mode").setAttribute("aria-pressed", String(custom));
    this.el("catalog-mode").hidden = alias; this.el("custom-mode").hidden = alias;
    this.el("custom-model-controls").hidden = !custom;
    this.el("model-details-options").hidden = Boolean(!custom || !alias && metadataMode === "auto" && !profile.model);
    this.el("model-details-help").textContent = metadataMode === "auto" && hasModelLimits(this.selectedModel())
      ? "This model was recognized automatically. Change this only if your deployment uses different limits."
      : "For a deployment alias, choose its underlying model. For an unlisted model, use the limits published by its provider.";
    this.el("model-details-source").value = metadataMode;
    this.el("manual-model-limits").hidden = !custom || metadataMode !== "manual";
    this.el("catalog-controls").hidden = custom && metadataMode !== "catalog";
    this.el("model-search-label").textContent = custom ? "Find the underlying model" : "Find a model";
    this.el("model-picker-label").textContent = custom ? "Underlying model" : "Available models";
    this.el("catalog-provider-field").hidden = !(this.catalog?.catalog_providers?.length > 1 &&
      (custom && metadataMode === "catalog" || !this.draft?.provider?.catalog_ids?.length));
  }
  modelKey(row) { return `${row.catalog_provider}/${row.catalog_model || row.id}`; }
  async fetchCatalog({source = "", refresh = false} = {}) {
    if (!this.draft) return;
    const sequence = ++this.catalogSequence; this.catalogBusy = true; this.catalog = null; this.renderCatalog();
    try {
      const url = new URL(this.app.dataset.catalog, this.win.location.href); url.searchParams.set("provider", this.draft.profile.provider);
      if (source) url.searchParams.set("catalog_provider", source);
      if (refresh) url.searchParams.set("refresh", "true");
      const result = await this.api.request(url.href);
      if (sequence !== this.catalogSequence) return;
      this.catalog = result;
      const select = this.el("catalog-provider"), current = source;
      select.replaceChildren(); this.option(select, "", "All available for this provider");
      for (const source of result.catalog_providers || []) this.option(select, source.id, source.name);
      select.value = (result.catalog_providers || []).some(source => source.id === current) ? current : "";
    } catch (error) { if (sequence !== this.catalogSequence) return; this.catalog = {models: [], available: false, warning: "The model list could not be reached. Refresh to retry, or use a custom ID and documented limits."}; }
    finally {
      if (sequence === this.catalogSequence) {
        this.catalogBusy = false; const model = this.selectedModel();
        if (hasModelLimits(model) && !this.modelChoiceTouched && this.metadataMode === "auto") this.custom = false;
        this.renderCatalog(); this.renderCapabilities(model);
      }
    }
  }
  renderCatalog() {
    const picker = this.el("model-picker"); picker.replaceChildren();
    const models = matching(this.catalog?.models || [], this.el("model-search").value, ["id", "name"]).filter(row => !this.el("catalog-provider").value || row.catalog_provider === this.el("catalog-provider").value);
    for (const model of models) this.option(picker, this.modelKey(model), `${model.name || model.id}${model.tool_call === false ? " · no tool calling" : model.tool_call ? " · tools" : " · tools unconfirmed"}`, model.tool_call === false);
    const selected = this.selectedModel();
    picker.value = selected ? this.modelKey(selected) : "";
    this.el("catalog-status").textContent = this.catalogBusy ? "Loading models…" : models.length ? `${models.length} ${models.length === 1 ? "model" : "models"}` : this.catalog?.available === false ? "Model list unavailable. Refresh to retry." : "No matching models. Try another search or use a custom ID.";
    this.el("catalog-warning").hidden = !this.catalog?.warning; this.el("catalog-warning").textContent = this.catalog?.warning || "";
    this.renderModelDetails();
    this.catalogPermissions();
  }
  catalogPermissions() {
    this.el("model-picker").disabled = this.catalogBusy || this.busy || !this.canManage || !!this.draft?.deployment;
    this.el("refresh-catalog").disabled = this.catalogBusy || this.busy;
  }
  renderCapabilities(model) {
    const profile = this.draft?.profile;
    this.el("model-capabilities").hidden = !model && !profile?.model;
    this.el("selected-model-name").textContent = model?.name || profile?.model || "";
    this.el("selected-model-id").textContent = model ? (this.custom && this.metadataMode === "catalog" ? `Limits from ${model.name || model.id}` : "Model details detected automatically")
      : this.metadataMode === "manual" ? "Using the limits you provided" : this.catalogBusy ? "Looking up model details…" : "Model details could not be detected. Choose its underlying model or enter the published limits.";
    const support = model?.tool_call ?? model?.tools;
    this.el("tool-support").textContent = support === true ? "Tool calling" : support === false ? "No tool calling" : "Tools not verified";
    this.el("tool-support").className = `pill ${support === true ? "pill-success" : support === false ? "pill-error" : "pill-warning"}`;
    this.el("detected-context").textContent = displayTokens(profile?.context_window || model?.context_window);
    this.el("detected-output").textContent = displayTokens(profile?.output_limit || model?.output_limit);
    this.el("detected-reasoning").textContent = model?.reasoning === true ? "Supported" : model?.reasoning === false ? "Not listed" : "Not published";
  }
  collectModel(strict = false) {
    if (!this.draft || this.draft.deployment) return;
    this.draft.name = this.el("model-name").value;
    const profile = this.draft.profile;
    const previousModel = profile.model;
    for (const [key, id] of Object.entries(scalarFields)) {
      if (["context_window", "output_limit"].includes(key) && (!this.custom || this.metadataMode !== "manual")) continue;
      const value = this.el(id).value.trim();
      if (value) profile[key] = numeric.has(key) ? Number(value) : value; else delete profile[key];
    }
    profile.model ||= "";
    if (previousModel !== profile.model) {
      this.modelChoiceTouched = true;
      if (this.metadataMode === "auto") this.draft.setModelDetailsMode("auto");
    }
    if (this.custom && this.metadataMode === "manual") this.draft.setModelDetailsMode("manual");
    if (strict && this.custom) {
      const errors = {};
      if (this.metadataMode === "catalog" && !profile.catalog_model) errors["profile.catalog_model"] = "Choose the underlying model from the list.";
      if (this.metadataMode === "manual") for (const [key, label] of [["context_window", "context window"], ["output_limit", "maximum response"]]) {
        if (!present(profile[key])) errors[`profile.${key}`] = `Enter the ${label} published by your provider.`;
      }
      if (Object.keys(errors).length) throw new FormError("Complete the custom model details.", errors);
    }
    try {
      const extra = jsonObject(this.el("model-settings").value, "profile.settings");
      const duplicate = (this.draft.provider?.setting_fields || []).find(field => Object.hasOwn(extra, field.name));
      if (duplicate) throw new FormError("Use the dedicated control for this setting.", {"profile.settings": `Set ${duplicate.label.toLowerCase()} in the control above; remove ${duplicate.name} from additional settings.`});
      profile.settings = extra; profile.sdk_profile = jsonObject(this.el("sdk-profile").value, "profile.sdk_profile"); this.invalidModelJSON = false;
    } catch (error) { this.invalidModelJSON = true; if (strict) throw error; }
    for (const [group, prefix, fields] of [["provider_options", "option", this.draft.provider?.option_fields], ["settings", "setting", this.draft.provider?.setting_fields]]) {
      profile[group] ||= {};
      for (const field of fields || []) {
        const input = this.el(`${prefix}-${field.name}`), value = field.type === "checkbox" ? input.checked : input.value;
        if (present(value)) profile[group][field.name] = field.type === "number" ? Number(value) : value; else delete profile[group][field.name];
      }
    }
    for (const field of this.draft.auth?.fields || []) this.draft.setCredential(field.name, this.el(`credential-${field.name}`).value);
    this.draft.suggestName(this.profiles.map(row => row.name)); this.renderProfileName();
  }
  changed() { this.el("test-result").hidden = true; this.permissions(); }
  profileOptions(id, selected, placeholder) {
    const select = this.el(id); select.replaceChildren(); this.option(select, "", placeholder);
    for (const row of this.profiles) this.option(select, row.name, `${row.name}${row.source === "deployment" ? " · deployment" : ""}`);
    if (selected && !this.profiles.some(row => row.name === selected)) this.option(select, selected, `${selected} · unavailable`);
    select.value = selected || "";
  }
  renderProject() {
    const values = this.project.settings;
    this.el("enabled").checked = values.enabled; this.el("instructions").value = values.instructions || "";
    this.el("use-linked").checked = values.use_linked_repositories; this.el("repository-policies").value = JSON.stringify(values.repositories || [], null, 2);
    this.renderProjectProfiles(); const container = this.el("mcp-servers"); container.replaceChildren();
    for (const server of this.configuration.mcp_servers || []) {
      const label = this.node("label", undefined, {class: "check"}), input = this.node("input"); input.type = "checkbox"; input.value = server.name; input.checked = values.mcp_servers.includes(server.name);
      label.append(input, this.node("span", `${server.name} · ${server.stages.join(", ")}`)); container.append(label);
    }
    if (!this.configuration.mcp_servers?.length) container.append(this.node("p", "No MCP servers are configured by this deployment.", {class: "empty-state"}));
    this.el("project-source").textContent = `${this.configuration.source} settings · revision ${this.configuration.revision}`;
  }
  async loadRepositories() {
    const state = this.repositories;
    if (state.busy) return;
    state.busy = true; this.repositoryPermissions();
    this.el("repository-error").hidden = true; this.el("repository-status").textContent = "Loading linked and available repositories…";
    try {
      const results = await Promise.allSettled([
        this.api.list(this.app.dataset.repositories, this.win.location.origin),
        this.api.list(this.app.dataset.availableRepositories, this.win.location.origin),
      ]);
      const errors = [];
      for (const [index, key] of ["linked", "available"].entries()) {
        state[`${key}Ready`] = results[index].status === "fulfilled";
        if (state[`${key}Ready`]) state[key] = results[index].value;
        else errors.push(`${key === "linked" ? "Linked" : "Organization"} repositories: ${results[index].reason.message}`);
      }
      state.loaded = true;
      this.el("repository-error").textContent = errors.join(" "); this.el("repository-error").hidden = !errors.length;
      this.el("repository-status").textContent = errors.length ? "Repository loading was incomplete. Refresh to retry; existing project edits are unchanged." : `${state.linked.length} ${state.linked.length === 1 ? "repository linked" : "repositories linked"}.`;
    } finally { state.busy = false; this.renderRepositories(); }
  }
  renderRepositories() {
    const state = this.repositories, list = this.el("linked-repositories"); list.replaceChildren();
    for (const repo of state.linked) {
      const item = this.node("li"), details = this.node("div"), name = repo.owner && !repo.name.startsWith(`${repo.owner}/`) ? `${repo.owner}/${repo.name}` : repo.name;
      details.append(this.node("strong", name), this.node("span", [typeof repo.provider === "object" ? repo.provider?.name : repo.provider, repo.branchName && `Branch: ${repo.branchName}`].filter(Boolean).join(" · "), {class: "small muted"}));
      const button = this.node("button", "Unlink", {type: "button", class: "button-secondary", "aria-label": `Unlink ${name}`});
      button.dataset.unlinkRepository = String(repo.repositoryId);
      button.addEventListener("click", () => { if (this.win.confirm(`Unlink ${name} from this project?`)) this.linkRepository(String(repo.repositoryId), true); });
      item.append(details, button); list.append(item);
    }
    if (state.linkedReady && !state.linked.length) list.append(this.node("li", "No repositories are linked yet.", {class: "empty-state"}));
    const linked = new Set(state.linked.map(repo => String(repo.repositoryId)));
    const available = state.available.filter(repo => !linked.has(String(repo.id)));
    const filtered = matching(available, this.el("repository-search").value, ["name"]);
    const select = this.el("repository-picker"), selected = select.value; select.replaceChildren();
    this.option(select, "", filtered.length ? "Choose a repository" : "No matching repositories");
    for (const repo of filtered) this.option(select, String(repo.id), repo.name);
    if (filtered.some(repo => String(repo.id) === selected)) select.value = selected;
    this.el("repository-availability").textContent = !state.availableReady ? "Organization repositories could not be loaded. Refresh to retry." : !state.available.length ? "No repositories are available from your Sentry integrations. Add an SCM integration and its repositories in Sentry first." : !available.length ? "All available organization repositories are already linked." : !filtered.length ? "No repositories match this search." : "Choose a repository already connected to this organization in Sentry.";
    this.repositoryPermissions();
  }
  repositoryPermissions() {
    if (!this.repositories) return;
    const state = this.repositories, locked = this.busy || state.busy;
    this.el("return-to-issue").disabled = this.busy || !!state.mutating;
    this.el("reload").disabled = this.busy || !!state.mutating;
    this.el("refresh-repositories").disabled = locked;
    this.el("repository-link-controls").hidden = !this.canEdit;
    this.el("repository-search").disabled = locked || !state.availableReady || !this.canEdit;
    this.el("repository-picker").disabled = locked || !state.availableReady || !state.linkedReady || !this.canEdit;
    this.el("link-repository").disabled = locked || !state.availableReady || !state.linkedReady || !this.canEdit || !this.el("repository-picker").value;
    for (const button of this.el("linked-repositories").querySelectorAll("button")) button.disabled = locked || !state.linkedReady || !this.canEdit;
  }
  async linkRepository(id, unlink = false) {
    const state = this.repositories;
    if (!this.canEdit || this.busy || state.busy || !state.linkedReady || !id) return;
    if (unlink ? !state.linked.some(repo => String(repo.repositoryId) === id) : !state.availableReady || !state.available.some(repo => String(repo.id) === id)) return;
    state.busy = true; state.mutating = true; this.repositoryPermissions(); this.el("repository-error").hidden = true;
    this.el("repository-status").textContent = unlink ? "Unlinking repository…" : "Linking repository…";
    let saved = false;
    try {
      await this.api.request(`${this.app.dataset.repositories}${unlink ? `${encodeURIComponent(id)}/` : ""}`, unlink ? "DELETE" : "POST", unlink ? undefined : {repos: [{repositoryId: id}]});
      saved = true; this.notifySaved("project");
      this.status(`Repository ${unlink ? "unlinked" : "linked"}. Other project and model edits have been kept.`);
    } catch (error) { this.el("repository-error").textContent = error.message; this.el("repository-error").hidden = false; this.el("repository-status").textContent = "Repository change did not complete. Refresh or retry."; }
    finally { state.busy = false; state.mutating = false; this.repositoryPermissions(); }
    if (saved) await this.loadRepositories();
  }
  renderProjectProfiles() {
    if (!this.project) return;
    this.profileOptions("profile", this.project.settings.profile, "Choose a default profile");
    for (const stage of ["investigate", "refine"]) this.profileOptions(`${stage}-profile`, this.project.settings.stage_profiles?.[stage], "Use project default");
  }
  collectProject(strict = false) {
    if (!this.project) return;
    const values = this.project.settings;
    values.enabled = this.el("enabled").checked; values.profile = this.el("profile").value || null;
    values.stage_profiles = Object.fromEntries(["investigate", "refine"].filter(stage => this.el(`${stage}-profile`).value).map(stage => [stage, this.el(`${stage}-profile`).value]));
    values.instructions = this.el("instructions").value; values.use_linked_repositories = this.el("use-linked").checked;
    values.mcp_servers = Array.from(this.el("mcp-servers").querySelectorAll("input:checked"), input => input.value);
    try { values.repositories = jsonObject(this.el("repository-policies").value, "project.repositories", true); this.invalidProjectJSON = false; }
    catch (error) { this.invalidProjectJSON = true; if (strict) throw error; }
  }
  permissions() {
    this.repositoryPermissions();
    this.catalogPermissions();
    const locked = this.busy || !this.setup || !this.canManage || this.draft?.deployment;
    this.el("model-fields").disabled = locked; this.el("project-fields").disabled = this.busy || !this.canEdit;
    this.el("new-profile").disabled = this.busy || !this.setup || !this.canManage;
    this.el("profile-editor-select").disabled = this.busy || !this.setup; this.el("profile-search").disabled = this.busy || !this.setup;
    this.el("reload").disabled = this.busy || !!this.repositories?.mutating;
    this.el("return-to-issue").disabled = this.busy || !!this.repositories?.mutating;
    this.el("model-name").readOnly = !!this.draft?.row;
    this.el("save-model").disabled = locked || !this.modelDirty;
    this.el("save-and-use").hidden = !this.canEdit || !this.needsProjectSelection;
    this.el("save-and-use").disabled = this.busy || !this.setup || !this.draft || (!this.draft.row || this.modelDirty) && !this.canManage;
    this.el("save-and-use").textContent = this.draft?.row && !this.modelDirty ? "Use for this project" : "Save and use for this project";
    this.el("discard-model").disabled = this.busy || !this.modelDirty;
    this.el("delete-model").disabled = locked || !this.draft?.row;
    this.el("save-project").disabled = this.busy || !this.canEdit || !this.projectDirty;
    this.el("discard-project").disabled = this.busy || !this.projectDirty;
    for (const id of ["validate-model", "test-model", "test-timeout", "test-iterations"]) this.el(id).disabled = this.busy || !this.canManage || !this.draft;
    this.el("use-profile").hidden = !this.draft?.row || this.modelDirty || !this.canEdit;
    this.el("use-profile").disabled = this.busy;
    this.el("model-dirty").hidden = !this.modelDirty; this.el("project-dirty").hidden = !this.projectDirty;
    this.el("project-state").textContent = this.projectDirty ? "Unsaved" : this.project?.settings.enabled ? "Enabled" : "Disabled";
    this.el("project-state").className = `pill ${this.projectDirty ? "pill-warning" : this.project?.settings.enabled ? "pill-success" : ""}`;
    this.el("save-hint").textContent = this.draft?.deployment ? "Managed in deployment configuration. Duplicate its settings in a new organization profile to customize." : this.modelDirty ? "Changes apply to new stages after saving." : this.draft?.row ? "All changes saved." : "Complete the profile, then save it for your organization.";
    this.el("project-permission").textContent = this.canEdit ? "Changes apply when a new investigation stage starts." : "Read only. Project write or admin permission is required to save.";
    this.el("profile-permission").textContent = this.canManage ? "Organization administrators can manage these profiles." : "Read only. Organization write or admin permission is required to manage profiles or test credentials.";
    this.el("encryption-status").textContent = this.setup?.encryption_available ? "Credentials are encrypted in backend storage. Saved values are never displayed." : "Credential storage is unavailable. Configure STOOPWATCH_SETTINGS_ENCRYPTION_KEY on the backend to save credentials. Project settings and deployment profiles remain available.";
    this.el("encryption-status").className = `notice ${this.setup?.encryption_available ? "notice-subtle" : "notice-warning"}`;
  }
  async persistProfile() {
    this.collectModel(true); const body = this.draft.payload();
    const response = await this.api.request(this.app.dataset.profiles, "POST", body);
    this.notifySaved("model");
    // Apply the acknowledged row immediately, including its revision and empty
    // secret form, even if a subsequent project selection cannot be saved.
    this.profiles = [...this.profiles.filter(row => row.name !== response.profile.name), response.profile].sort((a, b) => a.name.localeCompare(b.name));
    this.configuration.profiles = this.profiles;
    this.openProfile(response.profile.name); this.renderProjectProfiles();
    return response.profile;
  }
  async saveProfile() {
    if (!this.canManage || this.draft?.deployment || !this.draft) return;
    await this.work(async () => {
      const saved = await this.persistProfile();
      this.status(`Saved ${saved.name}. Choose it in Project setup to use it for this project.`);
    }, "Saving model profile…");
  }
  async saveAndUse() {
    if (!this.canEdit || !this.needsProjectSelection || !this.draft || !this.project || this.busy) return;
    const saveModel = !this.draft.row || this.modelDirty;
    if (saveModel && (!this.canManage || this.draft.deployment)) return;
    await this.work(async () => {
      const selected = saveModel ? await this.persistProfile() : this.draft.row;
      const previous = this.project;
      const body = {expected_revision: this.configuration.revision,
        settings: {...clone(this.configuration.settings), enabled: true, profile: selected.name}};
      let result;
      try { result = await this.api.request(this.app.dataset.api, "POST", body); }
      catch (error) {
        error.message = `The model profile is saved, but it could not be selected for this project. ${error.message}`;
        throw error;
      }
      this.notifySaved("project"); this.configuration = result;
      this.project = projectDraftAfterSelection(result, previous); this.profiles = result.profiles || this.profiles;
      // Only these controls changed. Keep unrelated text, including unfinished
      // JSON, exactly as entered rather than re-rendering the project form.
      this.el("enabled").checked = true; this.renderProjectProfiles(); this.renderProfileList();
      this.el("project-source").textContent = `${result.source} settings · revision ${result.revision}`;
      this.status(`Hunch is enabled for this project using ${selected.name}.${this.projectDirty ? " Your other project edits remain unsaved." : ""}`);
    }, "Saving model and project selection…", "project");
  }
  async saveProject() {
    if (!this.canEdit || !this.project) return;
    await this.work(async () => {
      this.collectProject(true); const result = await this.api.request(this.app.dataset.api, "POST", this.project.payload());
      this.notifySaved("project");
      this.configuration = result; this.project = new ProjectDraft(result); this.profiles = result.profiles || this.profiles;
      this.invalidProjectJSON = false; this.renderProject(); this.renderProfileList();
      this.status("Project settings saved. Your model profile draft has been kept.");
    }, "Saving project settings…", "project");
  }
  async deleteProfile() {
    if (!this.canManage || !this.draft?.row || this.draft.deployment) return;
    if (!this.win.confirm(`Delete ${this.draft.name}${this.modelDirty ? " and discard its unsaved edits" : ""}? Profiles in use by a project cannot be deleted.`)) return;
    await this.work(async () => {
      const name = this.draft.name;
      await this.api.request(this.app.dataset.profiles, "DELETE", {name, expected_revision: this.draft.row.revision});
      this.notifySaved("model");
      this.profiles = this.profiles.filter(row => row.name !== name); this.configuration.profiles = this.profiles;
      this.openProfile(this.profiles[0]?.name || ""); this.renderProjectProfiles(); this.status("Model profile deleted.");
    }, "Deleting model profile…");
  }
  async probe(billable) {
    if (!this.canManage || !this.draft || this.busy) return;
    let body;
    this.clearErrors();
    try { this.collectModel(true); body = probePayload(this.draft, this.el("test-timeout").value, this.el("test-iterations").value, billable); }
    catch (error) { this.showError(error); return; }
    if (billable && !this.win.confirm(`Send a billable connection and tool-calling test? It may use up to ${body.max_iterations} model calls over ${body.timeout_seconds} seconds. No issue data or repository source will be sent.`)) return;
    await this.work(async () => {
      const result = this.el("test-result"), controller = new AbortController(); this.activeProbe = controller;
      result.hidden = false; result.dataset.state = "running";
      result.textContent = billable ? `Testing connection and tool calling… up to ${body.max_iterations} model calls, ${body.timeout_seconds} seconds.` : "Checking provider settings and model metadata… no model request is sent.";
      this.el("stop-test").hidden = !billable;
      try {
        const response = await this.api.request(billable ? this.app.dataset.test : this.app.dataset.validate, "POST", body, controller.signal);
        result.dataset.state = "passed";
        const usage = response.usage || {};
        result.textContent = billable ? `Connection and tool calling verified. ${usage.model_calls ?? "—"} model ${usage.model_calls === 1 ? "call" : "calls"} · ${usage.tool_calls ?? "—"} tool ${usage.tool_calls === 1 ? "call" : "calls"} · ${usage.input_tokens ?? "—"} input / ${usage.output_tokens ?? "—"} output tokens · ${((response.duration_ms || 0) / 1000).toFixed(1)}s. Your edits have not been saved.` : "Configuration is valid. No model request was sent. Use the tool test to verify the connection; save to apply these settings.";
        if (response.capabilities) this.renderCapabilities(response.capabilities);
        this.status(billable ? "Model test passed. Configuration has not been saved by this test." : "Configuration check passed.");
      } catch (error) {
        result.dataset.state = "failed";
        if (error.name === "AbortError") { result.textContent = "Stopped waiting. The server may continue the test until its displayed time or call limit. Your edits are unchanged."; this.status("Stopped waiting for the model test."); }
        else { result.textContent = error.message || "The test did not complete. Check your connection and retry."; this.showError(error); this.status("Model verification did not complete. Your edits are unchanged."); }
      } finally { this.activeProbe = null; this.el("stop-test").hidden = true; }
    }, billable ? "Verifying connection and tool calling…" : "Checking configuration…");
  }
}

const app = typeof document !== "undefined" && document.getElementById("settings-app");
if (app) { const page = new SettingsPage(app); page.load(); }
