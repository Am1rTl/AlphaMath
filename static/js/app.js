const NodeStatus = {
  PENDING: "PENDING",
  SEARCHING: "SEARCHING",
  VERIFIED: "VERIFIED",
  FAILED: "FAILED",
  PARTIAL: "PARTIAL",
  EXPANDED: "EXPANDED",
};

const API_BASE_URL = "/api";
const INITIAL_PROBLEM = "Prove that for all integers n, if n^2 is even then n is even.";

const elements = {
  problemInput: document.getElementById("problem-input"),
  solveButton: document.getElementById("solve-button"),
  statusIndicator: document.getElementById("status-indicator"),
  phaseIndicator: document.getElementById("phase-indicator"),
  beamIndicator: document.getElementById("beam-indicator"),
  nodeTitle: document.getElementById("node-title"),
  nodeStatus: document.getElementById("node-status"),
  nodeDetails: document.getElementById("node-details"),
  leanPanel: document.getElementById("lean-panel"),
  nodeLeanCode: document.getElementById("node-lean-code"),
  logsContainer: document.getElementById("logs"),
  treeWrapper: document.getElementById("tree-wrapper"),
  treeCanvas: d3.select("#tree-canvas"),
  finalAnswer: document.getElementById("final-answer"),
  menuBtn: document.getElementById("menu-btn"),
  sidebar: document.getElementById("sidebar"),
  closeSidebar: document.getElementById("close-sidebar"),
  historyList: document.getElementById("history-list"),
};

elements.problemInput.value = INITIAL_PROBLEM;
elements.beamIndicator.textContent = "BEAM WIDTH: backend controlled";

let logs = [];
let treeData = {
  id: "root",
  name: "Problem Statement",
  status: NodeStatus.PENDING,
  details: "Waiting for problem input...",
  children: [],
};
let selectedNodeId = "root";
let solutionPathIds = new Set();
let currentSessionId = null;
let pollHandle = null;
const defaultFinalAnswer = "Awaiting solution...";

const renderLogs = () => {
  if (!elements.logsContainer) return;
  elements.logsContainer.innerHTML = logs
    .slice()
    .reverse()
    .map(
      (log) => `
        <div class="log-entry ${log.type}">
          <span class="timestamp">${log.timestamp}</span>
          ${log.message}
        </div>
      `
    )
    .join("");
};

const updateIndicators = (status = "idle", latestMessage = "") => {
  const isSolving = status === "running";
  elements.statusIndicator.textContent = `STATUS: ${status.toUpperCase()}`;
  elements.phaseIndicator.textContent = latestMessage
    ? `PHASE: ${status} – ${latestMessage}`
    : `PHASE: ${status}`;
  elements.solveButton.textContent = isSolving ? "Solving..." : "PROVE";
  elements.solveButton.disabled = isSolving;
};

const setFinalAnswer = (text, loading = false) => {
  if (!elements.finalAnswer) return;

  elements.finalAnswer.classList.toggle("loading", loading);

  // Если идет загрузка, просто показываем текст (например "Computing...")
  if (loading) {
    elements.finalAnswer.textContent = text;
    return;
  }

  // Если текста нет
  if (!text) {
    elements.finalAnswer.textContent = defaultFinalAnswer;
    return;
  }

  // Пытаемся отрендерить Markdown
  try {
    // marked.parse превращает "**bold**" в "<strong>bold</strong>" и т.д.
    elements.finalAnswer.innerHTML = marked.parse(text);
  } catch (e) {
    console.error("Markdown parsing failed, falling back to raw text:", e);
    elements.finalAnswer.textContent = text;
  }
};

setFinalAnswer(defaultFinalAnswer, false);

const refreshTree = () => {
  renderTree();
  updateNodeDetails();
};

