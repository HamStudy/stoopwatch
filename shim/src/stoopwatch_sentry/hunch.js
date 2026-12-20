import {renderMarkdown} from "./markdown.js";
import {HunchApi, HunchError, PendingAction, isActive, needsPolling, runIdentity} from "./hunch-model.js";

export async function copyMarkdown(win, loadMarkdown) {
  const clipboard = win.navigator?.clipboard;
  const failure = () => new HunchError("The browser could not copy the report. Allow clipboard access on this HTTPS site, or use Download hunch.md.");
  if (typeof clipboard?.write === "function" && typeof win.ClipboardItem === "function") {
    // Start the clipboard operation in the click event. Its promised data comes
    // only from the authorized export; this preserves activation in Safari.
    const data = Promise.resolve().then(loadMarkdown).then(content => new win.Blob([content], {type: "text/plain"}));
    let writing;
    try { writing = clipboard.write([new win.ClipboardItem({"text/plain": data})]); }
    catch (error) { writing = Promise.reject(error); }
    // Consume both failures even if the browser refuses before the fetch ends.
    const [report, copied] = await Promise.allSettled([data, writing]);
    if (report.status === "rejected") throw report.reason;
    if (copied.status === "rejected") throw failure();
  } else {
    if (typeof clipboard?.writeText !== "function") throw failure();
    const content = await loadMarkdown();
    try { await clipboard.writeText(content); } catch { throw failure(); }
  }
}

