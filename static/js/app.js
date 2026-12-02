import {ProofTree} from "./proof-tree.js";
import {ProofResult} from "./proof-result.js";
const byId = id => document.getElementById(id);
const input = byId("problem-input");
const solve = byId("solve-button");
const newSearch = byId("new-search");
const statementTitle = byId("statement-title");
const modelInput = byId("model-input");
const reasoningInput = byId("reasoning-effort");
const tierInput = byId("service-tier");
const applyModel = byId("apply-model");

function generationOptions() {
  return {model: modelInput.value.trim(), reasoningEffort: reasoningInput.value, serviceTier: tierInput.value};
}

function generationOptionsChanged(report) {
  return Object.entries(generationOptions()).some(([key, value]) => value !== (report?.[key] || ""));
}

const pauseTask = byId("pause-task");
const feedback = byId("task-feedback");
const activeStatus = status => ["running", "pausing", "queued"].includes(status);
const pendingExplanation = data => data?.report?.explanationStatus === "pending";
let controlling = false;
let modelsLoaded = false;
modelInput.addEventListener("focus", async () => {
  if (modelsLoaded) return;
  modelsLoaded = true;
  try {
    const {models} = await api("/models");
    byId("model-list").replaceChildren(...models.map(id => new Option(id, id)));
  } catch (error) {
    modelsLoaded = false;
    feedback.textContent = error.message;
  }
});
const proposals = byId("proposals");
const tree = new ProofTree(byId("tree-wrapper"), id => navigate(id));
const proofResult = new ProofResult(document);
let session = null;
let node = null;
let offset = 0;
let timer;
let pending;
let page;
let version = 0;
let pageTag = null;
let starting = false;

async function api(path, options = {}) {
  const response = await fetch("/api" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

const limitForm = byId("request-limit-form");
const limitInput = byId("request-limit");
const limitButton = limitForm.querySelector("button");
const limitFeedback = byId("request-limit-feedback");
let savedLimit = limitInput.valueAsNumber;
let savingLimit = false;
let limitVersion = 0;

function updateLimitButton() {
  limitButton.disabled = savingLimit || !limitInput.validity.valid || limitInput.valueAsNumber === savedLimit;
}

limitInput.addEventListener("input", () => {
  limitFeedback.textContent = "";
  updateLimitButton();
});
limitForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (savingLimit || !limitForm.reportValidity()) return;
  savingLimit = true;
  limitVersion++;
  limitInput.disabled = true;
  updateLimitButton();
  try {
    const data = await api("/settings", {method: "PUT", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({maxConcurrent: limitInput.valueAsNumber})});
    savedLimit = data.settings.maxConcurrent;
    limitInput.value = savedLimit;
    limitFeedback.textContent = "Request limit saved: " + savedLimit;
  } catch (error) {
    limitFeedback.textContent = error.message;
  } finally {
    savingLimit = false;
    limitInput.disabled = false;
    updateLimitButton();
  }
});

// Refresh a restored tab without replacing an unsaved edit.
async function syncLimit() {
  if (savingLimit || document.hidden) return;
  const ticket = ++limitVersion;
  try {
    const data = await api("/settings", {cache: "no-store"});
    if (ticket !== limitVersion) return;
    if (limitInput.valueAsNumber === savedLimit) limitInput.value = data.settings.maxConcurrent;
    if (savedLimit !== data.settings.maxConcurrent) limitFeedback.textContent = "";
    savedLimit = data.settings.maxConcurrent;
    updateLimitButton();
  } catch {
    // The last confirmed limit remains visible. Saving reports any service error.
  }
}
document.addEventListener("visibilitychange", syncLimit);
window.addEventListener("pageshow", event => { if (event.persisted) syncLimit(); });

function element(tag, text, cls) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

const logPane = byId("logs");
let lastLog = null;

function showLogs(entries) {
  const latest = entries.at(-1);
  if (latest?.id && latest.id === lastLog) return;
  lastLog = latest?.id;
  // A reader following older events should keep the same line in view.
  const anchor = logPane.scrollTop > 0 && Array.from(logPane.children).find(row =>
    row.offsetTop + row.offsetHeight > logPane.scrollTop);
  const delta = anchor ? logPane.scrollTop - anchor.offsetTop : 0;
  const rows = entries.slice().reverse().map(log => {
    const row = element("div", log.timestamp + "  " + log.message, "log-entry " + log.type);
    row.dataset.event = log.id || "";
    return row;
  });
  logPane.replaceChildren(...rows);
  const kept = anchor?.dataset?.event && rows.find(row => row.dataset.event === anchor.dataset.event);
  if (kept) logPane.scrollTop = kept.offsetTop + delta;
}

