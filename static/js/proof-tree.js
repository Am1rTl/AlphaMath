import {ProofGraph} from "./proof-graph.js";

// Branches are fetched independently. Rows outside the scroll viewport stay out of the DOM.
const ROW_HEIGHT = 38;
const labels = {pending: "Open", expanded: "Explored", verified: "Proved", failed: "Exhausted", rejected: "Rejected", timed_out: "Timed out"};

export class ProofTree {
  constructor(viewport, select) {
    this.viewport = viewport;
    this.select = select;
    this.surface = document.createElement("div");
    this.surface.className = "tree-surface";
    viewport.append(this.surface);
    viewport.addEventListener("scroll", () => this.schedulePaint(), {passive: true});
    new ResizeObserver(() => this.schedulePaint()).observe(viewport);
    this.graph = new ProofGraph(document.getElementById("graph-viewport"), id => {
      const row = this.rows.findIndex(row => row.id === id && !row.more);
      if (row >= 0) {
        const top = row * ROW_HEIGHT;
        if (top < viewport.scrollTop || top + ROW_HEIGHT > viewport.scrollTop + viewport.clientHeight) {
          viewport.scrollTop = Math.max(0, top - viewport.clientHeight / 2);
        }
      }
      this.select(id);
    });
    this.reset(null);
  }

  reset(session) {
    this.controller?.abort();
    this.controller = new AbortController();
    this.session = session;
    this.nodes = new Map();
    this.expanded = new Set();
    this.autoOpened = new Set();
    this.errors = new Map();
    this.queue = [];
    this.busy = null;
    this.rotation = 0;
    this.rows = [];
    this.root = this.selected = null;
    this.graph.reset(session);
    this.pageSize = 8;
    this.totalNodes = null;
    this.viewport.scrollTop = 0;
    this.surface.replaceChildren();
    this.surface.style.height = "0px";
    document.getElementById("tree-range").textContent = session ? "Loading tree…" : "";
  }

  remember(item, parent) {
    let entry = this.nodes.get(item.id);
    if (!entry) {
      entry = {id: item.id, children: []};
      this.nodes.set(item.id, entry);
    }
    const changed = entry.name !== item.name || entry.status !== item.status || entry.count !== item.childCount;
    Object.assign(entry, {parent, name: item.name, status: item.status, count: item.childCount});
    return changed;
  }

  merge(data) {
    this.root = data.root;
    let changed = this.remember(data.node, data.parent);
    const parent = this.nodes.get(data.node.id);
    data.children.forEach((child, i) => {
      changed = this.remember(child, parent.id) || changed;
      const index = data.offset + i;
      if (parent.children[index] !== child.id) {
        parent.children[index] = child.id;
        changed = true;
      }
    });
    if (parent.id === this.root && !this.autoOpened.has(parent.id)) {
      this.expanded.add(parent.id);
      this.autoOpened.add(parent.id);
      changed = true;
    }
    // Show the root, reviewed statements and their first proposals immediately.
    if (this.expanded.has(parent.id) && (parent.id === this.root || parent.parent === this.root)) {
      for (const id of parent.children.slice(0, 2)) {
        const child = this.nodes.get(id);
        if (child?.count && !this.autoOpened.has(id)) {
          this.autoOpened.add(id);
          this.expanded.add(id);
          this.request(id, 0);
          changed = true;
        }
      }
    }
    return changed;
  }

  observe(data) {
    this.graph.observe(data);
    const changed = this.merge(data);
    const selected = this.selected !== data.node.id;
    this.selected = data.node.id;
    const total = data.report?.totalNodes;
    const totalChanged = Number.isSafeInteger(total) && total !== this.totalNodes;
    if (totalChanged) this.totalNodes = total;
    if (changed || selected || totalChanged) this.layout();
  }

  request(id, offset) {
    const key = id + "/" + offset;
    if (this.busy === key || this.queue.some(job => job.key === key)) return;
    this.queue.push({id, offset, key});
    this.next();
  }

  async next() {
    if (this.busy || !this.queue.length || document.hidden) return;
    const job = this.queue.shift();
    const guard = this.controller;
    this.busy = job.key;
    try {
      const params = new URLSearchParams({view: "branch", node: job.id, offset: job.offset});
      const response = await fetch(`/api/session/${this.session}/graph?${params}`, {signal: guard.signal});
      if (!response.ok) throw new Error("Branch could not be loaded");
      const data = await response.json();
      if (guard !== this.controller) return;
      const recovered = this.errors.delete(job.id);
      if (this.merge(data) || recovered) this.layout();
    } catch (error) {
      if (guard === this.controller && !guard.signal.aborted) {
        this.errors.set(job.id, job.offset);
        this.layout();
      }
    } finally {
      if (guard === this.controller) {
        this.busy = null;
        this.next();
      }
    }
  }

