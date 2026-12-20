/** Native Autofix transport and Hunch artifact validation, independent of the DOM. */
export class HunchError extends Error {
  constructor(message, status = 0, uncertain = false, code = "") { super(message); this.status = status; this.uncertain = uncertain; this.code = code; }
}

export function hunchState(response) {
  const run = response?.autofix;
  if (run === null) {
    const reason = ["state_missing", "state_mismatch", "mirror_failed"].find(key => response.stoopwatch?.[key] === true);
    if (reason) {
      const {sentry_run_id, message} = response.stoopwatch;
      if (typeof sentry_run_id !== "string" || !sentry_run_id || typeof message !== "string" || !message) {
        throw new HunchError("Sentry returned an unreadable investigation. Refresh to retry.");
      }
      return {[reason]: true, sentry_run_id, message};
    }
    return null;
  }
  if (!run || !Array.isArray(run.blocks)) throw new HunchError("Sentry returned an unreadable investigation. Refresh to retry.");
  if ((run.run_id === null || Number.isSafeInteger(run.run_id) && run.run_id > 0) && typeof run.sentry_run_id === "string" && run.stoopwatch?.mirror_pending === true) {
    return {sentry_run_id: run.sentry_run_id, native_status: run.status, ...run.stoopwatch};
  }
  const value = run.stoopwatch;
  if (!value || !Number.isSafeInteger(value.run_id) || !Number.isSafeInteger(value.revision) || value.revision < 0 ||
      !["queued", "running", "completed", "failed", "cancelled"].includes(value.status) ||
      !["investigate", "refine", "handoff"].includes(value.current_stage) || !Number.isSafeInteger(value.owner_user_id) ||
      ["brief_available", "can_cancel", "can_refine", "delivery_pending"].some(key => typeof value[key] !== "boolean")) {
    throw new HunchError("This run has no readable Hunch report. Start a new investigation or check the Stoopwatch service version.");
  }
  return {...value, sentry_run_id: run.sentry_run_id};
}

export function setupState(response) {
  const value = response?.stoopwatch;
  if (!value || typeof value.ready !== "boolean" || typeof value.can_write !== "boolean" || !Array.isArray(value.problems)) {
    throw new HunchError("Hunch setup is unavailable. Check that the matching Stoopwatch shim is installed.");
  }
  return value;
}

export const runIdentity = state => state?.sentry_run_id || state?.run_id || null;
export const isActive = state => !!state && (["queued", "running"].includes(state.status) || state.mirror_pending === true && !state.mirror_failed);
export const needsPolling = state => isActive(state) || !!state?.delivery_pending;

export class HunchApi {
  constructor({api, extras, csrf, selectedRun = ""}, fetcher = globalThis.fetch) {
    this.api = api; this.selectedRun = selectedRun; this.extras = extras; this.csrf = csrf; this.fetcher = fetcher;
  }
  async request(url, {method = "GET", body, markdown = false, signal} = {}) {
    const mutation = !["GET", "HEAD"].includes(method);
    let response;
    try {
      response = await this.fetcher.call(globalThis, url, {method, credentials: "same-origin", signal,
        // The export handler returns Markdown, while DRF negotiates JSON for
        // authorization and error responses before that handler runs.
        headers: {Accept: markdown ? "text/markdown, application/json" : "application/json", ...(mutation ? {"X-CSRFToken": this.csrf} : {}),
          ...(body === undefined ? {} : {"Content-Type": "application/json"})},
        ...(body === undefined ? {} : {body: JSON.stringify(body)})});
    } catch (error) {
      if (error.name === "AbortError") throw error;
      throw new HunchError("The service could not be reached. Refresh to check the investigation before retrying.", 0, mutation);
    }
    if (markdown && response.ok) {
      if (!response.headers.get("Content-Type")?.startsWith("text/markdown")) throw new HunchError("The service did not return a Markdown brief.");
      return response.text();
    }
    let data;
    try { data = await response.json(); } catch {
      throw new HunchError("The service returned an unreadable response. Refresh to check the investigation.", response.status, mutation);
    }
    if (!response.ok) {
      const message = response.status === 409 ? "The investigation changed elsewhere. Refresh and review its current state; your context has been kept."
        : response.status === 401 || response.status === 403 ? "Your current Sentry session or permissions do not allow this operation. Sign in again or check project access."
          : typeof data.message === "string" ? data.message : typeof data.detail === "string" ? data.detail : "The operation failed. Check the service logs and refresh.";
      throw new HunchError(message, response.status, mutation && response.status >= 500, typeof data.code === "string" ? data.code : "");
    }
    return data;
  }
  setup() { return this.request(this.api + "setup/").then(setupState); }
  async state({latest = false} = {}) {
    const selectedRun = !latest && this.selectedRun;
    try {
      return hunchState(await this.request(this.api + "?mode=explorer" + (selectedRun ? `&sentry_run_id=${encodeURIComponent(selectedRun)}` : "")));
    } catch (error) {
      const reason = {investigation_state_missing: "state_missing", investigation_state_mismatch: "state_mismatch"}[error.code];
      if (selectedRun && error.status === 404 && reason) {
        return {[reason]: true, sentry_run_id: selectedRun, message: error.message};
      }
      throw error;
    }
  }
  start(body) { return this.request(this.api + "?mode=explorer", {method: "POST", body}); }
  cancel(body) { return this.request(this.extras + "cancel/", {method: "POST", body}); }
  brief(runId) { return this.request(this.extras + "brief/", {method: "POST", body: {run_id: runId}, markdown: true}); }
}

export class PendingAction {
  constructor(uuid = () => crypto.randomUUID()) { this.uuid = uuid; this.pending = null; }
  body(action, state, instruction) {
    const step = action === "retry" && state?.current_stage === "handoff" ? "code_changes"
      : action === "refine" || action === "retry" && state?.current_stage === "refine" ? "solution" : "root_cause";
    const body = {step, ...(instruction.trim() ? {user_context: instruction.trim()} : {})};
    if (action === "start") return body;
    if (!state) throw new HunchError("Refresh the investigation before continuing.");
    const key = JSON.stringify([action, state.run_id, state.revision, instruction.trim()]);
    if (this.pending?.key !== key) this.pending = {key, id: this.uuid()};
    if (action === "cancel") return {run_id: state.run_id, request_id: this.pending.id, expected_revision: state.revision};
    return {...body, run_id: state.run_id, hunch_request_id: this.pending.id, hunch_expected_revision: state.revision};
  }
  accepted() { this.pending = null; }
}