const updateNodeDetails = () => {
  const node = findNode(treeData, selectedNodeId) || treeData;
  elements.nodeTitle.textContent = node.name;
  elements.nodeStatus.textContent = node.status;
  elements.nodeStatus.className = `badge ${node.status}`;
  elements.nodeDetails.textContent = node.details || "-- No details available --";
  const leanCode = (node.leanCode || "").trim();
  if (leanCode) {
    elements.nodeLeanCode.textContent = leanCode;
    elements.leanPanel.classList.remove("hidden");
  } else {
    elements.nodeLeanCode.textContent = "-- No Lean code generated yet --";
    elements.leanPanel.classList.add("hidden");
  }
};

const renderTree = () => {
  const wrapper = elements.treeWrapper;
  if (!wrapper) return;
  const width = wrapper.clientWidth || 600;
  const height = wrapper.clientHeight || 360;
  elements.treeCanvas.selectAll("*").remove();

  const svg = elements.treeCanvas
    .attr("width", width)
    .attr("height", height)
    .append("g");

  const root = d3.hierarchy(treeData);
  const leafCount = Math.max(root.leaves().length, 1);
  const dynamicHeight = Math.max(300, leafCount * 60);
  const layoutHeight = Math.min(height - 60, dynamicHeight);
  const layoutWidth = Math.max(200, width - 120);
  const treeLayout = d3.tree().size([layoutHeight, layoutWidth]);
  treeLayout(root);

  const centerOffset = Math.max((height - layoutHeight) / 2, 20);
  svg.attr("transform", `translate(60, ${centerOffset})`);
  const highlightSolution = solutionPathIds.size > 0;
  const linkOnSolutionPath = (link) =>
    solutionPathIds.has(link.source.data.id) && solutionPathIds.has(link.target.data.id);

  svg
    .selectAll("path.link")
    .data(root.links())
    .enter()
    .append("path")
    .attr("fill", "none")
    .attr("stroke", (d) => {
      if (highlightSolution && linkOnSolutionPath(d)) return "#10b981";
      if (d.target.data.status === NodeStatus.SEARCHING) return "#eab308";
      return "#475569";
    })
    .attr("stroke-width", (d) => {
      if (highlightSolution && linkOnSolutionPath(d)) return 3;
      if (d.target.data.status === NodeStatus.SEARCHING) return 2;
      return 1;
    })
    .attr("opacity", (d) => {
      if (highlightSolution && !linkOnSolutionPath(d)) return 0.2;
      return 1;
    })
    .attr("d",
      d3
        .linkHorizontal()
        .x((d) => d.y)
        .y((d) => d.x)
    );

  const nodes = svg
    .selectAll("g.node")
    .data(root.descendants())
    .enter()
    .append("g")
    .attr("transform", (d) => `translate(${d.y}, ${d.x})`)
    .attr("cursor", "pointer")
    .on("click", (_, d) => {
      selectedNodeId = d.data.id;
      updateNodeDetails();
      renderTree();
    });

  nodes
    .append("circle")
    .attr("r", (d) => (d.data.id === selectedNodeId ? 10 : 6))
    .attr("fill", (d) => {
      const onSolutionPath = solutionPathIds.has(d.data.id);
      if (onSolutionPath) return "#10b981";
      if (d.data.id === selectedNodeId) return "#3b82f6";
      switch (d.data.status) {
        case NodeStatus.VERIFIED:
          return "#10b981";
        case NodeStatus.FAILED:
          return "#ef4444";
        case NodeStatus.SEARCHING:
          return "#eab308";
        case NodeStatus.PARTIAL:
          return "#6366f1";
        case NodeStatus.EXPANDED:
          return "#3b82f6"; // Blue
        default:
          return "#1e293b";
      }
    })
    .attr("stroke", "white")
    .attr("stroke-width", 1.5)
    .attr("opacity", (d) => {
      if (solutionPathIds.size && !solutionPathIds.has(d.data.id)) return 0.25;
      if (d.data.status === NodeStatus.PENDING && d.depth > 0) return 0.5;
      return 1;
    });

  nodes
    .append("text")
    .attr("dy", -12)
    .attr("text-anchor", "middle")
    .text((d) => (d.depth === 0 ? "Root" : truncate(d.data.name)))
    .attr("fill", (d) => (solutionPathIds.has(d.data.id) ? "#bbf7d0" : "#e2e8f0"))
    .style("font-size", "10px")
    .style("font-family", "JetBrains Mono, monospace")
    .style("opacity", (d) => {
      if (solutionPathIds.size && !solutionPathIds.has(d.data.id)) return 0.4;
      return 1;
    });

  nodes
    .filter((d) => d.data.probability !== undefined && d.depth === 1)
    .append("text")
    .attr("dy", 18)
    .attr("text-anchor", "middle")
    .text((d) => `${Math.round((d.data.probability || 0) * 100)}%`)
    .attr("fill", "#94a3b8")
    .style("font-size", "10px")
    .style("font-family", "JetBrains Mono, monospace")
    .style("opacity", (d) => {
      if (solutionPathIds.size && !solutionPathIds.has(d.data.id)) return 0.4;
      return 1;
    });
};

