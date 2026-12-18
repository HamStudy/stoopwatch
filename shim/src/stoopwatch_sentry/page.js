"use strict";
const app = document.getElementById("app");
const status = document.getElementById("status");
const errorBox = document.getElementById("error");
const results = document.getElementById("results");
const buttons = [...document.querySelectorAll("button[data-action]")];
const refreshButton = document.getElementById("refresh");
const downloadButton = document.getElementById("download");
let runId = new URL(location.href).searchParams.get("run");
let revision;
let currentRun;
let busy = false;
let timer;
function failure(error) { errorBox.textContent = error.message; errorBox.hidden = false; }
function completedBrief(run) {
  if (!run) return null;
  const command = [...(run.commands || [])].reverse().find(item => item.status === "completed");
  const stage = run.completed_stage || command?.stage;
  const artifact = run.artifacts?.[stage];
  return typeof artifact?.brief?.content === "string" ? {artifact, stage, command} : null;
}
function controls() {
  const owned = currentRun && String(currentRun.owner_user_id) === app.dataset.user;
  const terminal = ["completed", "failed"].includes(currentRun?.status);
  const active = ["queued", "running"].includes(currentRun?.status);
  buttons.forEach(button => {
    let enabled = button.dataset.action === "start";
    if (button.id === "refine") enabled = owned && terminal && !!completedBrief(currentRun);
    if (button.id === "retry") {
      enabled = owned && currentRun?.status === "failed" && ["investigate", "refine"].includes(currentRun.current_stage);
      button.textContent = currentRun?.current_stage === "refine" ? "Retry failed refinement" : "Retry failed investigation";
    }
    if (button.dataset.action === "cancel") enabled = owned && active;
    button.disabled = busy || !enabled;
  });
  refreshButton.disabled = busy || !runId;
  downloadButton.disabled = busy || !completedBrief(currentRun);
}
async function request(action, body) {
  const response = await fetch(app.dataset.api + action + "/", {method:"POST", credentials:"same-origin",
    headers:{"Content-Type":"application/json", "X-CSRFToken":app.dataset.csrf}, body:JSON.stringify(body)});
  if (!response.ok) {
    const value = await response.json().catch(() => ({}));
    throw new Error(value.message || value.detail || value.error || "The request failed");
  }
  return response;
}
async function call(action, body) { return (await request(action, body)).json(); }
function show(run) {
  currentRun = run;
  revision = run.revision;
  status.textContent = `Hunch run ${run.id} · ${run.current_stage || "investigate"} · ${run.status}`;
  results.replaceChildren();
  const completed = completedBrief(run);
  if (completed) {
    const {artifact, stage, command} = completed;
    const article = document.createElement("article"), heading = document.createElement("h2");
    const asOf = document.createElement("p"), content = document.createElement("pre");
    heading.textContent = "Hunch brief";
    asOf.textContent = `Last completed ${stage === "refine" ? "refinement" : "investigation"}`;
    if (command?.accepted_revision !== undefined) asOf.textContent += ` · request revision ${command.accepted_revision}`;
    if (command?.updated_at) asOf.textContent += ` · ${command.updated_at}`;
    if (run.status !== "completed") asOf.textContent += ". This remains the previous completed brief while newer work is unfinished.";
    content.textContent = artifact.brief.content;
    article.append(heading, asOf, content);
    const details = document.createElement("details"), label = document.createElement("summary"), data = document.createElement("pre");
    label.textContent = "Investigation details";
    data.textContent = JSON.stringify({usage:artifact.usage, provenance:artifact.provenance, warnings:artifact.warnings}, null, 2);
    details.append(label, data); article.append(details); results.append(article);
  }
  for (const command of run.commands || []) {
    if (!command.error) continue;
    const article = document.createElement("article");
    article.textContent = `${command.stage}: ${typeof command.error === "string" ? command.error : command.error.message || command.error.kind}`;
    results.append(article);
  }
  clearTimeout(timer);
  if (["queued", "running"].includes(run.status)) timer = setTimeout(refresh, 5000);
}
async function refresh() {
  if (!runId || busy) return;
  try { show((await call("state", {run_id:runId})).run); }
  catch (error) { currentRun = undefined; failure(error); }
  controls();
}
for (const button of buttons) button.addEventListener("click", async () => {
  busy = true; clearTimeout(timer); controls(); errorBox.hidden = true;
  const action = button.dataset.action;
  const body = {request_id:crypto.randomUUID()};
  if (action !== "start") body.run_id = runId;
  if (action !== "cancel") {
    body.capability = "hunch";
    body.stage = button.id === "retry" ? currentRun.current_stage : button.dataset.stage;
    body.instruction = document.getElementById("instruction").value || null;
  }
  if (action !== "start" && revision !== undefined) body.expected_revision = revision;
  try {
    const value = await call(action, body);
    if (value.run_id) {
      runId = String(value.run_id);
      const url = new URL(location.href); url.searchParams.set("run", runId); history.replaceState(null, "", url);
    }
    if (value.revision !== undefined) revision = value.revision;
    currentRun = undefined;
  } catch (error) { failure(error); }
  finally { busy = false; controls(); await refresh(); }
});
downloadButton.addEventListener("click", async () => {
  if (!runId) return;
  busy = true; controls(); errorBox.hidden = true;
  try {
    const response = await request("brief", {run_id:runId});
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a"); link.href = url; link.download = "hunch.md";
    document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) { failure(error); }
  finally { busy = false; controls(); await refresh(); }
});
refreshButton.addEventListener("click", refresh);
controls(); if (runId) refresh();