  tick() {
    this.graph.tick();
    this.next();
    if (this.busy || !this.rows.length) return;
    // Refresh one expanded branch page per poll, including leaves whose parent can grow.
    const pages = [];
    for (const {id, more} of this.rows) {
      if (more || !this.expanded.has(id)) continue;
      const item = this.nodes.get(id);
      for (let offset = 0; offset < Math.max(1, item.children.length); offset += this.pageSize) {
        if (id !== this.selected || offset) pages.push({id, offset});
      }
    }
    if (pages.length) {
      const job = pages[this.rotation++ % pages.length];
      this.request(job.id, job.offset);
    }
  }

  toggle(id) {
    const item = this.nodes.get(id);
    if (!item) return;
    if (this.expanded.delete(id)) {
      this.queue = this.queue.filter(job => job.id !== id);
    } else {
      this.expanded.add(id);
      if (item.count && !item.children.length) this.request(id, 0);
    }
    this.layout();
  }

  layout() {
    const rows = [];
    let maxDepth = 0;
    const stack = this.root ? [{id: this.root, depth: 0, rails: [], last: true}] : [];
    while (stack.length) {
      const row = stack.pop();
      rows.push(row);
      maxDepth = Math.max(maxDepth, row.depth);
      if (row.more || !this.expanded.has(row.id)) continue;
      const item = this.nodes.get(row.id);
      const depth = row.depth + 1;
      const rails = row.last ? row.rails : [...row.rails, row.depth];
      const hasMore = this.errors.has(row.id) || item.children.length < item.count;
      if (hasMore) {
        stack.push({id: row.id, depth, more: true, rails, last: true});
      }
      for (let i = item.children.length - 1; i >= 0; i--) {
        if (item.children[i]) stack.push({id: item.children[i], depth, rails, last: !hasMore && i === item.children.length - 1});
      }
    }
    this.rows = rows;
    this.surface.style.minWidth = Math.max(260, 210 + maxDepth * 17) + "px";
    this.surface.style.height = rows.length * ROW_HEIGHT + "px";
    document.getElementById("tree-range").textContent =
      this.totalNodes >= this.nodes.size ? `${this.nodes.size} of ${this.totalNodes} nodes loaded` : `${this.nodes.size} nodes loaded`;
    this.schedulePaint();
  }

  schedulePaint() {
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => { this.frame = 0; this.paint(); });
  }

  paint() {
    const first = Math.max(0, Math.floor(this.viewport.scrollTop / ROW_HEIGHT) - 3);
    const end = Math.min(this.rows.length, first + Math.ceil(this.viewport.clientHeight / ROW_HEIGHT) + 7);
    const layer = document.createDocumentFragment();
    const focused = document.activeElement?.dataset.treeFocus;
    for (let i = first; i < end; i++) {
      const {id, depth, more, rails, last} = this.rows[i];
      const item = this.nodes.get(id);
      const row = document.createElement("div");
      row.className = "proof-row";
      row.style.top = i * ROW_HEIGHT + "px";
      row.style.setProperty("--indent", depth * 17 + "px");
      row.dataset.depth = depth;
      for (const level of last ? rails : [...rails, depth]) {
        const rail = document.createElement("i");
        rail.className = "tree-rail";
        rail.style.left = level * 17 - 3 + "px";
        row.append(rail);
      }
      const button = (text, action, cls, label) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = cls;
        b.textContent = text;
        b.dataset.treeFocus = cls + "-" + id;
        b.setAttribute("aria-label", label);
        b.title = label;
        b.onclick = action;
        row.append(b);
        return b;
      };
      if (more) {
        const retry = this.errors.has(id);
        const text = retry ? "Retry loading branch" : `Show more · ${item.count - item.children.length} remaining`;
        button(text, () => this.request(id, retry ? this.errors.get(id) : item.children.length), "tree-more", text);
      } else {
        const open = this.expanded.has(id);
        const expander = button(item.count ? (open ? "▾" : "▸") : "·", () => this.toggle(id), "tree-toggle",
                                (open ? "Collapse " : "Expand ") + item.name);
        expander.disabled = !item.count;
        if (item.count) expander.setAttribute("aria-expanded", String(open));
        const name = item.name.replace(/\s+/g, " ");
        const pick = button(name, () => {
          if (item.count && !this.expanded.has(id)) this.toggle(id);
          this.select(id);
        }, "tree-label", name);
        pick.setAttribute("aria-current", String(id === this.selected));
        row.dataset.status = item.status;
        row.classList.toggle("selected", id === this.selected);
        const status = document.createElement("span");
        status.className = "tree-state";
        status.textContent = (labels[item.status] || item.status) + (item.count ? " · " + item.count : "");
        row.append(status);
      }
      layer.append(row);
    }
    this.surface.replaceChildren(layer);
    if (focused) this.surface.querySelector(`[data-tree-focus="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
  }
}