/** A standalone view of the native run, launched from the owned Hunch tools panel. */
export class HunchPage {
  constructor(root, win = window, api = new HunchApi(root.dataset)) {
    this.root = root; this.doc = root.ownerDocument; this.win = win; this.api = api;
    this.state = null; this.setup = null; this.busy = false; this.loaded = false;
    this.pending = new PendingAction(() => win.crypto.randomUUID());
    this.error = ""; this.loadError = ""; this.timer = null; this.popup = null;
    this.refreshing = null; this.stopped = false; this.awaitingRun = null; this.uncertainStart = null;
    this.selectedRun = root.dataset.selectedRun || "";
    this.lastReport = undefined; this.copyMessage = ""; this.copying = false; this.currentUser = Number(root.dataset.userId);
  }
  el(id) { return this.doc.getElementById(id); }
  text(id, text) { this.el(id).textContent = text; }
  notice(id, message) { const node = this.el(id); node.textContent = message || ""; node.hidden = !message; }
  bind() {
    this.el("selected-run").hidden = !this.selectedRun;
    for (const action of ["start", "refine", "retry", "cancel", "download", "copy"]) this.el(action).addEventListener("click", () => void this.perform(action));
    this.el("refresh").addEventListener("click", () => void this.refresh());
    this.el("settings").addEventListener("click", () => this.settings());
    this.onMessage = event => {
      if (this.popup && event.origin === this.win.location.origin && event.source === this.popup && event.data?.type === "stoopwatch:configuration-saved") void this.refresh();
    };
    this.onVisible = () => { if (!this.doc.hidden) void this.refresh(); else this.clearPoll(); };
    this.onHide = () => { this.stopped = true; this.clearPoll(); };
    this.onShow = () => { this.stopped = false; void this.refresh(); };
    this.win.addEventListener("message", this.onMessage);
    this.win.addEventListener("focus", this.onVisible);
    this.win.addEventListener("pagehide", this.onHide);
    this.win.addEventListener("pageshow", this.onShow);
    this.doc.addEventListener("visibilitychange", this.onVisible);
    void this.refresh();
    return this;
  }
  clearPoll() { if (this.timer !== null) this.win.clearTimeout(this.timer); this.timer = null; }
  poll() {
    this.clearPoll();
    if (!this.stopped && !this.doc.hidden && (needsPolling(this.state) || this.awaitingRun !== null || this.uncertainStart !== null)) {
      this.timer = this.win.setTimeout(() => void this.refresh(), 2000);
    }
  }
  async refresh() {
    if (this.refreshing) return this.refreshing;
    this.clearPoll();
    this.refreshing = (async () => {
      const [setup, state] = await Promise.allSettled([this.api.setup(), this.api.state({latest: !!this.uncertainStart})]);
      if (this.stopped) return;
      const failures = [];
      if (setup.status === "fulfilled") this.setup = setup.value;
      else { this.setup = null; failures.push(setup.reason.message); }
      if (state.status === "fulfilled") {
        this.state = state.value;
        if (this.awaitingRun !== null && [this.state?.run_id, this.state?.sentry_run_id].includes(this.awaitingRun)) this.awaitingRun = null;
        if (this.uncertainStart && this.state && runIdentity(this.state) !== this.uncertainStart.previousRun) {
          this.selectRun(this.state.sentry_run_id);
          this.uncertainStart = null; this.error = "";
        } else if (this.uncertainStart) this.uncertainStart.checked = true;
      } else {
        failures.push(state.reason.message);
        if ([401, 403, 404].includes(state.reason.status)) this.state = null;
      }
      this.loadError = failures.join("\n"); this.loaded = !failures.length;
      this.render();
    })();
    try { await this.refreshing; } finally { this.refreshing = null; this.poll(); }
  }
  render() {
    const state = this.state, active = isActive(state) || this.awaitingRun !== null;
    const unavailable = state?.state_missing || state?.state_mismatch || state?.mirror_failed;
    const writable = this.setup?.can_write === true;
    const ready = writable && this.setup?.ready === true && this.loaded;
    const labels = {queued: "Investigation queued", running: state?.current_stage === "handoff" ? "Preparing the Markdown handoff…" : state?.current_stage === "refine" ? "Refining the brief and proposed fix…" : "Investigating the issue…", completed: "Investigation complete", failed: "Investigation failed", cancelled: "Investigation cancelled"};
    let status;
    if (this.awaitingRun !== null) status = "Waiting for the accepted investigation to appear…";
    else if (state?.state_missing || state?.state_mismatch) status = "Saved investigation unavailable";
    else if (state?.mirror_failed) status = "Investigation could not be started";
    else if (state?.mirror_pending) status = state.message || "Sentry is starting the investigation…";
    else if (state) status = labels[state.status];
    else if (!this.loaded) status = "Investigation could not be loaded";
    else status = this.setup.ready ? "Ready to investigate" : "Project configuration needs attention";
    if (this.uncertainStart) status = "Checking whether the investigation started…";
    if (state?.delivery_pending) status += " — saving the result to Sentry…";
    this.text("status", status); this.el("status").dataset.active = String(active || !!this.uncertainStart);
    this.notice("error", [this.error, this.loadError].filter(Boolean).join("\n"));
    this.notice("run-error", unavailable ? state.message : state?.error?.message);
    this.notice("delivery-error", state?.delivery_error?.message);
    const problems = this.el("setup-problems"); problems.replaceChildren();
    for (const problem of this.setup?.problems || []) {
      const item = this.doc.createElement("p"); item.className = "notice warning"; item.textContent = problem.message; problems.append(item);
    }
    this.el("saved-report").hidden = !state?.brief_available || state.status === "completed";
    this.el("settings").disabled = !this.setup?.settings_url;
    this.el("refresh").disabled = this.busy;
    this.el("permission-note").hidden = writable || !this.setup;
    this.el("instruction-field").hidden = !writable;
    this.el("instruction").disabled = this.busy || active;
    this.text("next-title", unavailable ? "Start a new investigation" : state ? "Continue the investigation" : "Start an investigation");
    this.text("start", state ? "New investigation" : "Investigate");
    this.el("start").disabled = this.busy || active || !ready || !!this.uncertainStart && !this.uncertainStart.checked;
    this.el("refine").hidden = !state?.can_refine;
    this.el("refine").disabled = this.busy || active || !ready || !!this.uncertainStart;
    this.el("retry").hidden = !(state?.status === "failed" && !state.delivery_pending && state.owner_user_id === this.currentUser && writable);
    this.el("retry").disabled = this.busy || !ready || !!this.uncertainStart;
    this.el("cancel").hidden = !state?.can_cancel;
    this.el("cancel").disabled = this.busy || !writable || !this.loaded;
    this.el("download").hidden = !state?.brief_available;
    this.el("download").disabled = this.busy || !this.loaded;
    this.el("copy").hidden = !state?.brief_available;
    this.el("copy").disabled = this.busy || !this.loaded;
    this.text("copy", this.copying ? "Copying…" : "Copy Markdown");
    this.el("empty-hint").hidden = !!state;
    this.renderReport(state?.report || null);
    this.notice("copy-status", this.copyMessage);
  }
  markdown(target, text, inline = false) { renderMarkdown(target, text, {inline}); }
  renderReport(report) {
    const signature = JSON.stringify(report);
    if (signature === this.lastReport) return;
    this.lastReport = signature;
    this.copyMessage = "";
    const target = this.el("report"); target.replaceChildren(); this.el("findings").hidden = !report;
    if (!report) return;
    this.text("confidence", `Confidence: ${report.confidence || "not established"}`);
    const element = (tag, text, parent, className) => {
      const node = this.doc.createElement(tag); if (text !== undefined) node.textContent = text;
      if (className) node.className = className; if (parent) parent.append(node); return node;
    };
    const section = (title, value, {list = false, code = false, details = false} = {}) => {
      if (!value || Array.isArray(value) && !value.length) return;
      const outer = element(details ? "details" : "section", undefined, target);
      element(details ? "summary" : "h3", title, outer);
      if (list) {
        const items = element("ul", undefined, outer);
        for (const item of value) {
          const row = element("li", undefined, items);
          if (code) element("pre", item, row);
          else { row.className = "markdown"; this.markdown(row, item); }
        }
      } else this.markdown(element("div", undefined, outer, "markdown"), value);
    };
    if (report.status === "needs_context") element("p", "More context is needed before this proposal can be treated as ready. See the open questions below.", target, "notice warning");
    this.markdown(element("div", undefined, target, "report-summary markdown"), report.summary);
    section("Diagnosis", report.diagnosis);
    if (report.diagnosis_evidence_ids?.length) element("p", `Supporting evidence: ${report.diagnosis_evidence_ids.join(", ")}`, target, "muted");
    section("Proposed fix", report.proposed_fix, {list: true});
    section("Open questions and missing context", report.unknowns, {list: true});
    section("Problem", report.problem); section("Impact", report.impact);
    section("Observed behavior", report.observed_behavior); section("Expected behavior", report.expected_behavior);
    if (report.evidence?.length) {
      const details = element("details", undefined, target);
      element("summary", `Evidence (${report.evidence.length})`, details);
      const list = element("ul", undefined, details, "evidence-list");
      for (const evidence of report.evidence) {
        const item = element("li", undefined, list);
        element("strong", evidence.id, item); element("code", evidence.source, item); this.markdown(element("div", undefined, item, "markdown"), evidence.observation);
      }
    }
    section("Alternative explanations", report.alternatives, {list: true, details: true});
    section("Affected paths and symbols", report.affected_paths, {list: true, details: true});
    section("Reproduction guidance", report.reproduction_steps, {list: true, details: true});
    section("Proposed verification commands — not executed", report.verification_commands, {list: true, code: true, details: true});
    section("Acceptance criteria", report.acceptance_criteria, {list: true, details: true});
  }
  selectRun(identifier) {
    this.selectedRun = typeof identifier === "string" ? identifier : "";
    this.api.selectedRun = this.selectedRun;
    const target = new URL(this.win.location.href);
    if (this.selectedRun) target.searchParams.set("run", this.selectedRun); else target.searchParams.delete("run");
    this.win.history.replaceState(null, "", target.href);
    this.el("selected-run").hidden = true;
  }
  async perform(action) {
    if (this.busy || this.el(action).disabled || this.el(action).hidden) return;
    if (action === "start" && this.uncertainStart && !this.win.confirm("The previous start request has not appeared yet and could still be accepted. Start another investigation?")) return;
    this.busy = true; this.error = ""; this.copying = action === "copy"; this.copyMessage = ""; this.render();
    let startBaseline = runIdentity(this.state);
    try {
      // Historical state is not the issue's admission baseline. Read the latest
      // before starting so a lost response cannot mistake an already newer run
      // for this request or keep polling the historical selection forever.
      if (action === "start" && this.selectedRun) startBaseline = runIdentity(await this.api.state({latest: true}));
      if (action === "download" || action === "copy") {
        const runId = this.state.run_id, loadMarkdown = () => this.api.brief(runId);
        if (action === "copy") {
          await copyMarkdown(this.win, loadMarkdown);
          this.copyMessage = "Full Markdown report copied.";
        } else {
          const content = await loadMarkdown();
          const url = this.win.URL.createObjectURL(new Blob([content], {type: "text/markdown;charset=utf-8"}));
          const link = this.doc.createElement("a"); link.href = url; link.download = "hunch.md";
          this.doc.body.append(link); link.click(); link.remove();
          this.win.setTimeout(() => this.win.URL.revokeObjectURL(url), 1000);
        }
      } else {
        const body = this.pending.body(action, this.state, this.el("instruction").value);
        if (action === "cancel") await this.api.cancel(body);
        else {
          const accepted = await this.api.start(body);
          const acceptedId = accepted?.sentry_run_id || accepted?.run_id;
          if (typeof acceptedId !== "string" && !Number.isSafeInteger(acceptedId)) throw new HunchError("The start response was unreadable. Refresh to check whether the investigation started.", 0, true);
          if (action === "start") {
            this.awaitingRun = acceptedId; this.uncertainStart = null;
            this.selectRun(acceptedId);
          }
          this.el("instruction").value = "";
        }
        this.pending.accepted();
        await this.refresh();
      }
    } catch (error) {
      this.error = error.message;
      if (action === "start" && error.uncertain) this.uncertainStart = {previousRun: startBaseline, checked: false};
      if ([401, 403, 409].includes(error.status) || error.uncertain) await this.refresh();
    } finally { this.busy = false; this.copying = false; this.render(); this.poll(); }
  }
  settings() {
    try {
      const url = new URL(this.setup.settings_url, this.win.location.origin);
      if (url.origin !== this.win.location.origin || url.username || url.password) throw new HunchError("Hunch settings must use this Sentry host.");
      url.searchParams.set("popup", "1");
      this.popup = this.win.open(url.href, "stoopwatch-hunch-settings", "popup,width=1100,height=850");
      const fallback = this.el("settings-fallback");
      if (this.popup) { fallback.hidden = true; this.popup.focus(); }
      else {
        url.searchParams.delete("popup"); fallback.href = url.href; fallback.hidden = false;
        this.error = "The settings popup was blocked. Use the settings link below."; this.render();
      }
    } catch (error) { this.error = error.message; this.render(); }
  }
  destroy() {
    this.stopped = true; this.clearPoll();
    this.win.removeEventListener("message", this.onMessage); this.win.removeEventListener("focus", this.onVisible);
    this.win.removeEventListener("pagehide", this.onHide); this.win.removeEventListener("pageshow", this.onShow);
    this.doc.removeEventListener("visibilitychange", this.onVisible);
  }
}

if (typeof document !== "undefined") {
  const root = document.getElementById("hunch-app");
  if (root) new HunchPage(root).bind();
}
