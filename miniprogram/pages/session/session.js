const api = require("../../utils/api");
const live = require("../../utils/live");
const U = require("../../utils/util");

const { store } = live;
const isBrain = (s) => s && s.agent === "brain";
const multi = () => Boolean(store.config && store.config.multi);
const MODE_IDS = Object.keys(U.MODES);
const SHOW = 300;          // messages rendered at first; older ones on request
const CHUNK = 40;          // items per setData, to stay well under its size limit

function firstLine(t) {
  return String(t || "").split("\n")[0].slice(0, 160);
}

function usageChips(s) {
  const u = s.usage || {}, d = s.drv, out = [];
  const model = (d && d.model) || u.model;
  if (model) out.push({ label: "模型", value: model });
  const effort = (d && d.effort) || u.effort;
  if (effort) out.push({ label: "强度", value: effort });
  if (u.context) {
    const pct = u.window ? Math.min(100, (u.context / u.window) * 100) : 0;
    out.push({ label: "上下文", value: U.tok(u.context) + (u.window ? ` / ${U.tok(u.window)} · ${pct.toFixed(0)}%` : ""),
               level: pct > 85 ? "hot" : pct > 65 ? "warn" : "" });
  }
  if (u.input) out.push({ label: "输入", value: U.tok(u.input) + (u.cached ? `（缓存 ${U.tok(u.cached)}）` : "") });
  if (u.output) out.push({ label: "输出", value: U.tok(u.output) });
  if (u.cost) out.push({ label: "费用", value: "$" + Number(u.cost).toFixed(4) });
  if (u.turns) out.push({ label: "轮次", value: String(u.turns) });
  return out;
}

function resumeCommand(s) {
  const cd = s.cwd ? `cd ${JSON.stringify(s.cwd)} && ` : "";
  if (s.agent === "claude") return `${cd}claude --resume ${s.id}`;
  if (s.agent === "codex") return `${cd}codex resume ${s.id}`;
  return `${cd}agy --conversation ${s.id}`;
}

function readB64(path) {
  return new Promise((resolve, reject) => {
    wx.getFileSystemManager().readFile({ filePath: path, encoding: "base64", success: (r) => resolve(r.data), fail: (e) => reject(new Error(e.errMsg)) });
  });
}

