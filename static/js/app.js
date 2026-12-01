const byId = id => document.getElementById(id);
const input = byId("problem-input");
const solve = byId("solve-button");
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
const canvas = byId("tree-canvas");
let session = null;
let node = null;
let offset = 0;
let timer;
let pending;
let page;
let version = 0;
let graphKey = "";
let pageTag = null;
let starting = false;
const parentPages = new Map();

async function api(path, options = {}) {
  const response = await fetch("/api" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

function element(tag, text, cls) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function svg(tag, attrs, text) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, value);
  if (text) el.textContent = text;
  return el;
}

function drawGraph(data) {
  const children = data.children;
  const height = Math.max(100, 46 * children.length + 24);
  canvas.setAttribute("viewBox", `0 0 540 ${height}`);
  canvas.style.minHeight = height + "px";
  const layer = document.createDocumentFragment();
  function drawNode(item, x, y, clickable) {
    const group = svg("g", {class: "graph-node " + item.status, transform: `translate(${x} ${y})`});
    group.append(svg("title", {}, item.name + " (" + item.status + ")"),
                 svg("circle", {r: 6}),
                 svg("text", {x: 12, y: 4}, item.name.slice(0, 25) + (item.childCount ? ` (${item.childCount})` : "")));
    if (clickable) {
      group.setAttribute("role", "button");
      group.setAttribute("tabindex", 0);
      group.setAttribute("aria-label", item.name + ", " + item.status);
      const openChild = () => {
        parentPages.set(data.node.id, data.offset);
        navigate(item.id);
      };
      group.onclick = openChild;
      group.onkeydown = event => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          openChild();
        }
      };
    }
    layer.append(group);
  }
  children.forEach((item, i) => {
    const y = 30 + 46 * i;
    layer.append(svg("path", {d: `M20 ${height / 2} C180 ${height / 2},180 ${y},270 ${y}`,
                              fill: "none", stroke: "#475569"}));
    drawNode(item, 270, y, true);
  });
  drawNode(data.node, 20, height / 2, false);
  canvas.replaceChildren(layer);
}

function show(data) {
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
    data.status === "pausing" ? "Pausing after current node…" : "Pause";
  applyModel.disabled = controlling || !modelInput.value.trim() || !generationOptionsChanged(data.report);

  const key = JSON.stringify([data.node.id, data.node.status, data.node.childCount, data.children]);
  if (key !== graphKey) {
    drawGraph(data);
    graphKey = key;
  }
  byId("tree-parent").disabled = !data.parent;
  byId("tree-prev").disabled = !data.offset;
  byId("tree-next").disabled = data.offset + data.children.length >= data.node.childCount;
  byId("tree-range").textContent = data.node.childCount
    ? `${data.offset + 1}–${data.offset + data.children.length} / ${data.node.childCount}` : "Leaf";
  byId("tree-proof").hidden = !data.report?.proofNode;
  byId("node-title").textContent = data.node.name;
  byId("node-status").textContent = data.node.status;
  byId("node-details").textContent = data.node.details || "";
  byId("node-lean-code").textContent = data.node.leanCode || "";
  byId("lean-panel").classList.toggle("hidden", !data.node.leanCode);
  byId("logs").replaceChildren(...data.logs.slice().reverse().map(log =>
    element("div", log.timestamp + "  " + log.message, "log-entry " + log.type)));
  byId("status-indicator").textContent = "STATUS: " + data.status.toUpperCase() +
    (data.report?.attempt > 1 ? " · ATTEMPT " + data.report.attempt : "");
  byId("phase-indicator").textContent = data.report?.reason || data.logs.at(-1)?.message || "";
  byId("final-answer").textContent = [data.finalAnswer, data.report?.axioms].filter(Boolean).join("\n\n")
    || (data.status === "running" ? "Searching…" : "No proof recorded.");
  solve.disabled = starting;
}

function cancelLoad() {
  version++;
  clearTimeout(timer);
  pending?.abort();
}

async function refresh() {
  if (!session || document.hidden) return;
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
      if (activeStatus(page.status) || page.status === "paused") timer = setTimeout(refresh, 2000);
      return;
    }
    const data = await response.json();
    if (!response.ok) {
      if (ticket !== version) return;
      byId("phase-indicator").textContent = data.error || response.statusText;
      if (response.status < 500) {
        solve.disabled = false;
        return;
      }
      throw new Error(data.error || response.statusText);
    }
    if (ticket !== version) return;
    pageTag = response.headers.get("ETag");
    show(data);
    if (!activeStatus(data.status) && data.status !== "paused") return;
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
  byId("tree-range").textContent = "Loading…";
  refresh();
}

function openSession(id) {
  feedback.textContent = "";
  byId("stop-task").hidden = pauseTask.hidden = applyModel.hidden = true;
  parentPages.clear();
  session = id;
  graphKey = "";
  page = null;
  canvas.replaceChildren();
  byId("sidebar").classList.remove("open");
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

byId("tree-parent").onclick = () => page && navigate(page.parent, parentPages.get(page.parent) || 0);
byId("tree-prev").onclick = () => page && navigate(page.node.id, page.offset - page.pageSize);
byId("tree-next").onclick = () => page && navigate(page.node.id, page.offset + page.pageSize);
byId("tree-proof").onclick = () => page && navigate(page.report.proofNode);
document.addEventListener("visibilitychange", () => {
  cancelLoad();
  if (!document.hidden) refresh();
});

input.value = "Prove that for all integers n, if n^2 is even then n is even.";
proposals.onchange = () => { input.value = proposals.value; };
solve.onclick = async () => {
  if (starting || !input.value.trim()) return;
  starting = true;
  solve.disabled = true;
  try {
    const result = await api("/session", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({problem: input.value.trim(), ...generationOptions()})});
    if (result.status === "review") {
      proposals.replaceChildren(...result.statements.map(text => new Option(text, text)));
      proposals.hidden = false;
      input.value = proposals.value;
      solve.textContent = "Prove reviewed statement";
      byId("phase-indicator").textContent = "Review the hypotheses and conclusion before starting.";
    } else {
      proposals.hidden = true;
      solve.textContent = "PROVE";
      openSession(result.sessionId);
    }
  } catch (error) {
    byId("phase-indicator").textContent = error.message;
  } finally {
    starting = false;
    solve.disabled = false;
  }
};

byId("menu-btn").onclick = async () => {
  byId("sidebar").classList.add("open");
  const list = byId("history-list");
  list.replaceChildren();
  async function load(start) {
    try {
      const items = await api("/history?offset=" + start);
      for (const item of items) {
        const row = element("div", "", "history-item");
        const button = element("button", item.date + " · " + item.problem + " · " + item.status);
        button.onclick = () => openSession(item.id);
        const remove = element("button", "Delete", "delete-btn");
        remove.onclick = async () => {
          if (!confirm("Delete this session?")) return;
          try {
            await api("/session/" + item.id, {method: "DELETE"});
            if (session === item.id) location.reload();
            row.remove();
          } catch (error) { byId("phase-indicator").textContent = error.message; }
        };
        row.append(button, remove);
        list.append(row);
      }
      if (items.length === 30) {
        const more = element("button", "More sessions");
        more.onclick = () => { more.remove(); load(start + 30); };
        list.append(more);
      }
    } catch (error) { list.append(element("p", error.message)); }
  }
  await load(0);
};
byId("close-sidebar").onclick = () => byId("sidebar").classList.remove("open");