const truncate = (value = "", max = 18) => (value.length > max ? `${value.slice(0, max)}...` : value);

const findNode = (node, id) => {
  if (!node) return null;
  if (node.id === id) return node;
  if (!node.children) return null;
  for (const child of node.children) {
    const found = findNode(child, id);
    if (found) return found;
  }
  return null;
};

const normalizeNode = (node) => {
  if (!node) return null;
  const upperStatus = (node.status || "pending").toUpperCase();
  const mappedStatus = NodeStatus[upperStatus] || NodeStatus.PENDING;
  return {
    id: node.id,
    name: node.name,
    status: mappedStatus,
    details: node.details,
    probability: node.probability || 0,
    goalState: node.goalState || "",
    leanCode: node.leanCode || "",
    children: (node.children || []).map((child) => normalizeNode(child)).filter(Boolean),
  };
};

const computeSolutionPath = () => {
  let targetId = null;
  const traverse = (node) => {
    if (!node) return false;
    if (node.status === NodeStatus.VERIFIED && (!node.children || node.children.length === 0)) {
      targetId = node.id;
      return true;
    }
    if (node.children) {
      return node.children.some(traverse);
    }
    return false;
  };
  solutionPathIds = new Set();
  if (traverse(treeData) && targetId) {
    const path = [];
    const dfs = (node) => {
      if (node.id === targetId) {
        path.push(node.id);
        return true;
      }
      if (node.children && node.children.some(dfs)) {
        path.push(node.id);
        return true;
      }
      return false;
    };
    dfs(treeData);
    solutionPathIds = new Set(path);
  }
};

const fetchJson = async (path, options = {}) => {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || `Request failed with status ${response.status}`);
  }
  return response.json();
};

const pollSession = async () => {
  if (!currentSessionId) return;
  try {
    const data = await fetchJson(`/session/${currentSessionId}`);
    treeData = normalizeNode(data.tree) || treeData;
    logs = data.logs || [];
    computeSolutionPath();
    const finalText = (data.finalAnswer || "").trim();
    const statusLower = (data.status || "").toLowerCase();
    if (finalText) {
      setFinalAnswer(finalText, false);
    } else if (statusLower === "running") {
      setFinalAnswer("Computing final answer…", true);
    } else if (statusLower === "completed") {
      setFinalAnswer("Summarizing result…", true);
    } else {
      setFinalAnswer(defaultFinalAnswer, false);
    }
    renderLogs();
    refreshTree();
    const latestLog = logs.length ? logs[logs.length - 1] : null;
    updateIndicators(data.status || "idle", latestLog?.message || "");
    if (["completed", "failed", "stopped"].includes((data.status || "").toLowerCase())) {
      clearInterval(pollHandle);
      pollHandle = null;
      currentSessionId = null;
      elements.solveButton.disabled = false;
      elements.solveButton.textContent = "PROVE";
    }
  } catch (error) {
    console.error("Polling error", error);
    elements.phaseIndicator.textContent = `PHASE: error`;
  }
};