Page({
  data: {
    agent: "", agentLabel: "", title: "", status: "idle", statusLabel: "", meta: "", direct: false, usage: [],
    items: [], stream: "", typing: false, loading: "", hiddenCount: 0, scrollTop: 0, showTools: true,
    pending: [],
    brain: false, text: "", placeholder: "", note: "", sendLabel: "发送", sendDisabled: false, showInterrupt: false,
    slash: [], atts: [],
    models: { list: [], labels: [], index: 0 }, efforts: { list: [], labels: [], index: 0 }, modes: { list: [], labels: [], index: 3 },
  },

  onLoad(q) {
    try { this.key = decodeURIComponent(q.key || ""); } catch (e) { this.key = q.key || ""; }
    this.ticket = 0;
    this.limit = SHOW;
    this.atts = [];
    this.draft = {};          // session key -> {model, effort, mode} chosen before the agent is connected
    this.pextra = {};         // permission id -> {others: {qi: text}, text}
    this.stick = true;
    this.viewH = 500;
    this.setData({ showTools: wx.getStorageSync("center.showTools") !== "off" });
    this.offs = [
      live.on("upsert", (list) => {
        for (const s of list) {
          if (s.key !== this.key) continue;
          if (this.gen !== -1 && s.gen !== this.gen) { this.load(); return; }
          this.renderHead();
        }
      }),
      live.on("msgs", (d) => {
        if (d.key !== this.key || this.gen === -1) return;
        if (d.gen !== this.gen) { this.load(); return; }
        this.append(d.msgs || []);
      }),
      live.on("stream", (d) => {
        if (d.key !== this.key || this.gen === -1) return;
        if (d.delta) this.streamAppend(d.delta);
        if (d.end) this.streamEnd();
      }),
      live.on("redirect", (d) => { if (d.from === this.key) setTimeout(() => this.switchTo(d.to), 50); }),
      live.on("snapshot", () => this.load()),        // reconnected: catch up on what we missed
      live.on("nodes", () => this.renderHead()),
    ];
    live.start();
    this.load();
  },

  onReady() {
    wx.createSelectorQuery().in(this).select("#transcript").boundingClientRect((r) => { if (r) this.viewH = r.height; }).exec();
  },

  onUnload() {
    (this.offs || []).forEach((off) => off());
    clearTimeout(this.streamTimer);
    clearTimeout(this.streamClear);
  },

  // ---------------------------------------------------------------- loading
  async load() {
    const key = this.key, ticket = ++this.ticket;
    this.gen = -1;
    this.lastSeq = -1;
    this.items = [];
    this.raw = {};
    this.nid = 0;
    this.pendingSig = "";
    this.pendingCount = undefined;
    this.pickerSig = "";
    this.clearStream();
    const s0 = store.sessions.get(key);
    this.setData({
      items: [], hiddenCount: 0,
      loading: s0 && s0.agent === "agy" && !s0.drv && s0.count === 0 ? "正在从 Antigravity 读取这段对话…" : "加载中…",
    });
    this.renderHead();
    try {
      const data = await api.call("/api/session?" + api.query({ key }));
      if (ticket !== this.ticket) return;
      store.sessions.set(key, data.session);
      this.gen = data.session.gen;
      const msgs = data.messages || [];
      const hidden = Math.max(0, msgs.length - this.limit);
      if (hidden) this.lastSeq = msgs[hidden - 1].seq;
      this.setData({ loading: "", hiddenCount: hidden });
      this.stick = true;
      this.append(msgs.slice(hidden));
      if (data.stream) this.streamAppend(data.stream);
      this.renderHead();
    } catch (e) {
      if (ticket !== this.ticket) return;
      this.setData({ loading: "" });
      U.toast(e.message, true);
    }
  },

  showOlder() {
    this.limit += SHOW;
    this.load();
  },

  switchTo(key) {
    if (!key || key === this.key) return;
    this.key = key;
    this.atts = [];
    this.limit = SHOW;
    this.renderAtts();
    this.load();
  },

  // ---------------------------------------------------------------- transcript
  build(m) {
    const id = "m" + this.nid++;
    this.raw[id] = m.text;
    const role = m.role;
    const s = store.sessions.get(this.key);
    const where = m.doc ? { docNode: m.doc.node || "", docBase: U.MD.dirname(m.doc.path || "") }
      : { docNode: (s && !isBrain(s) && s.node) || "", docBase: (s && !isBrain(s) && s.cwd) || "" };
    if (role === "tool") return Object.assign({ id, t: "tool", name: "⚙ " + (m.name || "tool"), desc: firstLine(m.text), body: U.clip(m.text, 4000), out: "", time: U.clock(m.ts), open: false, done: false, err: false,
      docs: U.docChips(String(m.text || "").split("\n").slice(0, 6).join("\n"), 2) }, where);
    if (role === "result") return { id, t: "tool", name: "↳ 输出", desc: firstLine(m.text), body: U.clip(m.text, 4000), out: "", time: "", open: false, done: true, err: Boolean(m.error) };
    if (role === "system") return { id, t: "sys", text: m.text };
    if (role === "meta") return { id, t: "meta", text: m.text };
    if (role === "error") return { id, t: "err", text: m.text };
    const who = role === "user" ? "你" : (m.who || U.AGENT[s && s.agent] || "AI");
    const docs = [];
    const html = U.md(m.text, { docs });
    return Object.assign({
      id, t: "msg", role: role === "user" ? "user" : "assistant",
      who: `${who}${m.via ? " · " + m.via : ""} · ${U.clock(m.ts)}`,
      html, text: html ? "" : m.text,
      docs: docs.slice(0, 4).map((p) => ({ path: p, name: p.split(/[\\/]/).pop() })),
    }, where);
  },

  append(msgs) {
    const changed = new Set();
    for (const m of msgs) {
      if (m.seq <= this.lastSeq) continue;
      this.lastSeq = m.seq;
      if (m.role === "assistant" && this.streamText) this.clearStream();
      if (m.role === "result") {      // the output of the last tool call still open
        let idx = -1;
        for (let i = this.items.length - 1; i >= 0; i--) if (this.items[i].t === "tool" && !this.items[i].done) { idx = i; break; }
        if (idx >= 0) {
          const it = this.items[idx];
          it.done = true;
          it.err = Boolean(m.error);
          it.out = U.clip(m.text, 4000);
          this.raw[it.id] += "\n\n" + m.text;
          changed.add(idx);
          continue;
        }
      }
      this.items.push(this.build(m));
      changed.add(this.items.length - 1);
    }
    const idx = [...changed].sort((a, b) => a - b);
    if (!idx.length) return;
    const stick = this.stick;
    for (let c = 0; c < idx.length; c += CHUNK) {
      const patch = {};
      for (const i of idx.slice(c, c + CHUNK)) patch[`items[${i}]`] = this.items[i];
      const last = c + CHUNK >= idx.length;
      this.setData(patch, last && stick ? () => this.toBottom() : undefined);
    }
  },

  toBottom() {
    this.stick = true;
    this.setData({ scrollTop: this.data.scrollTop === 1e7 ? 1e7 + 1 : 1e7 });
  },

  onScroll(e) {
    const d = e.detail;
    this.stick = d.scrollHeight - d.scrollTop - this.viewH < 160;
  },

  toggleTool(e) {
    const i = Number(e.currentTarget.dataset.i);
    const it = this.items[i];
    if (!it) return;
    it.open = !it.open;
    this.setData({ [`items[${i}].open`]: it.open });
  },

  // a .md path in a message: open it on the session's computer, relative to its folder
  openDoc(e) {
    const d = e.currentTarget.dataset;
    const path = U.MD.resolve(d.base || "", d.path || "");
    wx.navigateTo({ url: "/pages/doc/doc?" + api.query({ node: d.node || "", path }) });
  },

  copy(e) {
    const text = this.raw[e.currentTarget.dataset.id];
    if (text) wx.setClipboardData({ data: text });
  },

  // text the agent is writing right now
  streamAppend(delta) {
    if (this.streamEnded) { this.streamText = ""; this.streamEnded = false; clearTimeout(this.streamClear); }
    this.streamText = (this.streamText || "") + delta;
    if (this.streamTimer) return;
    this.streamTimer = setTimeout(() => {
      this.streamTimer = null;
      if (!this.streamText) return;
      const stick = this.stick;
      this.setData({ stream: U.md(this.streamText) }, stick ? () => this.toBottom() : undefined);
    }, 150);
  },

  streamEnd() {
    if (!this.streamText) return;
    this.streamEnded = true;
    clearTimeout(this.streamClear);
    this.streamClear = setTimeout(() => this.clearStream(), 2500);   // the finished message arrives meanwhile
  },

  clearStream() {
    clearTimeout(this.streamTimer);
    clearTimeout(this.streamClear);
    this.streamTimer = null;
    this.streamText = "";
    this.streamEnded = false;
    if (this.data.stream) this.setData({ stream: "" });
  },

  // ---------------------------------------------------------------- header and composer state
  renderHead() {
    const s = store.sessions.get(this.key);
    if (!s) return;
    const brain = isBrain(s);
    const node = live.nodeInfo(s.node);
    const offline = s.nodeOnline === false;
    const st = {
      agent: s.agent, agentLabel: U.AGENT[s.agent] || s.agent, title: s.title, status: s.status, statusLabel: U.STATUS[s.status] || s.status,
      usage: usageChips(s), typing: s.status === "busy", brain, direct: Boolean(brain && s.direct),
    };
    if (this.data.title !== s.title) wx.setNavigationBarTitle({ title: s.title || "会话" });

    if (brain) {
      st.meta = s.direct ? `● 直连中：${s.direct}（/退 回到大脑）`
        : `根据你的话给各台电脑的 Agent 派活、跟进并汇报${s.watching ? ` · 正在关注 ${s.watching} 个会话` : ""}`;
      st.note = s.direct ? `直连中：消息直接发给「${s.direct}」，不经过大脑。` : s.status === "busy" ? "大脑正在处理。现在发的消息会排队；要停下点 ■。" : "";
      st.showInterrupt = s.status === "busy";
      st.sendLabel = s.status === "busy" ? "排队" : "发送";
      st.sendDisabled = Boolean(this.sending);
      st.placeholder = "告诉大脑要做什么，/ 看命令";
      st.pending = [];
      this.pendingSig = "";
      this.setData(st);
      return;
    }

    st.meta = [
      multi() ? `🖥 ${s.nodeLabel || s.node}${offline ? "（离线）" : ""}` : "",
      s.cwd ? "📁 " + U.shortPath(s.cwd, node && node.home) : "",
      U.SURFACE[s.surface] || s.surface || "",
      s.drv ? "● 中控已连接" : "",
      "更新于 " + U.ago(s.updated),
    ].filter(Boolean).join("   ");
    const busy = s.status === "busy" || s.status === "waiting";
    const ideBusy = !s.drv && s.live && busy;
    const otherBusy = !s.drv && !s.live && s.agent === "codex" && s.status === "busy";
    let note = "";
    if (offline) note = "这台电脑现在离线（关机、睡眠或断网），等它重新连上网关再发。";
    else if (ideBusy) note = s.status === "waiting" ? "这个会话在 IDE 里等你确认，请到 IDE 里处理。" : "这个会话正在 IDE 里运行，等它停下再发。";
    else if (otherBusy) note = "这个 Codex 会话正在别处运行，等它停下再发。";
    else if (s.live && !s.drv) note = "这个会话也在 IDE 里打开着：从这里发消息会在后台接着写，IDE 面板不会自动刷新。";
    else if (s.drv && s.status === "busy") note = s.agent === "agy" ? "正在运行。现在发送会先打断这一轮再发。" : "正在运行。现在发送是插话：Agent 会在这一轮里接着处理。";
    st.note = note;
    st.showInterrupt = Boolean(s.drv && busy);
    st.sendLabel = s.drv && s.status === "busy" ? (s.agent === "agy" ? "打断并发" : "插话") : "发送";
    st.sendDisabled = Boolean(offline || ideBusy || otherBusy || this.sending || this.atts.some((a) => a.loading));
    st.placeholder = "给这个会话发指令，/ 看命令";
    this.setData(st);
    this.renderPickers(s);
    this.renderPending(s);
  },

  async renderPickers(s) {
    const d = s.drv;
    const draft = this.draft[s.key] || {};
    const opt = await live.options(s.agent, s.node || "");
    if (this.key !== s.key) return;
    const models = d && d.models && d.models.length ? d.models : opt.models || [];
    const efforts = d && d.efforts && d.efforts.length ? d.efforts : opt.efforts || [];
    const model = d ? d.model : draft.model || "";
    const effort = d ? d.effort : draft.effort || "";
    const mode = d ? d.mode : draft.mode || "full";
    const sig = JSON.stringify([s.key, !!d, models, efforts, model, effort, mode]);
    if (sig === this.pickerSig) return;
    this.pickerSig = sig;
    this.setData({
      models: U.choices(models, model, d ? undefined : "默认模型"),
      efforts: U.choices(efforts, effort, d && effort ? undefined : "默认强度"),
      modes: U.choices(MODE_IDS.map((id) => ({ id, label: U.MODES[id] })), mode),
    });
  },

  async onPick(e) {
    const field = e.currentTarget.dataset.field;
    const box = field === "model" ? "models" : field === "effort" ? "efforts" : "modes";
    const index = Number(e.detail.value);
    const value = (this.data[box].list[index] || {}).id || "";
    this.setData({ [box + ".index"]: index });
    const s = store.sessions.get(this.key);
    if (!s) return;
    if (field === "mode") U.toast(U.MODE_HINT[value]);
    if (!s.drv) {
      this.draft[s.key] = Object.assign({}, this.draft[s.key], { [field]: value });
      return;
    }
    try {
      await api.call("/api/settings", { key: s.key, [field]: value });
      U.toast({ model: "已切换模型", effort: "已切换推理强度", mode: "已切换权限模式" }[field] + "：" + (field === "mode" ? U.MODES[value] : value));
    } catch (err) {
      U.toast(err.message, true);
      this.pickerSig = "";
      this.renderHead();
    }
  },

  // ---------------------------------------------------------------- permission prompts
  renderPending(s) {
    const list = s.pending || [];
    const sig = list.map((p) => p.id).join("|") + "@" + s.key;
    if (sig === this.pendingSig) return;
    this.pendingSig = sig;
    this.pextra = {};
    const pending = list.map((p) => {
      const opts = p.options || [];
      return {
        id: String(p.id),
        tag: p.kind === "question" ? "提问" : p.kind === "plan" ? "计划" : "需要确认",
        title: p.title || "", reason: p.reason || "",
        detailHtml: p.detail && p.kind === "plan" ? U.md(p.detail) : "",
        detail: p.detail && p.kind !== "plan" ? U.clip(p.detail, 4000) : "",
        questions: (p.questions || []).map((q, qi) => ({
          qid: String(q.id || qi), header: q.header || "", question: q.question || "", multi: Boolean(q.multi),
          options: (q.options || []).map((o) => ({ label: o.label, desc: o.desc || "", on: false })),
        })),
        feedback: opts.some((o) => o.feedback),
        buttons: (p.kind === "question" ? [{ id: "answer", label: "提交回答", style: "primary" }] : [])
          .concat(opts.map((o) => ({ id: o.id, label: o.label, style: o.style === "primary" || o.style === "danger" ? o.style : "" }))),
        hints: opts.filter((o) => o.hint).map((o) => `${o.label}：${o.hint}`),
        busy: false,
      };
    });
    const stick = this.stick;
    this.setData({ pending }, stick && pending.length ? () => this.toBottom() : undefined);
    if (this.pendingCount !== undefined && pending.length > this.pendingCount) wx.vibrateShort({ type: "medium" });
    this.pendingCount = pending.length;
  },

  pickOption(e) {
    const { pi, qi, oi } = e.currentTarget.dataset;
    const q = this.data.pending[pi].questions[qi];
    const options = q.options.map((o, i) => (i === oi ? Object.assign({}, o, { on: !o.on }) : q.multi ? o : Object.assign({}, o, { on: false })));
    this.setData({ [`pending[${pi}].questions[${qi}].options`]: options });
  },

  extra(pi) {
    const id = this.data.pending[pi].id;
    return (this.pextra[id] = this.pextra[id] || { others: {}, text: "" });
  },
  onOther(e) { this.extra(e.currentTarget.dataset.pi).others[e.currentTarget.dataset.qi] = e.detail.value; },
  onFeedback(e) { this.extra(e.currentTarget.dataset.pi).text = e.detail.value; },

  async respond(e) {
    const { pi, opt } = e.currentTarget.dataset;
    const card = this.data.pending[pi];
    const s = store.sessions.get(this.key);
    const p = s && (s.pending || []).find((x) => String(x.id) === card.id);
    if (!p || card.busy) return;
    const ex = this.extra(pi);
    const body = { key: s.key, id: p.id, option: opt, text: ex.text || "" };
    if (p.kind === "question" && opt === "answer") {
      const answers = {};
      for (let qi = 0; qi < card.questions.length; qi++) {
        const meta = p.questions[qi];
        const picked = card.questions[qi].options.filter((o) => o.on).map((o) => o.label);
        const other = (ex.others[qi] || "").trim();
        if (other) picked.push(other);
        if (!picked.length) return U.toast(`请回答：${meta.question}`, true);
        answers[meta.id] = picked;
      }
      body.answers = answers;
    }
    this.setData({ [`pending[${pi}].busy`]: true });
    try {
      await api.call("/api/respond", body);
    } catch (err) {
      U.toast(err.message, true);
      if (this.data.pending[pi] && this.data.pending[pi].id === card.id) this.setData({ [`pending[${pi}].busy`]: false });
    }
  },

  // ---------------------------------------------------------------- slash commands
  slashItems() {
    const s = store.sessions.get(this.key);
    if (!s) return [];
    if (isBrain(s)) return U.BRAIN_COMMANDS.map((c) => Object.assign({}, c, { src: "大脑" }));
    const hub = ((store.config && store.config.hubCommands) || []).map((c) => Object.assign({}, c, { src: "中控" }));
    const own = s.agent === "codex" ? [] : ((s.drv && s.drv.commands) || store.cmdCache[s.agent] || []).map((c) => Object.assign({}, c, { src: U.AGENT[s.agent] }));
    const seen = new Set();
    return hub.concat(own).filter((c) => c.name && !seen.has(c.name) && seen.add(c.name))
      .map((c) => ({ name: c.name, hint: c.hint || "", desc: c.desc || "", src: c.src }));
  },

  onInput(e) {
    const text = e.detail.value;
    const m = text.match(/^\/(\S*)$/);
    const slash = m ? this.slashItems().filter((c) => c.name.toLowerCase().indexOf(m[1].toLowerCase()) === 0).slice(0, 30) : [];
    this.setData({ text, slash });
  },

  pickSlash(e) {
    const { name, hint } = e.currentTarget.dataset;
    this.setData({ text: "/" + name + (hint ? " " : ""), slash: [] });
  },

  // ---------------------------------------------------------------- attachments
  attach() {
    const s = store.sessions.get(this.key);
    if (!s) return;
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
          count: 9, mediaType: ["image"], sourceType: [tapIndex === 0 ? "album" : "camera"], sizeType: ["original", "compressed"],
          success: (r) => this.addFiles(r.tempFiles.map((f) => {
            const m = f.tempFilePath.match(/\.(\w+)$/);
            const ext = m ? m[1] : "jpg";
            return { path: f.tempFilePath, size: f.size, name: `图片-${Date.now().toString(36)}.${ext}`, image: true };
          })),
        });
      },
    });
  },

  async addFiles(files) {
    const s = store.sessions.get(this.key);
    if (!s) return;
    const key = this.key;
    for (const f of files) {
      if (f.size > U.MAX_UPLOAD) { U.toast(`${f.name} 太大（上限 25 MB）`, true); continue; }
      const item = { uid: "a" + Date.now() + Math.random(), id: null, name: f.name, path: f.path, image: f.image, loading: true };
      this.atts.push(item);
      this.renderAtts();
      try {
        const data = await readB64(f.path);
        const res = await api.call("/api/upload", { node: s.node || "", name: f.name, mime: "", data });
        item.id = res.id;
      } catch (e) {
        U.toast(e.message, true);
        this.atts = this.atts.filter((a) => a !== item);
      }
      item.loading = false;
      if (this.key === key) this.renderAtts();
    }
  },

  removeAtt(e) {
    this.atts.splice(Number(e.currentTarget.dataset.i), 1);
    this.renderAtts();
  },

  renderAtts() {
    this.setData({ atts: this.atts.map((a) => ({ uid: a.uid, name: a.name, path: a.path, image: a.image, loading: a.loading })) });
    this.renderHead();
  },

  // ---------------------------------------------------------------- actions
  async send() {
    const s = store.sessions.get(this.key);
    const text = this.data.text.trim();
    if (!s || (!text && !this.atts.length) || this.sending || this.data.sendDisabled) return;
    if (this.atts.some((a) => a.loading)) return U.toast("附件还在上传", true);
    if (isBrain(s) && this.atts.length) return U.toast("大脑暂不支持附件，请直接发给具体的会话", true);
    const pick = (box) => (this.data[box].list[this.data[box].index] || {}).id || "";
    this.sending = true;
    this.renderHead();
    try {
      const res = await api.call("/api/send", {
        key: s.key, prompt: text, attachments: this.atts.map((a) => a.id),
        model: pick("models"), effort: pick("efforts"), mode: pick("modes") || "full",
      });
      this.atts = [];
      this.setData({ text: "", slash: [] });
      this.renderAtts();
      this.toBottom();
      if (res.redirect && res.key) { U.toast("已开新会话"); setTimeout(() => this.switchTo(res.key), 100); }
    } catch (e) {
      U.toast(e.message, true);
    } finally {
      this.sending = false;
      this.renderHead();
    }
  },

  async interrupt() {
    try { await api.call("/api/interrupt", { key: this.key }); U.toast("已打断"); } catch (e) { U.toast(e.message, true); }
  },

  more() {
    const s = store.sessions.get(this.key);
    if (!s) return;
    const acts = [[this.data.showTools ? "隐藏工具调用" : "显示工具调用", () => {
      const v = !this.data.showTools;
      wx.setStorageSync("center.showTools", v ? "on" : "off");
      this.setData({ showTools: v });
    }]];
    if (!isBrain(s)) {
      acts.push(["在这个目录下发新任务", () => wx.navigateTo({ url: "/pages/task/task?" + api.query({ node: s.node || "", cwd: s.cwd || "" }) })]);
      acts.push(["复制续接命令", () => wx.setClipboardData({ data: resumeCommand(s) })]);
      if (s.drv && s.status !== "busy" && s.status !== "waiting") {
        acts.push(["断开中控进程", async () => {
          try { await api.call("/api/close", { key: s.key }); U.toast("已断开，下次发消息会自动重连"); } catch (e) { U.toast(e.message, true); }
        }]);
      }
    }
    acts.push(["看文档（Markdown）", () => wx.navigateTo({ url: "/pages/doc/doc?" + api.query({
      node: isBrain(s) ? "" : s.node || "", path: "", base: isBrain(s) ? "" : s.cwd || "" }) })]);
    acts.push(["刷新", () => this.load()]);
    wx.showActionSheet({ itemList: acts.map((a) => a[0]), success: ({ tapIndex }) => acts[tapIndex][1]() });
  },
});
