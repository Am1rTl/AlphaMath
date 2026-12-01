// One viewport-sized canvas serves the full overview and the scrollable detail scale.
const LEAF_GAP = 38;
const MARGIN = 28;
const statuses = {
  pending: ["Open", "#d3b37f"], expanded: ["Explored", "#74a8e7"],
  failed: ["Exhausted", "#8694a8"], timed_out: ["Timed out", "#b8a2ec"], rejected: ["Rejected", "#f2909e"], verified: ["Proved", "#6ee7b7"],
};

export class ProofGraph {
  constructor(viewport, inspect) {
    this.viewport = viewport;
    this.inspect = inspect;
    this.space = viewport.firstElementChild;
    this.canvas = this.space.querySelector("canvas");
    this.context = this.canvas.getContext("2d");
    this.caption = document.getElementById("graph-caption");
    this.count = document.getElementById("graph-count");
    this.fit = document.getElementById("graph-fit");
    this.detail = document.getElementById("graph-detail");
    this.legend = new Map();
    const key = viewport.closest(".proof-graph-panel").querySelector(".graph-key");
    key.replaceChildren();
    for (const [status, [label, color]] of Object.entries(statuses)) {
      const item = document.createElement("span");
      item.style.setProperty("--node-color", color);
      item.textContent = label;
      if (status === "failed") item.title = "Available continuations for this branch have been exhausted.";
      key.append(item);
      this.legend.set(status, item);
    }
    this.fit.onclick = () => this.setScale(false);
    this.detail.onclick = () => this.setScale(true);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) this.queueLoad();
    });
    viewport.addEventListener("scroll", () => this.schedule(), {passive: true});
    new ResizeObserver(() => this.schedule()).observe(viewport);
    this.canvas.addEventListener("pointermove", e => {
      const point = this.hit(e);
      if (this.hover === point?.id) return;
      this.hover = point?.id;
      this.canvas.style.cursor = point ? "pointer" : "";
      this.schedule();
    });
    this.canvas.addEventListener("pointerleave", () => {
      this.hover = null;
      this.schedule();
    });
    this.canvas.addEventListener("click", e => {
      const point = this.hit(e);
      if (point) this.inspect(point.id);
    });
    viewport.addEventListener("keydown", e => this.keydown(e));
  }

  reset(session) {
    this.controller?.abort();
    clearTimeout(this.timer);
    this.timer = null;
    this.controller = new AbortController();
    this.session = session;
    this.records = new Map();
    this.loaded = this.refreshOffset = 0;
    this.total = this.sessionStatus = null;
    this.more = true;
    this.busy = this.sweep = this.refreshDue = false;
    this.nextRefresh = 0;
    this.points = [];
    this.byId = new Map();
    this.visible = [];
    this.maxDepth = this.lastLeaf = 0;
    this.selected = this.hover = this.cursor = null;
    this.setScale(false);
    this.count.textContent = "";
    for (const [status, item] of this.legend) item.textContent = statuses[status][0];
  }

  setScale(detailed) {
    this.detailed = detailed;
    this.fit.setAttribute("aria-pressed", String(!detailed));
    this.detail.setAttribute("aria-pressed", String(detailed));
    this.centerAfterPaint = detailed;
    if (!detailed) this.viewport.scrollTo(0, 0);
    this.schedule();
  }

  observe(data) {
    const active = ["running", "queued", "pausing"].includes(data.status);
    if (this.sessionStatus && this.sessionStatus !== data.status && !active) {
      this.sweep = true;
      this.refreshOffset = 0;
    }
    this.sessionStatus = data.status;
    if (Number.isSafeInteger(data.report?.totalNodes)) {
      this.total = data.report.totalNodes;
      if (this.total > this.loaded) this.more = true;
    }
    if (this.selected !== data.node.id) {
      this.selected = data.node.id;
      this.cursor = null;
      this.schedule();
    }
    this.tick();
  }

  tick() {
    if (["running", "queued", "pausing"].includes(this.sessionStatus) &&
        performance.now() >= this.nextRefresh) this.refreshDue = true;
    this.queueLoad();
  }

  queueLoad(delay = 0) {
    if (!this.sessionStatus || this.busy || this.timer !== null || document.hidden) return;
    if (!this.more && !this.sweep && !this.refreshDue) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      this.load();
    }, delay);
  }

  async load() {
    if (document.hidden) return;
    const guard = this.controller;
    this.busy = true;
    const append = this.more;
    const offset = append ? this.loaded : this.refreshOffset;
    let delay = 160;
    try {
      const response = await fetch(`/api/session/${this.session}/graph?view=overview&offset=${offset}`,
                                   {signal: guard.signal, cache: "no-store"});
      if (!response.ok) throw new Error("Cannot load graph");
      const data = await response.json();
      if (guard !== this.controller) return;
      let changed = false;
      for (const item of data.nodes) {
        const previous = this.records.get(item.id);
        if (!previous || previous.name !== item.name || previous.status !== item.status || previous.parent !== item.parent) {
          this.records.set(item.id, item);
          changed = true;
        }
      }
      if (append) {
        this.loaded = offset + data.nodes.length;
        this.more = data.nextOffset !== null;
        if (!this.more) {
          this.refreshDue = false;
          this.nextRefresh = performance.now() + 5000;
        }
      } else {
        this.refreshDue = false;
        this.refreshOffset = data.nextOffset ?? 0;
        if (!this.refreshOffset) this.sweep = false;
        this.nextRefresh = performance.now() + 5000;
      }
      // For large archives, avoid recomputing the full layout after every page.
      if ((changed && !append) || this.points.length < this.records.size &&
          (!this.more || this.records.size >= this.points.length * 1.4)) this.layout();
      const total = Math.max(this.total || 0, this.loaded);
      this.count.textContent = this.more
        ? `${this.loaded}${this.total ? " / " + total : ""} nodes loaded…` : `${this.loaded} nodes in graph`;
    } catch (error) {
      if (guard === this.controller && !guard.signal.aborted) {
        this.count.textContent = "Graph load interrupted. Retrying…";
        delay = 3500;
      }
    } finally {
      if (guard === this.controller) {
        this.busy = false;
        this.queueLoad(delay);
      }
    }
  }

  layout() {
    const byId = new Map();
    for (const item of this.records.values()) byId.set(item.id, {...item, children: []});
    const totals = new Map();
    for (const point of byId.values()) totals.set(point.status, (totals.get(point.status) || 0) + 1);
    for (const [status, item] of this.legend) item.textContent = statuses[status][0] + " · " + (totals.get(status) || 0);
    const roots = [];
    for (const point of byId.values()) {
      if (!point.parent) roots.push(point);
      point.parent = byId.get(point.parent);
      point.parent?.children.push(point);
    }
    this.byId = byId;
    this.points = [];
    this.maxDepth = 0;
    const stack = roots.reverse();
    let leaf = 0;
    while (stack.length) {
      const point = stack.pop();
      point.depth = point.parent ? point.parent.depth + 1 : 0;
      point.order = this.points.length;
      this.points.push(point);
      this.maxDepth = Math.max(this.maxDepth, point.depth);
      if (!point.children.length) point.row = leaf++;
      for (let i = point.children.length - 1; i >= 0; i--) stack.push(point.children[i]);
    }
    this.lastLeaf = Math.max(0, leaf - 1);
    for (let i = this.points.length - 1; i >= 0; i--) {
      const point = this.points[i];
      if (point.children.length) point.row = (point.children[0].row + point.children.at(-1).row) / 2;
    }
    this.schedule();
  }

  schedule() {
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => { this.frame = 0; this.paint(); });
  }

  hit(event) {
    const rect = this.canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    let nearest, distance = 13;
    for (const p of this.visible) {
      const d = Math.hypot(p.x - x, p.y - y);
      if (d < distance) { distance = d; nearest = p; }
    }
    return nearest;
  }

  keydown(event) {
    const point = this.byId.get(this.cursor) || this.byId.get(this.selected) || this.points[0];
    if (!point) return;
    let next;
    switch (event.key) {
      case "Home": next = this.points[0]; break;
      case "End": next = this.points.at(-1); break;
      case "ArrowUp": next = this.points[point.order - 1]; break;
      case "ArrowDown": next = this.points[point.order + 1]; break;
      case "ArrowLeft": next = point.parent; break;
      case "ArrowRight": next = point.children[0]; break;
      case "Enter": event.preventDefault(); this.inspect(point.id); return;
      default: return;
    }
    event.preventDefault();
    if (!next) return;
    this.cursor = next.id;
    this.hover = null;
    this.viewport.scrollTo(next.depth * this.dx + this.left - this.viewport.clientWidth / 2,
                           next.row * this.dy + this.top - this.viewport.clientHeight / 2);
    this.schedule();
  }

  paint() {
    const ctx = this.context;
    if (!ctx) return;
    const width = this.viewport.clientWidth, height = this.viewport.clientHeight;
    if (!width || !height) return;
    const labelWidth = Math.min(145, Math.floor(width / 4));
    const fitDx = (width - MARGIN - labelWidth) / Math.max(1, this.maxDepth);
    this.dx = this.detailed ? Math.max(100, Math.min(160, fitDx)) : Math.min(160, fitDx);
    this.dy = this.detailed ? LEAF_GAP : Math.min(LEAF_GAP, (height - 2 * MARGIN) / Math.max(1, this.lastLeaf));
    this.left = Math.max(MARGIN, (width - labelWidth - this.maxDepth * this.dx) / 2);
    this.top = Math.max(MARGIN, (height - this.lastLeaf * this.dy) / 2);
    this.space.style.width = this.detailed ? Math.ceil(this.maxDepth * this.dx + this.left + labelWidth) + "px" : "100%";
    this.space.style.height = this.detailed ? Math.ceil(this.lastLeaf * this.dy + this.top + MARGIN) + "px" : "100%";
    if (this.centerAfterPaint) {
      this.centerAfterPaint = false;
      const focus = this.byId.get(this.cursor) || this.byId.get(this.selected);
      if (focus) this.viewport.scrollTo(this.left + focus.depth * this.dx - width / 2,
                                       this.top + focus.row * this.dy - height / 2);
    }
    const scale = Math.min(window.devicePixelRatio || 1, 2);
    const cw = Math.round(width * scale), ch = Math.round(height * scale);
    if (this.canvas.width !== cw || this.canvas.height !== ch) {
      this.canvas.width = cw;
      this.canvas.height = ch;
    }
    this.canvas.style.width = width + "px";
    this.canvas.style.height = height + "px";
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    ctx.clearRect(0, 0, width, height);
    this.visible = [];
    const focus = this.byId.get(this.hover) || this.byId.get(this.cursor) || this.byId.get(this.selected);
    const path = new Set();
    for (let node = focus; node; node = node.parent) path.add(node.id);
    for (const point of this.points) {
      point.x = this.left + point.depth * this.dx - this.viewport.scrollLeft;
      point.y = this.top + point.row * this.dy - this.viewport.scrollTop;
      if (point.x >= -14 && point.x <= width + 14 && point.y >= -14 && point.y <= height + 14) {
        this.visible.push(point);
      }
      const parent = point.parent;
      if (!parent || point.x < 0 || parent.x > width ||
          Math.max(parent.y, point.y) < 0 || Math.min(parent.y, point.y) > height) continue;
      const mid = (point.x + parent.x) / 2;
      ctx.beginPath();
      ctx.moveTo(parent.x, parent.y);
      ctx.bezierCurveTo(mid, parent.y, mid, point.y, point.x, point.y);
      ctx.strokeStyle = path.has(point.id) ? "#78adf1" : point.status === "rejected" ? "#b96878" : "#405774";
      ctx.lineWidth = path.has(point.id) ? 2 : 1.4;
      ctx.stroke();
    }
    for (const point of this.visible) {
      const active = point.id === focus?.id || point.id === this.selected;
      ctx.beginPath();
      ctx.arc(point.x, point.y, active ? 7 : Math.min(5, Math.max(1.3, this.dy / 3)), 0, 2 * Math.PI);
      ctx.fillStyle = statuses[point.status]?.[1] || "#98a7be";
      ctx.fill();
      if (active) {
        ctx.beginPath();
        ctx.arc(point.x, point.y, 10, 0, 2 * Math.PI);
        ctx.strokeStyle = "#dbeafe";
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
      const limit = Math.max(0, Math.min(width - point.x - 12, point.children.length ? this.dx - 26 : labelWidth - 10));
      if (limit < 24 || (!active && this.dy < 16)) continue;
      ctx.font = "11px system-ui, sans-serif";
      let text = point.name.replace(/\s+/g, " ").slice(0, 60);
      if (ctx.measureText(text).width > limit) {
        let lo = 0, hi = text.length;
        while (lo < hi) {
          const mid = Math.ceil((lo + hi) / 2);
          if (ctx.measureText(text.slice(0, mid) + "…").width <= limit) lo = mid;
          else hi = mid - 1;
        }
        text = text.slice(0, lo) + "…";
      }
      // A dark outline keeps names legible where a neighboring branch crosses the label.
      ctx.lineWidth = 3;
      ctx.strokeStyle = "#050d19";
      ctx.strokeText(text, point.x + 10, point.y - 7);
      ctx.fillStyle = active ? "#eef6ff" : "#b1c2d7";
      ctx.fillText(text, point.x + 10, point.y - 7);
    }
    const caption = focus ? (statuses[focus.status]?.[0] || focus.status) + " · " + focus.name.replace(/\s+/g, " ")
                          : this.points.length ? "Select a step to inspect it." : "Select a search to view its graph.";
    if (this.caption.textContent !== caption) this.caption.textContent = this.caption.title = caption;
  }
}
