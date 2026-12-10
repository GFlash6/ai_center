const api = require("../../utils/api");
const live = require("../../utils/live");
const U = require("../../utils/util");

const { store } = live;
const isBrain = (s) => s && s.agent === "brain";
const multi = () => Boolean(store.config && store.config.multi);

function visible(s, f) {
  if (isBrain(s)) return true;
  if (f.node && s.node !== f.node) return false;
  if (f.agent && s.agent !== f.agent) return false;
  if (f.scope === "active") {
    const recent = Date.now() - s.updated < 24 * 3600 * 1000;
    if (!(s.live || s.drv || s.status !== "done" || recent)) return false;
  }
  if (f.query) {
    const hay = `${s.title} ${s.name} ${s.cwd} ${s.lastUser} ${s.lastReply} ${s.id} ${s.nodeLabel || ""}`.toLowerCase();
    if (hay.indexOf(f.query.toLowerCase()) < 0) return false;
  }
  return true;
}

function groupOf(s) {
  if (isBrain(s)) return "调度大脑";
  if (s.status === "waiting" || s.status === "failed") return "需要你处理";
  if (s.status === "busy") return "运行中";
  if (s.status === "idle") return "在线空闲";
  return "最近会话";
}

function card(s) {
  const node = live.nodeInfo(s.node);
  const sub = isBrain(s)
    ? `派活 · 跟进 · 汇报${s.watching ? ` · 关注 ${s.watching} 个会话` : ""}${s.direct ? ` · 直连：${s.direct}` : ""}`
    : [U.SURFACE[s.surface] || s.surface, U.shortPath(s.cwd, node && node.home)].filter(Boolean).join(" · ");
  return {
    k: s.key, key: s.key, status: s.status, agent: s.agent, agentLabel: U.AGENT[s.agent] || s.agent,
    title: s.title, ago: U.ago(s.updated), sub,
    nodeLabel: multi() && !isBrain(s) ? s.nodeLabel || s.node : "",
    offline: s.nodeOnline === false,
    reply: (s.lastReply || s.lastUser || "").slice(0, 160),
    pend: (s.pending || []).length, hub: Boolean(s.drv),
  };
}

Page({
  data: {
    rows: [], more: 0, loaded: false, connected: false,
    stats: { waiting: 0, busy: 0, idle: 0, failed: 0 },
    query: "", scope: "active", agent: "", node: wx.getStorageSync("center.nodeFilter") || "",
    agents: [{ id: "", label: "所有 Agent" }, { id: "claude", label: "Claude" }, { id: "codex", label: "Codex" }, { id: "agy", label: "Antigravity" }],
    nodes: [],
  },

  onLoad() {
    if (!api.loggedIn()) { wx.reLaunch({ url: "/pages/login/login" }); return; }
    this.offs = [
      live.on("sessions", () => this.render()),
      live.on("conn", (v) => this.setData({ connected: v })),
      live.on("nodes", () => this.renderNodes()),
    ];
    live.start();
    this.setData({ connected: store.connected });
    this.renderNodes();
    this.render();
  },

  onShow() {
    this.render();
    this.clock = setInterval(() => this.render(), 30000);    // keep "x 分钟前" fresh
  },
  onHide() { clearInterval(this.clock); },
  onUnload() {
    clearInterval(this.clock);
    (this.offs || []).forEach((off) => off());
  },

  async onPullDownRefresh() {
    live.pause();
    live.start();
    setTimeout(() => wx.stopPullDownRefresh(), 600);
  },

  render() {
    if (this.queued) return;
    this.queued = true;
    setTimeout(() => {
      this.queued = false;
      const f = { node: this.data.node, agent: this.data.agent, scope: this.data.scope, query: this.data.query };
      const all = [...store.sessions.values()];
      const items = all.filter((s) => visible(s, f))
        .sort((a, b) => (isBrain(b) - isBrain(a)) || (U.ORDER[a.status] - U.ORDER[b.status]) || (b.updated - a.updated));
      const shown = items.slice(0, 150);
      const rows = [];
      let group = "";
      for (const s of shown) {
        const g = groupOf(s);
        if (g !== group) { rows.push({ k: "g:" + g, group: g }); group = g; }
        rows.push(card(s));
      }
      const stats = { busy: 0, waiting: 0, idle: 0, failed: 0 };
      for (const s of all) if (s.status in stats) stats[s.status]++;
      this.setData({ rows, more: items.length - shown.length, stats, loaded: store.connected || all.length > 0 });
      wx.setNavigationBarTitle({ title: (stats.waiting ? `(${stats.waiting} 等待) ` : stats.busy ? `(${stats.busy} 运行) ` : "") + "AI 中控台" });
    }, 120);
  },

  renderNodes() {
    const nodes = (store.config && store.config.multi && store.config.nodes) || [];
    let node = this.data.node;
    if (node && !nodes.some((n) => n.id === node)) node = "";
    this.setData({ nodes: nodes.map((n) => ({ id: n.id, label: n.label, online: n.online })), node });
  },

  onSearch(e) { this.setData({ query: e.detail.value.trim() }); this.render(); },
  setScope(e) { this.setData({ scope: e.currentTarget.dataset.scope }); this.render(); },
  setAgent(e) { this.setData({ agent: e.currentTarget.dataset.agent }); this.render(); },
  setNode(e) {
    const node = e.currentTarget.dataset.node;
    wx.setStorageSync("center.nodeFilter", node);
    this.setData({ node });
    this.render();
  },

  open(e) {
    wx.navigateTo({ url: "/pages/session/session?key=" + encodeURIComponent(e.currentTarget.dataset.key) });
  },

  newTask() {
    wx.navigateTo({ url: "/pages/task/task" });
  },

  more() {
    const alertsOn = wx.getStorageSync("center.alerts") !== "off";
    const items = [alertsOn ? "关闭震动提醒" : "开启震动提醒", "复制网关地址", "退出登录"];
    wx.showActionSheet({
      itemList: items,
      success: ({ tapIndex }) => {
        if (tapIndex === 0) {
          wx.setStorageSync("center.alerts", alertsOn ? "off" : "on");
          U.toast(alertsOn ? "已关闭：需要确认或完成时不再震动" : "已开启：会话需要确认、失败或完成时震动提示");
        } else if (tapIndex === 1) {
          wx.setClipboardData({ data: api.server() });
        } else if (tapIndex === 2) {
          wx.showModal({
            title: "退出登录", content: `退出 ${api.server()}？`,
            success: (r) => { if (r.confirm) api.logout(); },
          });
        }
      },
    });
  },
});