const repositoryList = document.getElementById("repositories");
const repositorySelect = document.getElementById("repository");
const repositoryStatus = document.getElementById("repository-status");
const linkButton = document.getElementById("link-repository");
async function repositoryRequest(url, method = "GET", body) {
  const target = new URL(url, location.href);
  if (target.origin !== location.origin) throw new Error("Unexpected repository response URL");
  const response = await fetch(target, {method, credentials:"same-origin",
    headers:{"Content-Type":"application/json", "X-CSRFToken":app.dataset.csrf},
    ...(body === undefined ? {} : {body:JSON.stringify(body)})});
  const value = response.status === 204 ? null : await response.json();
  if (!response.ok) throw new Error(value?.detail || value?.message || "Repository access failed; project settings permission is required to change links");
  const next = (response.headers.get("Link") || "").split(",").find(part => /rel="next"/.test(part) && /results="true"/.test(part));
  return {value, next:next?.match(/<([^>]+)>/)?.[1]};
}
async function allRepositories(url) {
  const repos = [], visited = new Set();
  while (url) {
    if (visited.has(url)) throw new Error("Repository pagination repeated a page");
    visited.add(url);
    const result = await repositoryRequest(url);
    if (!Array.isArray(result.value)) throw new Error("Unexpected repository list response");
    repos.push(...result.value); url = result.next;
  }
  return repos;
}
async function loadRepositories() {
  linkButton.disabled = true;
  try {
    const [linked, available] = await Promise.all([allRepositories(app.dataset.repositories), allRepositories(app.dataset.available)]);
    repositoryList.replaceChildren(); repositorySelect.replaceChildren();
    const linkedIds = new Set(linked.map(repo => String(repo.repositoryId)));
    for (const repo of linked) {
      const item = document.createElement("li"), label = document.createElement("span"), remove = document.createElement("button");
      label.textContent = [repo.owner, repo.name].filter(Boolean).join("/"); remove.textContent = "Unlink";
      remove.addEventListener("click", async () => {
        remove.disabled = true;
        try { await repositoryRequest(app.dataset.repositories + encodeURIComponent(repo.repositoryId) + "/", "DELETE"); await loadRepositories(); }
        catch (error) { repositoryStatus.textContent = error.message; remove.disabled = false; }
      });
      item.append(label, " ", remove); repositoryList.append(item);
    }
    for (const repo of available) {
      if (linkedIds.has(String(repo.id))) continue;
      const option = document.createElement("option"); option.value = String(repo.id); option.textContent = repo.name;
      repositorySelect.append(option);
    }
    repositoryStatus.textContent = linked.length ? `${linked.length} linked repositories` : "No repositories linked yet.";
    linkButton.disabled = !repositorySelect.options.length;
  } catch (error) { repositoryStatus.textContent = error.message; }
}
linkButton.addEventListener("click", async () => {
  if (!repositorySelect.value) return;
  linkButton.disabled = true;
  try { await repositoryRequest(app.dataset.repositories, "POST", {repos:[{repositoryId:repositorySelect.value}]}); await loadRepositories(); }
  catch (error) { repositoryStatus.textContent = error.message; linkButton.disabled = false; }
});
loadRepositories();