const startSolver = async () => {
  if (currentSessionId) return;
  const problem = elements.problemInput.value.trim();
  if (!problem) {
    alert("Введите математическую задачу");
    return;
  }

  try {
    const response = await fetchJson("/session", {
      method: "POST",
      body: JSON.stringify({ problem }),
    });
    currentSessionId = response.sessionId;
    logs = [];
    treeData = {
      id: "root",
      name: "Problem Statement",
      status: NodeStatus.SEARCHING,
      details: problem,
      children: [],
    };
    selectedNodeId = "root";
    solutionPathIds = new Set();
    setFinalAnswer("Computing final answer…", true);
    renderLogs();
    refreshTree();
    updateIndicators("running", "initialising session…");
    elements.solveButton.disabled = true;
    elements.solveButton.textContent = "Solving...";
    if (pollHandle) clearInterval(pollHandle);
    pollHandle = setInterval(pollSession, 2000);
    await pollSession();
  } catch (error) {
    elements.phaseIndicator.textContent = `PHASE: error – ${error.message}`;
    alert(`Failed to start session: ${error.message}`);
  }
};

// Sidebar functionality
const loadHistory = async () => {
  try {
    const history = await fetchJson("/history");
    renderHistory(history);
  } catch (e) {
    console.error("Failed to load history", e);
  }
};

const renderHistory = (items) => {
  // SVG иконка мусорки
  const trashIcon = `
    <svg viewBox="0 0 24 24">
      <path d="M3 6h18v2H3V6zm2 2h14v14H5V8zm5 2v10h2V10h-2zm4 0v10h2V10h-2zM9 4h6v2H9V4z"/>
    </svg>
  `;

  elements.historyList.innerHTML = items.map(item => `
    <div class="history-item ${item.id === currentSessionId ? 'active' : ''}" onclick="loadSession('${item.id}')">
      <span class="history-date">${item.date}</span>
      <div class="history-problem">${item.problem}</div>
      <span class="history-status" style="color: ${getStatusColor(item.status)}">${item.status}</span>
      
      <button class="delete-btn" title="Delete Session" onclick="deleteSession(event, '${item.id}')">
        ${trashIcon}
      </button>
    </div>
  `).join("");
};

const getStatusColor = (status) => {
  if (status === 'completed') return 'var(--success)';
  if (status === 'failed') return 'var(--error)';
  if (status === 'running') return 'var(--warn)';
  if (status === 'interrupted') return 'var(--muted)';
  return 'var(--muted)';
};

window.loadSession = (sessionId) => {
  currentSessionId = sessionId;
  elements.sidebar.classList.remove("open");

  // Reset UI before loading
  logs = [];
  setFinalAnswer("Loading session...", true);
  renderLogs();

  // Clear existing poll if any
  if (pollHandle) clearInterval(pollHandle);

  // Start polling for selected session
  pollHandle = setInterval(pollSession, 2000);
  pollSession(); // Load immediately
};

window.deleteSession = async (event, sessionId) => {
  // Останавливаем всплытие события, чтобы не сработал клик по самому элементу (который загружает сессию)
  event.stopPropagation();

  if (!confirm("Are you sure you want to delete this session?")) {
    return;
  }

  try {
    await fetchJson(`/session/${sessionId}`, {
      method: "DELETE"
    });

    // Если удалили текущую активную сессию, сбрасываем UI
    if (currentSessionId === sessionId) {
      currentSessionId = null;
      logs = [];
      treeData = {
        id: "root",
        name: "Problem Statement",
        status: NodeStatus.PENDING,
        details: "Waiting for problem input...",
        children: [],
      };
      if (pollHandle) clearInterval(pollHandle);
      setFinalAnswer(defaultFinalAnswer);
      renderLogs();
      refreshTree();
      updateIndicators();
      elements.solveButton.disabled = false;
      elements.solveButton.textContent = "PROVE";
    }

    // Перезагружаем список истории
    loadHistory();

  } catch (error) {
    console.error("Failed to delete session:", error);
    alert("Could not delete session.");
  }
};

elements.menuBtn.addEventListener("click", () => {
  elements.sidebar.classList.add("open");
  loadHistory();
});

elements.closeSidebar.addEventListener("click", () => {
  elements.sidebar.classList.remove("open");
});

renderLogs();
refreshTree();
updateIndicators();
elements.solveButton.addEventListener("click", startSolver);
