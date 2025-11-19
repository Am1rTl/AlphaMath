const NodeStatus = {
  PENDING: "PENDING",
  SEARCHING: "SEARCHING",
  VERIFIED: "VERIFIED",
  FAILED: "FAILED",
  PARTIAL: "PARTIAL",
};

const BEAM_WIDTH = 3;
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
  logs: document.getElementById("logs"),
  treeWrapper: document.getElementById("tree-wrapper"),
  treeCanvas: d3.select("#tree-canvas"),
  finalAnswer: document.getElementById("final-answer"),
};

elements.problemInput.value = INITIAL_PROBLEM;
elements.beamIndicator.textContent = `BEAM_WIDTH: ${BEAM_WIDTH}`;

let logs = [];
let treeData = {
  id: "root",
  name: "Problem Statement",
  status: NodeStatus.PENDING,
  details: "Waiting for problem input...",
  children: [],
};
let selectedNodeId = "root";
let solverState = {
  problem: INITIAL_PROBLEM,
  isSolving: false,
  currentPhase: "idle",
};
let solutionFound = false;
let solutionPathIds = new Set();
const activeControllers = new Set();
const isAbortError = (error) => error && error.name === "AbortError";
const defaultFinalAnswer = "Awaiting solution...";

const addLog = (message, type = "info") => {
  logs.push({
    id: `${Date.now()}-${Math.random()}`,
    timestamp: new Date().toLocaleTimeString(),
    message,
    type,
  });
  renderLogs();
};

