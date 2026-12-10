const api = require("../../utils/api");
const live = require("../../utils/live");
const U = require("../../utils/util");

const { store } = live;
const MODE_IDS = Object.keys(U.MODES);
const dec = (s) => { try { return decodeURIComponent(s || ""); } catch (e) { return s || ""; } };
const saved = (k, d) => { try { return JSON.parse(wx.getStorageSync(k) || "null") || d; } catch (e) { return d; } };

function readB64(path) {
  return new Promise((resolve, reject) => {
    wx.getFileSystemManager().readFile({ filePath: path, encoding: "base64", success: (r) => resolve(r.data), fail: (e) => reject(new Error(e.errMsg)) });
  });
}

Page({
  data: {
    nodes: [], nodeLabels: [], nodeIndex: 0,
    agents: [], single: false,
    cwd: "", cwds: [], home: "", allowHint: "",
    modes: { list: [], labels: [], index: 0 }, modeHint: "",
    models: { list: [], labels: [], index: 0 }, efforts: { list: [], labels: [], index: 0 },
    prompt: "", atts: [], error: "", busy: false,
  },

  async onLoad(q) {
    this.want = { node: dec(q.node), cwd: dec(q.cwd) };
    this.atts = [];
    try { await live.loadConfig(); } catch (e) { this.setData({ error: e.message }); }
    const nodes = (store.config && store.config.nodes) || [];
    const ids = [this.want.node, wx.getStorageSync("center.node")].concat(nodes.map((n) => n.id));
    const pick = ids.find((id) => id != null && nodes.some((n) => n.id === id && n.online));
    const index = Math.max(0, nodes.findIndex((n) => n.id === (pick != null ? pick : (nodes[0] || {}).id)));
    this.setData({
      nodes: nodes.map((n) => ({ id: n.id, online: n.online })),
      nodeLabels: nodes.map((n) => n.label + (n.online ? "" : "（离线）")),
      nodeIndex: index,
    });
    this.fillNode(true);
  },

  node() {
    const n = this.data.nodes[this.data.nodeIndex];
    return (n && live.nodeInfo(n.id)) || { id: "", agents: {}, cwds: [] };
  },

  allowed(p) {
    const cfg = this.node();
    if (!cfg.allowDirs) return true;
    return cfg.allowDirs.some((d) => p === d || p.indexOf(d.replace(/[\\/]$/, "") + (d.indexOf("\\") >= 0 ? "\\" : "/")) === 0);
  },

  fillNode(keepCwd) {
    const cfg = this.node();
    const want = saved("center.agents", ["claude"]);
    const agents = Object.keys(cfg.agents || {}).map((k) => {
      const a = cfg.agents[k];
      return { id: k, label: a.label || k, ok: Boolean(a.ok), on: Boolean(a.ok && want.indexOf(k) >= 0) };
    });
    let cwd = this.data.cwd;
    if (!keepCwd || !cwd || !this.allowed(cwd)) {
      const here = this.want.cwd && (this.want.node || "") === (cfg.id || "") && this.allowed(this.want.cwd) ? this.want.cwd : "";
      cwd = here || (cfg.cwds || [])[0] || (cfg.allowDirs || [])[0] || cfg.home || "";
    }
    const max = cfg.maxMode ? MODE_IDS.indexOf(cfg.maxMode) : MODE_IDS.length - 1;
    let mode = wx.getStorageSync("center.mode") || "full";
    if (MODE_IDS.indexOf(mode) > max) mode = MODE_IDS[max];
    this.setData({
      agents, cwd, home: cfg.home || "",
      cwds: (cfg.cwds || []).map((p) => ({ path: p, short: U.shortPath(p, cfg.home) })),
      allowHint: cfg.allowDirs ? `这台电脑允许远程使用的目录：${cfg.allowDirs.map((d) => U.shortPath(d, cfg.home)).join("、")}` : "",
      modes: U.choices(MODE_IDS.slice(0, max + 1).map((id) => ({ id, label: U.MODES[id] })), mode),
      modeHint: U.MODE_HINT[mode],
    });
    this.refreshPickers();
  },

  async refreshPickers() {
    const on = this.data.agents.filter((a) => a.on);
    const single = on.length === 1;
    this.setData({ single });
    if (!single) return;
    const agent = on[0].id;
    const o = await live.options(agent, this.node().id || "");
    const keep = saved("center.task." + agent, {});
    this.setData({ models: U.choices(o.models, keep.model || "", "默认模型"), efforts: U.choices(o.efforts, keep.effort || "", "默认强度") });
  },

  onNode(e) {
    const nodeIndex = Number(e.detail.value);
    if (!this.data.nodes[nodeIndex].online) U.toast("这台电脑现在离线", true);
    if (this.atts.length) { this.atts = []; this.renderAtts(); U.toast("换了电脑，附件要重新添加", true); }
    this.setData({ nodeIndex });
    this.fillNode(false);
  },

  toggleAgent(e) {
    const i = Number(e.currentTarget.dataset.i);
    const a = this.data.agents[i];
    if (!a.ok) return U.toast("这台电脑上没找到它的命令行程序", true);
    this.setData({ [`agents[${i}].on`]: !a.on });
    this.refreshPickers();
  },

  onCwd(e) { this.setData({ cwd: e.detail.value }); },
  pickCwd(e) { this.setData({ cwd: e.currentTarget.dataset.path }); },
  onPrompt(e) { this.setData({ prompt: e.detail.value }); },
  onMode(e) {
    const index = Number(e.detail.value);
    this.setData({ "modes.index": index, modeHint: U.MODE_HINT[this.data.modes.list[index].id] });
  },
  onChoice(e) { this.setData({ [e.currentTarget.dataset.box + ".index"]: Number(e.detail.value) }); },

  attach() {
    wx.showActionSheet({
      itemList: ["从相册选图片", "拍照", "从微信聊天里选文件"],
      success: ({ tapIndex }) => {
        if (tapIndex === 2) {
          wx.chooseMessageFile({
            count: 9, type: "all",
            success: (r) => this.addFiles(r.tempFiles.map((f) => ({ path: f.path, size: f.size, name: f.name, image: f.type === "image" }))),
          });
          return;
        }
        wx.chooseMedia({
          count: 9, mediaType: ["image"], sourceType: [tapIndex === 0 ? "album" : "camera"],
          success: (r) => this.addFiles(r.tempFiles.map((f) => {
            const m = f.tempFilePath.match(/\.(\w+)$/);
            return { path: f.tempFilePath, size: f.size, name: `图片-${Date.now().toString(36)}.${m ? m[1] : "jpg"}`, image: true };
          })),
        });
      },
    });
  },

  async addFiles(files) {
    const node = this.node().id || "";
    for (const f of files) {
      if (f.size > U.MAX_UPLOAD) { U.toast(`${f.name} 太大（上限 25 MB）`, true); continue; }
      const item = { uid: "a" + Date.now() + Math.random(), id: null, name: f.name, path: f.path, image: f.image, loading: true };
      this.atts.push(item);
      this.renderAtts();
      try {
        const res = await api.call("/api/upload", { node, name: f.name, mime: "", data: await readB64(f.path) });
        item.id = res.id;
      } catch (e) {
        U.toast(e.message, true);
        this.atts = this.atts.filter((a) => a !== item);
      }
      item.loading = false;
      this.renderAtts();
    }
  },

  removeAtt(e) {
    this.atts.splice(Number(e.currentTarget.dataset.i), 1);
    this.renderAtts();
  },

  renderAtts() {
    this.setData({ atts: this.atts.map((a) => ({ uid: a.uid, name: a.name, path: a.path, image: a.image, loading: a.loading })) });
  },

  async submit() {
    if (this.data.busy) return;
    const agents = this.data.agents.filter((a) => a.on).map((a) => a.id);
    const prompt = this.data.prompt.trim();
    const cwd = this.data.cwd.trim();
    const node = this.node();
    if (store.config && store.config.multi && !node.online) return this.setData({ error: "这台电脑现在离线" });
    if (!agents.length) return this.setData({ error: "至少选一个 Agent" });
    if (!prompt && !this.atts.length) return this.setData({ error: "写一下任务内容" });
    if (this.atts.some((a) => a.loading)) return this.setData({ error: "附件还在上传" });
    const single = agents.length === 1;
    const pick = (box) => (this.data[box].list[this.data[box].index] || {}).id || "";
    const model = single ? pick("models") : "";
    const effort = single ? pick("efforts") : "";
    const mode = pick("modes") || "full";
    this.setData({ busy: true, error: "" });
    try {
      const res = await api.call("/api/task", { node: node.id || "", agents, prompt, cwd, mode, model, effort, attachments: this.atts.map((a) => a.id) });
      wx.setStorageSync("center.agents", JSON.stringify(agents));
      wx.setStorageSync("center.node", node.id || "");
      wx.setStorageSync("center.mode", mode);
      if (single) wx.setStorageSync("center.task." + agents[0], JSON.stringify({ model, effort }));
      const errs = res.errors || [];
      if (errs.length) U.toast("部分失败：" + errs.join("；"), true);
      if (res.keys && res.keys[0]) wx.redirectTo({ url: "/pages/session/session?key=" + encodeURIComponent(res.keys[0]) });
      else wx.navigateBack();
    } catch (e) {
      this.setData({ error: e.message, busy: false });
    }
  },
});
