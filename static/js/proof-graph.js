// Lay out the open branches once per tree change. Scrolling paints a viewport-sized canvas.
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
      if (point) this.inspect(point.id, point.index);
    });
    viewport.addEventListener("keydown", e => this.keydown(e));
  }

  reset() {
    this.points = [];
    this.byId = new Map();
    this.visible = [];
    this.maxDepth = this.lastLeaf = 0;
    this.selected = this.hover = this.cursor = null;
    this.viewport.scrollTo(0, 0);
    this.schedule();
  }

  update(rows, nodes, selected) {
    this.points = [];
    this.byId = new Map();
    this.maxDepth = 0;
    for (const [index, row] of rows.entries()) {
      if (row.more) continue;
      const item = nodes.get(row.id);
      const point = {id: item.id, name: item.name, status: item.status, depth: row.depth, index,
                     parent: this.byId.get(item.parent), children: [], order: this.points.length};
      this.points.push(point);
      this.byId.set(point.id, point);
      point.parent?.children.push(point);
      this.maxDepth = Math.max(this.maxDepth, row.depth);
    }
    let leaf = 0;
    for (const point of this.points) {
      if (!point.children.length) point.row = leaf++;
    }
    this.lastLeaf = Math.max(0, leaf - 1);
    for (let i = this.points.length - 1; i >= 0; i--) {
      const point = this.points[i];
      if (point.children.length) point.row = (point.children[0].row + point.children.at(-1).row) / 2;
    }
    if (selected !== this.selected) this.cursor = null;
    this.selected = selected;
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
    return this.visible.find(p => Math.hypot(p.x - x, p.y - y) <= 13);
  }

  keydown(event) {
    const point = this.byId.get(this.cursor) || this.byId.get(this.selected) || this.points[0];
    if (!point) return;
    let next;
    switch (event.key) {
      case "ArrowUp": next = this.points[point.order - 1]; break;
      case "ArrowDown": next = this.points[point.order + 1]; break;
      case "ArrowLeft": next = point.parent; break;
      case "ArrowRight": next = point.children[0]; break;
      case "Enter": event.preventDefault(); this.inspect(point.id, point.index); return;
      default: return;
    }
    event.preventDefault();
    if (!next) return;
    this.cursor = next.id;
    this.hover = null;
    this.viewport.scrollTo(next.depth * this.dx + this.left - this.viewport.clientWidth / 2,
                           next.row * LEAF_GAP + this.top - this.viewport.clientHeight / 2);
    this.schedule();
  }

  paint() {
    const ctx = this.context;
    if (!ctx) return;
    const width = this.viewport.clientWidth, height = this.viewport.clientHeight;
    if (!width || !height) return;
    const labelWidth = Math.min(145, Math.floor(width / 4));
    this.dx = Math.max(72, Math.min(160, (width - MARGIN - labelWidth) / Math.max(1, this.maxDepth)));
    this.left = Math.max(MARGIN, (width - labelWidth - this.maxDepth * this.dx) / 2);
    this.top = Math.max(MARGIN, (height - this.lastLeaf * LEAF_GAP) / 2);
    this.space.style.width = Math.ceil(this.maxDepth * this.dx + this.left + labelWidth) + "px";
    this.space.style.height = Math.ceil(this.lastLeaf * LEAF_GAP + this.top + MARGIN) + "px";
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
      point.y = this.top + point.row * LEAF_GAP - this.viewport.scrollTop;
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
      ctx.strokeStyle = path.has(point.id) ? "#78adf1" : "#405774";
      ctx.lineWidth = path.has(point.id) ? 2 : 1.4;
      ctx.stroke();
    }
    for (const point of this.visible) {
      const active = point.id === focus?.id || point.id === this.selected;
      ctx.beginPath();
      ctx.arc(point.x, point.y, active ? 7 : 5, 0, 2 * Math.PI);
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
      if (limit < 24) continue;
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