function displayStatement(problem, kind) {
  input.value = problem;
  input.scrollTop = 0;
  const name = problem.match(/^\s*(?:theorem|lemma)\s+([^\s(:{\[]+)/m)?.[1];
  const title = name?.split(".").at(-1).replaceAll("_", " ");
  statementTitle.textContent = kind === "koblitz-t1" ? "Refined Koblitz conjecture" :
    title ? title[0].toUpperCase() + title.slice(1) : "Problem statement";
  const summary = byId("koblitz-statement");
  const isKoblitz = kind === "koblitz-t1";
  if (summary) {
    summary.hidden = !isKoblitz;
    summary.open = isKoblitz;
  }
  byId("statement-code").open = !isKoblitz;
}

function showRetry(data) {
  const wait = data?.status === "queued" && data.report?.retryAt;
  const seconds = wait ? Math.max(0, Math.ceil(wait - Date.now() / 1000)) : 0;
  const message = wait ? (seconds ? `Automatic retry in ${seconds}s` : "Automatic retry ready") : "";
  byId("retry-indicator").textContent = [message, wait && data.report.lastRetryReason].filter(Boolean).join(" · ");
}

function showResources(data) {
  const resources = data?.resources;
  const search = resources?.search;
  const usage = data?.report?.usage;
  const outputLimit = data?.report?.outputTokensLimit;
  const hasCallCounts = Number.isInteger(usage?.calls) && Number.isInteger(usage?.callsLimit);
  byId("search-resources").textContent = resources ?
    `Server-wide · Lean ${resources.lean.active}/${resources.lean.limit} · Model ${resources.model.active}/${resources.model.limit}` : "";
  byId("search-jobs").textContent = search ?
    `This search · Lean queued ${search.readyLean} · Lean in flight ${search.checksInFlight} · Model in flight ${search.modelInFlight}` : "";
  byId("search-call-budget").textContent = hasCallCounts ?
    `Model calls this attempt ${usage.calls}/${usage.callsLimit}` : "";
  byId("search-output-limit").textContent = Number.isInteger(outputLimit)
    ? `Output ceiling ${outputLimit.toLocaleString()} tokens per model request` : "";

  let detail = "";
  if (data?.status === "running") {
    if (search?.readyLean && search.leanWaitReason) {
      detail = `Queued Lean checks are on hold. ${search.leanWaitReason}.`;
    } else if (search?.readyLean && resources.lean.active >= resources.lean.limit) {
      detail = "Queued Lean checks are waiting for an available slot.";
    } else if (search?.leanRetryDeferred) {
      detail = "A Lean check was deferred to the next attempt.";
    } else if (search && !search.readyLean && !search.checksInFlight && search.modelInFlight) {
      detail = "Lean is waiting for candidates from the model.";
    } else if (hasCallCounts && usage.calls >= usage.callsLimit) {
      detail = search?.modelInFlight
        ? `Model call budget reached. ${search.modelInFlight} requests are still in flight for this search.`
        : "Model call budget reached for this attempt.";
    }
  }
  byId("search-resource-detail").textContent = detail;
}

function show(data) {
  showRetry(data);
  showResources(data);
  if (typeof data.problem === "string" && (!page || input.value !== data.problem)) {
    displayStatement(data.problem, data.problemKind);
  }
  if (data.report?.model && (!page || !generationOptionsChanged(page.report))) {
    modelInput.value = data.report.model;
    reasoningInput.value = data.report.reasoningEffort || "";
    tierInput.value = data.report.serviceTier || "";
  }
  page = data;
  const editable = activeStatus(data.status) || data.status === "paused";
  applyModel.hidden = pauseTask.hidden = byId("stop-task").hidden = !editable;
  pauseTask.disabled = controlling || data.status === "pausing";
  pauseTask.textContent = data.status === "paused" ? "Resume" :
    data.status === "pausing" ? "Pausing…" : "Pause";
  applyModel.disabled = controlling || !modelInput.value.trim() || !generationOptionsChanged(data.report);

  tree.pageSize = data.pageSize;
  tree.observe(data);
  byId("beam-indicator").textContent = data.report?.beamWidth ? "BRANCH LIMIT: " + data.report.beamWidth : "ADAPTIVE BRANCHING";
  byId("tree-proof").hidden = !data.proof?.nodeId;
  const step = data.node.stepCode || "";
  const description = data.node.description ?? data.node.name;
  byId("node-title").textContent = description || step || data.node.name;
  byId("node-title").classList.toggle("tactic-title", Boolean(step && !description));
  byId("step-code").textContent = step;
  byId("step-panel").hidden = !step || !description;
  byId("node-status").textContent = data.node.status;
  byId("node-details").textContent = data.problem ?? data.node.details ?? "";
  byId("node-lean-code").textContent = data.node.leanCode || "";
  byId("lean-panel").classList.toggle("hidden", !data.node.leanCode);
  showLogs(data.logs);
  byId("status-indicator").textContent = "STATUS: " + data.status.toUpperCase() +
    (data.report?.attempt > 1 ? " · ATTEMPT " + data.report.attempt : "");
  byId("phase-indicator").textContent = data.report?.reason || data.logs.at(-1)?.message || "";
  proofResult.show(data, session);
  solve.disabled = starting;
}

function cancelLoad() {
  version++;
  clearTimeout(timer);
  pending?.abort();
}

async function refresh() {
  if (!session || document.hidden) return;
  tree.next();
  const ticket = version;
  pending = new AbortController();
  const params = new URLSearchParams({offset});
  if (node) params.set("node", node);
  try {
    const response = await fetch(`/api/session/${session}/graph?${params}`, {
      signal: pending.signal, cache: "no-store",
      headers: pageTag ? {"If-None-Match": pageTag} : {},
    });
    if (ticket !== version) return;
    if (response.status === 304 && page) {
      showRetry(page);
      tree.tick();
      if (activeStatus(page.status) || page.status === "paused" || pendingExplanation(page)) timer = setTimeout(refresh, 2000);
      return;
    }
    const data = await response.json();
    if (!response.ok) {
      if (ticket !== version) return;
      byId("phase-indicator").textContent = data.error || response.statusText;
      if (response.status < 500) {
        if (!page) {
          byId("status-indicator").textContent = "Unavailable";
          statementTitle.textContent = "Session unavailable";
          byId("tree-range").textContent = "";
        }
        return;
      }
      throw new Error(data.error || response.statusText);
    }
    if (ticket !== version) return;
    pageTag = response.headers.get("ETag");
    show(data);
    if (activeStatus(data.status)) tree.tick();
    if (!activeStatus(data.status) && data.status !== "paused" && !pendingExplanation(data)) return;
  } catch (error) {
    if (ticket !== version || error.name === "AbortError") return;
    byId("phase-indicator").textContent = error.message;
  }
  timer = setTimeout(refresh, 2000);
}

function navigate(id, start = 0) {
  cancelLoad();
  pageTag = null;
  node = id;
  offset = start;
  refresh();
}

function openSession(id) {
  showRetry(null);
  showResources(null);
  session = id;
  page = null;
  document.body.dataset.view = "session";
  displayStatement("", null);
  statementTitle.textContent = "Loading statement…";
  input.readOnly = true;
  modelInput.value = reasoningInput.value = tierInput.value = "";
  proposals.hidden = solve.hidden = true;
  proposals.replaceChildren();
  newSearch.hidden = false;
  feedback.textContent = "";
  byId("status-indicator").textContent = "Loading session…";
  byId("beam-indicator").textContent = "";
  byId("tree-proof").hidden = true;
  byId("node-status").textContent = "";
  byId("node-title").textContent = "Select a step";
  byId("node-title").classList.remove("tactic-title");
  byId("step-panel").hidden = true;
  byId("step-code").textContent = "";
  byId("node-details").textContent = "";
  byId("node-lean-code").textContent = "";
  byId("lean-panel").classList.add("hidden");
  showLogs([]);
  proofResult.show(null, id);
  byId("phase-indicator").textContent = "";
  byId("stop-task").hidden = pauseTask.hidden = applyModel.hidden = true;
  tree.reset(id);
  const url = new URL(location.href);
  url.searchParams.set("session", id);
  window.history.replaceState(null, "", url);
  byId("settings-link").href = "/settings?" + new URLSearchParams({session: id});
  if (sidebar.open) sidebar.close();
  navigate(null);
}

for (const field of [modelInput, reasoningInput, tierInput]) {
  field.addEventListener("input", () => {
    applyModel.disabled = controlling || !modelInput.value.trim() || !generationOptionsChanged(page?.report);
  });
}

async function controlTask(command) {
  if (!session || controlling) return;
  const id = session;
  controlling = true;
  pauseTask.disabled = applyModel.disabled = true;
  try {
    const result = await api(`/session/${id}/control`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({command, ...generationOptions()}),
    });
    if (session === id) feedback.textContent = command === "model" ? "Model settings applied: " + result.model : "";
  } catch (error) {
    if (session === id) feedback.textContent = error.message;
  } finally {
    controlling = false;
    if (session === id) {
      cancelLoad();
      pageTag = null;
      refresh();
    }
  }
}

byId("stop-task").onclick = () => controlTask("stop");
applyModel.onclick = () => controlTask("model");
pauseTask.onclick = () => controlTask(page?.status === "paused" ? "resume" : "pause");

byId("tree-proof").onclick = () => page?.proof && navigate(page.proof.nodeId);
document.addEventListener("visibilitychange", () => {
  cancelLoad();
  if (!document.hidden) refresh();
});

document.body.dataset.view = "draft";
proposals.onchange = () => { input.value = proposals.value; };
solve.onclick = async () => {
  if (session || starting || !input.value.trim()) return;
  starting = true;
  input.readOnly = true;
  proposals.disabled = solve.disabled = true;
  try {
    const result = await api("/session", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({problem: input.value.trim(), ...generationOptions()})});
    if (session) return;
    if (result.status === "review") {
      proposals.replaceChildren(...result.statements.map(text => new Option(text, text)));
      proposals.hidden = false;
      input.value = proposals.value;
      solve.textContent = "Prove reviewed statement";
      byId("phase-indicator").textContent = "Review the hypotheses and conclusion before starting.";
    } else {
      proposals.hidden = true;
      openSession(result.sessionId);
    }
  } catch (error) {
    if (!session) byId("phase-indicator").textContent = error.message;
  } finally {
    starting = false;
    input.readOnly = Boolean(session);
    proposals.disabled = solve.disabled = false;
  }
};

const sidebar = byId("sidebar");
const menuButton = byId("menu-btn");
const historyList = byId("history-list");
const historyFeedback = byId("history-feedback");
const historyMore = byId("history-more");
let historyRequest;

function updateHistoryCount() {
  const count = historyList.childElementCount;
  historyFeedback.textContent = count ? count + (count === 1 ? " session shown" : " sessions shown") : "No sessions yet.";
}

function historyRow(item) {
  const row = element("div", "", "history-item");
  const button = element("button", "", "history-open");
  const current = item.id === session;
  const title = item.title || item.problem;
  if (current) {
    row.classList.add("active");
    button.setAttribute("aria-current", "page");
  }
  const status = current && page ? page.status : item.status;
  const state = element("span", status, "history-status");
  state.dataset.status = status;
  const meta = element("span", "", "history-meta");
  meta.append(state, element("span", item.date, "history-date"));
  button.append(element("span", title, "history-title"), meta);
  button.onclick = () => openSession(item.id);
  const remove = element("button", "Delete", "delete-btn");
  remove.setAttribute("aria-label", "Delete session: " + title);
  remove.onclick = async () => {
    if (!confirm("Delete this session?")) return;
    remove.disabled = true;
    try {
      await api("/session/" + item.id, {method: "DELETE"});
      if (session === item.id) {
        const url = new URL(location.href);
        url.searchParams.delete("session");
        location.replace(url);
        return;
      }
      const next = row.nextElementSibling || row.previousElementSibling;
      row.remove();
      if (sidebar.open) {
        (next?.querySelector(".history-open") || byId("close-sidebar")).focus();
        updateHistoryCount();
      }
    } catch (error) {
      historyFeedback.textContent = error.message;
      remove.disabled = false;
    }
  };
  row.append(button, remove);
  return row;
}

async function loadHistory() {
  historyRequest?.abort();
  const request = new AbortController();
  historyRequest = request;
  const start = historyList.childElementCount;
  historyFeedback.textContent = "Loading sessions…";
  historyMore.disabled = true;
  try {
    const items = await api("/history?offset=" + start, {signal: request.signal});
    if (request.signal.aborted) return;
    const rows = items.map(historyRow);
    historyList.append(...rows);
    if (start && rows.length) rows[0].querySelector(".history-open").focus();
    historyMore.hidden = items.length < 30;
    historyMore.textContent = "Load more";
    updateHistoryCount();
  } catch (error) {
    if (request.signal.aborted) return;
    historyFeedback.textContent = error.message;
    historyMore.hidden = false;
    historyMore.textContent = "Retry";
  } finally {
    if (!request.signal.aborted) historyMore.disabled = false;
  }
}

menuButton.onclick = () => {
  historyList.replaceChildren();
  historyList.scrollTop = 0;
  historyMore.hidden = true;
  menuButton.setAttribute("aria-expanded", "true");
  sidebar.showModal();
  loadHistory();
};
byId("close-sidebar").onclick = () => sidebar.close();
sidebar.addEventListener("close", () => {
  historyRequest?.abort();
  menuButton.setAttribute("aria-expanded", "false");
});
sidebar.addEventListener("click", event => {
  if (event.target !== sidebar) return;
  const bounds = sidebar.getBoundingClientRect();
  if (event.clientX > bounds.right || event.clientY > bounds.bottom) sidebar.close();
});
historyMore.onclick = loadHistory;

const linkedSession = new URLSearchParams(location.search).get("session");
if (linkedSession !== null) {
  if (/^[a-f0-9]{32}$/.test(linkedSession)) openSession(linkedSession);
  else byId("phase-indicator").textContent = "Invalid session link. Open a session from history.";
}