const renderLogs = () => {
  if (!elements.logs) return;
  elements.logs.innerHTML = logs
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

const updateIndicators = () => {
  elements.statusIndicator.textContent = `STATUS: ${solverState.isSolving ? "SOLVING" : "READY"}`;
  elements.phaseIndicator.textContent = `PHASE: ${solverState.currentPhase}`;
  elements.solveButton.textContent = solverState.isSolving ? "Solving..." : "PROVE";
  elements.solveButton.disabled = solverState.isSolving;
};

const setFinalAnswer = (text) => {
  if (elements.finalAnswer) {
    elements.finalAnswer.textContent = text;
  }
};

setFinalAnswer(defaultFinalAnswer);

const abortActiveRequests = () => {
  activeControllers.forEach((controller) => controller.abort());
  activeControllers.clear();
};

const getProbability = (node) => {
  if (!node) return 0;
  const value = node.probability;
  return typeof value === "number" && !Number.isNaN(value) ? value : 0;
};

const clampByProbability = (nodes, limit = BEAM_WIDTH) =>
  nodes
    .slice()
    .sort((a, b) => getProbability(b) - getProbability(a))
    .slice(0, limit);

const clampTasks = (tasks, limit = BEAM_WIDTH) =>
  tasks
    .slice()
    .sort((a, b) => getProbability(b.refinement) - getProbability(a.refinement))
    .slice(0, limit);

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

const mutateNode = (id, updater) => {
  const recurse = (node) => {
    if (node.id === id) {
      updater(node);
      return true;
    }
    if (!node.children) return false;
    return node.children.some(recurse);
  };
  recurse(treeData);
};

const appendChildren = (parentId, children) => {
  mutateNode(parentId, (node) => {
    const updated = [...(node.children || []), ...children];
    node.children = clampByProbability(updated);
  });
  refreshTree();
};

const markSolutionPath = (targetId) => {
  const path = [];
  const traverse = (node) => {
    if (node.id === targetId) {
      path.push(node.id);
      return true;
    }
    if (!node.children) return false;
    for (const child of node.children) {
      if (traverse(child)) {
        path.push(node.id);
        return true;
      }
    }
    return false;
  };
  if (traverse(treeData)) {
    solutionPathIds = new Set(path);
  }
};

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

const apiPost = async (path, payload) => {
  const controller = new AbortController();
  activeControllers.add(controller);
  try {
    const response = await fetch(`${API_BASE_URL}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
    if (!response.ok) {
      const text = await response.text();
      throw new Error(text || `Request failed with status ${response.status}`);
    }
    return response.json();
  } finally {
    activeControllers.delete(controller);
  }
};

const setSolverPhase = (phase) => {
  solverState.currentPhase = phase;
  updateIndicators();
};

const resetState = (problem) => {
  abortActiveRequests();
  treeData = {
    id: "root",
    name: "Problem Statement",
    status: NodeStatus.SEARCHING,
    details: problem,
    children: [],
  };
  logs = [];
  selectedNodeId = "root";
  solutionFound = false;
  solutionPathIds = new Set();
  setFinalAnswer("Searching for a solution...");
  renderLogs();
  refreshTree();
};

const startSolver = async () => {
  if (solverState.isSolving) return;
  const problem = elements.problemInput.value.trim();
  if (!problem) {
    alert("Введите математическую задачу");
    return;
  }

  solverState.isSolving = true;
  solverState.problem = problem;
  setSolverPhase("parsing");
  updateIndicators();
  resetState(problem);
  addLog(`Initializing AlphaProof Solver (Beam Width: ${BEAM_WIDTH})...`, "system");
  addLog(`Problem: ${problem}`, "info");

  try {
    setSolverPhase("generating_candidates");
    addLog("Phase 1: Generating strategies (Policy Network)...", "system");
    const strategyPayload = await apiPost("/strategies", { problem });
    const strategies = strategyPayload.strategies || [];
    if (!strategies.length) {
      throw new Error("Strategy generation returned no candidates");
    }

    const sorted = strategies.slice().sort((a, b) => getProbability(b) - getProbability(a));
    const topStrategies = clampByProbability(sorted);
    treeData.status = NodeStatus.PARTIAL;
    treeData.children = topStrategies;
    refreshTree();
    const prunedCount = Math.max(0, strategies.length - topStrategies.length);
    addLog(
      `Generated ${strategies.length} strategies. Expanding top ${topStrategies.length}${
        prunedCount ? ` (pruned ${prunedCount})` : ""
      }...`,
      "success"
    );

    setSolverPhase("generating_candidates");
    addLog("Phase 2: Parallel Refinement of Top Strategies...", "system");
    const expansionResults = await Promise.all(
      topStrategies.map(async (strategy) => {
        if (solutionFound) return null;
        try {
          addLog(`[Parallel] Refining strategy: ${strategy.name}`, "info");
          mutateNode(strategy.id, (node) => (node.status = NodeStatus.SEARCHING));
          refreshTree();
          const refinementPayload = await apiPost("/refinements", {
            problem,
            strategy: strategy.details || strategy.name,
          });
          if (solutionFound) return null;
          const refinements = clampByProbability(refinementPayload?.refinements || []);
          if (refinements.length) {
            appendChildren(strategy.id, refinements);
          }
          return { strategy, refinements };
        } catch (error) {
          if (isAbortError(error)) {
            return null;
          }
          throw error;
        }
      })
    );

    const validExpansions = expansionResults.filter((item) => item && item.refinements?.length);
    const verificationCandidates = validExpansions.flatMap(({ strategy, refinements }) =>
      refinements.map((refinement) => ({ strategy, refinement }))
    );
    const verificationTasks = clampTasks(verificationCandidates);
    const totalRefinements = verificationTasks.length;
    setSolverPhase("verifying");
    addLog(`Phase 3: Parallel Verification of top ${totalRefinements} tactics...`, "system");

    await Promise.all(
      verificationTasks.map(async ({ strategy, refinement }) => {
        if (solutionFound) return;
        try {
          addLog(`[Parallel] Formalizing: ${refinement.name}`, "info");
          mutateNode(refinement.id, (node) => (node.status = NodeStatus.SEARCHING));
          refreshTree();
          const formal = await apiPost("/formalize", {
            problem,
            tactic: refinement.details || refinement.name,
          });
          if (solutionFound) return;
        const leanCode = (formal?.code || "-- no code generated --").trim() || "-- no code generated --";
        mutateNode(refinement.id, (node) => {
          node.details = [node.details, leanCode].filter(Boolean).join("\n\n");
        });
        refreshTree();

        const lowerCode = leanCode.toLowerCase();
        if (lowerCode.includes("sorry")) {
          addLog(`[Fail] Formalization for ${refinement.name} still contains 'sorry'.`, "error");
          mutateNode(refinement.id, (node) => (node.status = NodeStatus.FAILED));
          refreshTree();
          return;
        }

        const verification = await apiPost("/verify", { code: leanCode });
        if (!verification) return;
        if (solutionFound) return;

          if (verification.valid) {
            addLog(`[SUCCESS] Tactic VERIFIED: ${refinement.name}`, "success");
            mutateNode(refinement.id, (node) => (node.status = NodeStatus.VERIFIED));
            mutateNode(strategy.id, (node) => (node.status = NodeStatus.VERIFIED));
            treeData.status = NodeStatus.VERIFIED;
            selectedNodeId = refinement.id;
            solutionFound = true;
            markSolutionPath(refinement.id);
            abortActiveRequests();
            setFinalAnswer(verification.finalAnswer || verification.message || leanCode);
            refreshTree();
          } else {
            addLog(`[Fail] Verification failed: ${refinement.name}`, "error");
            mutateNode(refinement.id, (node) => (node.status = NodeStatus.FAILED));
            refreshTree();
          }
        } catch (error) {
          if (isAbortError(error)) {
            return;
          }
          throw error;
        }
      })
    );

    if (solutionFound) {
      addLog("Proof successfully constructed!", "success");
      topStrategies.forEach((strategy) => {
        const node = findNode(treeData, strategy.id);
        if (node && node.status !== NodeStatus.VERIFIED) {
          node.status = NodeStatus.FAILED;
        }
      });
      refreshTree();
    } else {
      addLog("Beam search exhausted. No full proof found.", "error");
      treeData.status = NodeStatus.FAILED;
      setFinalAnswer("Beam search exhausted. No full proof found.");
      refreshTree();
    }
  } catch (error) {
    if (isAbortError(error)) {
      addLog("Cancelled remaining API requests after solution was found.", "system");
    } else {
      addLog(`Fatal error: ${error.message}`, "error");
      treeData.status = NodeStatus.FAILED;
      setFinalAnswer(error.message || "Unexpected error");
      refreshTree();
    }
  } finally {
    solverState.isSolving = false;
    setSolverPhase("idle");
    updateIndicators();
  }
};

renderLogs();
refreshTree();
updateIndicators();
elements.solveButton.addEventListener("click", startSolver);
