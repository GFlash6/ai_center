// A markdown document from one of the computers, rendered. Opened from a .md path in a session
// (?node=&path=) or from the session menu (?node=&base=, asks for the path).
const api = require("../../utils/api");
const live = require("../../utils/live");
const U = require("../../utils/util");

const { store } = live;
const isAbs = (p) => /^(\/|~|[A-Za-z]:[\\/]|\\\\)/.test(p);

Page({
  data: { name: "", meta: "", html: "", rawText: "", raw: false, isMd: true, error: "", loading: false,
          links: [], nodes: [], nodeLabels: [], nodeIndex: 0, multi: false, path: "", input: "" },

  onLoad(q) {
    const multi = Boolean(store.config && store.config.multi);
    const nodes = ((store.config && store.config.nodes) || []).filter((n) => n.online !== false);
    let nodeIndex = Math.max(0, nodes.findIndex((n) => n.id === (q.node ? decodeURIComponent(q.node) : "")));
    this.setData({ multi, nodes, nodeLabels: nodes.map((n) => n.label || n.id), nodeIndex });
    const path = q.path ? decodeURIComponent(q.path) : "";
    const base = q.base ? decodeURIComponent(q.base) : "";
    if (path) this.load(path);
    else this.setData({ input: base ? base.replace(/[\\/]$/, "") + "/" : "", name: "打开文档" });
  },

  node() {
    const n = this.data.nodes[this.data.nodeIndex];
    return n ? n.id : "";
  },

  async load(path) {
    if (!isAbs(path)) return this.setData({ error: "要写完整路径（以 / 、~ 或盘符开头）：" + path, input: path });
    this.setData({ loading: true, error: "", path, input: path });
    wx.setNavigationBarTitle({ title: path.split(/[\\/]/).pop() || "文档" });
    try {
      const q = { path };
      if (this.data.multi) q.node = this.node();
      const r = await api.call("/api/doc?" + api.query(q));
      this.text = r.text || "";
      this.docPath = r.path || path;
      const n = this.data.nodes[this.data.nodeIndex];
      const size = r.size < 1024 ? r.size + " 字节" : (r.size / 1024).toFixed(1) + " KB";
      this.setData({ name: r.name || path, meta: `${this.data.multi && n ? (n.label || n.id) + " · " : ""}${this.docPath} · ${size}`,
                     isMd: U.MD.isDoc(this.docPath), raw: false, loading: false, input: this.docPath });
      this.render();
    } catch (e) {
      this.setData({ loading: false, error: e.message, html: "", links: [] });
    }
  },

  render() {
    const docs = [];
    const isMd = this.data.isMd && !this.data.raw;
    const html = isMd ? U.md(this.text, { breaks: false, docs }) : "";
    const dir = U.MD.dirname(this.docPath || "");
    this.setData({
      html, rawText: isMd ? "" : this.text,
      links: docs.slice(0, 30).map((p) => ({ path: U.MD.resolve(dir, p), name: p })),
    });
  },

  onNode(e) {
    this.setData({ nodeIndex: Number(e.detail.value) });
    if (this.data.path) this.load(this.data.path);
  },
  onInput(e) { this.setData({ input: e.detail.value }); },
  open() {
    const p = (this.data.input || "").trim();
    if (p) this.load(p);
  },
  openLink(e) {
    const q = { node: this.node(), path: e.currentTarget.dataset.path };
    wx.navigateTo({ url: "/pages/doc/doc?" + api.query(q) });
  },
  toggleRaw() { this.setData({ raw: !this.data.raw }); this.render(); },
  copy() { if (this.text) wx.setClipboardData({ data: this.text }); },
  reload() { if (this.data.path) this.load(this.data.path); },
});
