"use strict";

const TOKEN = window.CENTER_TOKEN;
const $ = (s) => document.querySelector(s);
const STATUS = { waiting: "等待确认", busy: "运行中", failed: "失败", idle: "在线空闲", done: "已结束" };
const AGENT = { claude: "Claude", codex: "Codex", agy: "Antigravity", brain: "大脑" };
const BRAIN_COMMANDS = [
  { name: "进", hint: "关键词", desc: "直连某个会话（序号、标题片段、电脑名都行）" },
  { name: "退", hint: "", desc: "退出直连，回到大脑" },
  { name: "会话", hint: "", desc: "列出最近的会话" },
  { name: "历史", hint: "", desc: "直连时：再看最近 10 轮" },
  { name: "允许", hint: "[序号]", desc: "直连时：允许它的权限请求" },
  { name: "拒绝", hint: "[序号] [理由]", desc: "直连时：拒绝它的权限请求" },
  { name: "停", hint: "", desc: "打断（直连时打断那个 Agent）" },
  { name: "看", hint: "路径", desc: "显示一个 Markdown 文档（直连时相对路径按会话目录算）" },
  { name: "状态", hint: "", desc: "现在是大脑还是直连" },
  { name: "清空", hint: "", desc: "清空大脑的对话和关注列表" },
  { name: "帮助", hint: "", desc: "命令说明" },
];
const isBrain = (s) => s?.agent === "brain";
const SURFACE = {
  "claude-vscode": "VS Code", cli: "终端", "sdk-cli": "命令行", "sdk-ts": "SDK", "sdk-py": "SDK",
  codex_vscode: "VS Code", codex_exec: "exec", codex_cli_rs: "终端", hub: "中控", "agent-center": "中控", vscode: "VS Code", agy: "Antigravity",
};
const ORDER = { waiting: 0, failed: 1, busy: 2, idle: 3, done: 4 };
const MODES = { readonly: "只读", ask: "需确认", auto: "自动编辑", full: "完全放行" };
const MODE_HINT = {
  readonly: "只读：只分析、不改文件；需要越权时会在这里问你。",
  ask: "需确认：改文件、跑命令之前会在中控台弹出确认，由你允许或拒绝。",
  auto: "自动编辑：改工作目录里的文件不用问，其他操作（比如执行命令）仍会来问你。",
  full: "完全放行：中控台自动允许所有操作。只在信任的任务和目录上用。",
};
const MAX_UPLOAD = 25 * 1024 * 1024;

const state = {
  sessions: new Map(),
  selected: null,
  gen: -1,
  lastSeq: -1,
  scope: "active",
  agent: "",
  node: localStorage.getItem("center.nodeFilter") || "",
  query: "",
  config: null,
  options: {},          // agent -> {models, efforts}
  cmdCache: {},         // agent -> slash commands seen from a live session
  draft: {},            // session key -> {model, effort, mode} chosen before a driver exists
  notify: localStorage.getItem("center.notify") === "1",
  prevStatus: new Map(),
  prevPending: new Map(),
  replyAtts: [],
  taskAtts: [],
  pickerSig: "",
  pendingSig: "",
  slashIndex: 0,
  sending: false,
};

// ------------------------------------------------------------------ api
async function api(path, body) {
  const opts = { headers: { "X-Center-Token": TOKEN } };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401 && state.config?.multi) { location.reload(); throw new Error("登录已过期"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function options(agent, node = "") {
  const k = node + "|" + agent;
  if (!state.options[k]) {
    const q = "/api/options?agent=" + agent + (node ? "&node=" + encodeURIComponent(node) : "");
    state.options[k] = await api(q).catch(() => ({ models: [], efforts: [] }));
  }
  return state.options[k];
}

// ------------------------------------------------------------------ machines
const multi = () => Boolean(state.config?.multi);
const nodeInfo = (id) => (state.config?.nodes || []).find((n) => n.id === (id || "")) || null;
const offline = (s) => s?.nodeOnline === false;

function renderNodeChips() {
  const el = $("#nodeChips");
  const nodes = state.config?.nodes || [];
  el.hidden = !multi();
  if (!multi()) return;
  if (state.node && !nodes.some((n) => n.id === state.node)) state.node = "";
  el.innerHTML = `<button data-node="" class="${state.node ? "" : "on"}">所有电脑</button>` + nodes.map((n) =>
    `<button data-node="${esc(n.id)}" class="${state.node === n.id ? "on" : ""}${n.online ? "" : " off"}" title="${n.online ? "在线" : "离线"}">` +
    `<span class="dot ${n.online ? "idle" : "done"}"></span>${esc(n.label)}</button>`).join("");
}

function toast(text, err = false) {
  const el = $("#toast");
  el.textContent = text;
  el.className = "toast" + (err ? " err" : "");
  el.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (el.hidden = true), err ? 6000 : 2600);
}

// ------------------------------------------------------------------ helpers
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function ago(ms) {
  if (!ms) return "";
  const s = (Date.now() - ms) / 1000;
  if (s < 45) return "刚刚";
  if (s < 3600) return Math.round(s / 60) + " 分钟前";
  if (s < 86400) return Math.round(s / 3600) + " 小时前";
  if (s < 86400 * 30) return Math.round(s / 86400) + " 天前";
  return new Date(ms).toLocaleDateString();
}

function clock(ms) {
  if (!ms) return "";
  const d = new Date(ms);
  const same = d.toDateString() === new Date().toDateString();
  return same ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
              : d.toLocaleString([], { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function tok(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1000) return (n / 1000).toFixed(1) + "k";
  return String(n);
}

function shortPath(p, node) {
  if (!p) return "";
  const home = nodeInfo(node)?.home;
  if (home && p.startsWith(home)) p = "~" + p.slice(home.length);
  return p;
}

// Markdown → HTML: web/md.js (shared with the mini program). Input is escaped there, so nothing from a
// transcript or a document becomes markup.
const md = (text, opts) => MD.render(text, opts);

function fillSelect(sel, items, value, emptyLabel) {
  const opts = [];
  if (emptyLabel !== undefined) opts.push(["", emptyLabel]);
  for (const it of items) opts.push(typeof it === "string" ? [it, it] : [it.id, it.label || it.id]);
  if (value && !opts.some(([v]) => v === value)) opts.push([value, value]);
  sel.innerHTML = opts.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join("");
  sel.value = value || "";
}

// ------------------------------------------------------------------ list
function visible(s) {
  if (isBrain(s)) return true;
  if (state.node && s.node !== state.node) return false;
  if (state.agent && s.agent !== state.agent) return false;
  if (state.scope === "active") {
    const recent = Date.now() - s.updated < 24 * 3600 * 1000;
    if (!(s.live || s.drv || s.status !== "done" || recent)) return false;
  }
  if (state.query) {
    const q = state.query.toLowerCase();
    const hay = `${s.title} ${s.name} ${s.cwd} ${s.lastUser} ${s.lastReply} ${s.id}`.toLowerCase();
    if (!hay.includes(q)) return false;
  }
  return true;
}

// Sessions are shown by project: one folder per (computer, working directory). Sessions started in the
// home directory (or with no directory) are loose chats and go under 最近.
const PROJECT_ROWS = 5;      // sessions shown per project before 展开显示
const PROJECT_LIMIT = 8;     // projects shown before 更多项目
const LOOSE_ROWS = 15;
// temp folders and hidden folders (~/.cache/…) hold throwaway runs, not projects
const TEMP_DIR = /^\/(tmp|var\/tmp|private\/tmp)(\/|$)|[\\/]AppData[\\/]Local[\\/]Temp([\\/]|$)|[\\/]\.[^\\/]+/i;
const trimSlash = (p) => (p || "").replace(/[\\/]+$/, "");
const baseName = (p) => trimSlash(p).split(/[\\/]/).pop() || p;

function projectOf(s) {
  const cwd = trimSlash(s.cwd);
  const home = trimSlash(nodeInfo(s.node)?.home);
  if (!cwd || cwd === home || cwd === "~" || /^([A-Za-z]:)?$/.test(cwd) || TEMP_DIR.test(cwd)) return null;
  return `${s.node || ""}|${cwd}`;
}

function nodeTag(s) {
  return multi() ? `<span class="node${offline(s) ? " off" : ""}" title="${offline(s) ? "这台电脑离线" : "所在电脑"}">${esc(s.nodeLabel || s.node)}</span>` : "";
}

function bigCard(s) {
  const sub = isBrain(s) ? `派活 · 跟进 · 汇报${s.watching ? ` · 关注 ${s.watching} 个会话` : ""}`
    : [SURFACE[s.surface] || s.surface, shortPath(s.cwd, s.node)].filter(Boolean).join(" · ");
  const reply = s.lastReply || s.lastUser;
  const pend = s.pending?.length ? `<span class="pend" title="待确认">${s.pending.length}</span>` : "";
  const hub = s.drv ? `<span class="hub" title="中控台正在连接这个会话">中控</span>` : "";
  return `<div class="card${s.key === state.selected ? " sel" : ""}${offline(s) ? " offline" : ""}" data-key="${esc(s.key)}">
    <div class="card-top"><span class="dot ${s.status}" title="${STATUS[s.status]}"></span>
      <span class="badge ${s.agent}">${AGENT[s.agent] || s.agent}</span>
      <span class="card-title">${esc(s.title)}</span>${pend}${hub}<span class="card-time">${ago(s.updated)}</span></div>
    <div class="card-sub">${isBrain(s) ? "" : nodeTag(s)}${esc(sub)}</div>
    ${reply ? `<div class="card-reply">${esc(reply)}</div>` : ""}</div>`;
}

function rowItem(s, withNode) {
  const pend = s.pending?.length ? `<span class="pend" title="待确认">${s.pending.length}</span>` : "";
  const tip = [s.title, s.lastReply || s.lastUser].filter(Boolean).join("\n\n").slice(0, 400);
  return `<div class="card mini${s.key === state.selected ? " sel" : ""}${offline(s) ? " offline" : ""}" data-key="${esc(s.key)}" title="${esc(tip)}">
    <span class="dot ${s.status}" title="${STATUS[s.status]}"></span>
    <span class="card-title">${esc(s.title)}</span>${pend}${withNode ? nodeTag(s) : ""}
    <span class="badge mini ${s.agent}">${AGENT[s.agent] || s.agent}</span>
    <span class="card-time">${ago(s.updated)}</span></div>`;
}

function moreRow(key, hidden, open) {
  if (!hidden && !open) return "";
  return `<div class="more" data-more="${esc(key)}">${open ? "收起" : `展开显示（还有 ${hidden} 个）`}</div>`;
}

const collapsed = new Set(JSON.parse(localStorage.getItem("center.collapsed") || "[]"));
const expanded = new Set();

let listQueued = false;
function renderList() {
  if (listQueued) return;
  listQueued = true;
  requestAnimationFrame(() => {
    listQueued = false;
    const items = [...state.sessions.values()].filter(visible).sort((a, b) => b.updated - a.updated);
    const searching = Boolean(state.query);
    let html = "";

    const brain = items.filter(isBrain);
    const urgent = items.filter((s) => !isBrain(s) && (s.status === "waiting" || s.status === "failed"))
      .sort((a, b) => ORDER[a.status] - ORDER[b.status] || b.updated - a.updated);
    html += brain.map(bigCard).join("");
    if (urgent.length) html += `<div class="group-title">需要你处理</div>` + urgent.map(bigCard).join("");

    const projects = new Map();
    const loose = [];
    for (const s of items) {
      if (isBrain(s)) continue;
      const k = projectOf(s);
      if (!k) { loose.push(s); continue; }
      if (!projects.has(k)) projects.set(k, []);
      projects.get(k).push(s);
    }

    if (projects.size) {
      html += `<div class="group-title">项目 <span class="count">${projects.size}</span></div>`;
      // the same folder name in two places: add the parent folder to tell them apart
      const names = {};
      for (const k of projects.keys()) { const n = baseName(k.split("|").slice(1).join("|")); names[n] = (names[n] || 0) + 1; }
      const allProjects = expanded.has("~projects") || searching;
      let n = 0;
      for (const [k, list] of projects) {      // insertion order = most recent activity first
        if (!allProjects && n++ >= PROJECT_LIMIT) break;
        const s0 = list[0];
        const name = baseName(s0.cwd);
        const parent = names[name] > 1 ? baseName(trimSlash(s0.cwd).slice(0, -name.length)) : "";
        const closed = collapsed.has(k) && !searching;
        const open = expanded.has(k) || searching;
        const busy = list.some((s) => s.status === "busy");
        const shown = closed ? [] : open ? list : list.slice(0, PROJECT_ROWS);
        html += `<div class="proj${closed ? " closed" : ""}" data-proj="${esc(k)}" title="${esc(shortPath(s0.cwd, s0.node))}">
          <span class="chev">${closed ? "▸" : "▾"}</span><span class="folder">${closed ? "📁" : "📂"}</span>
          <span class="proj-name">${esc(name)}</span>${parent ? `<span class="proj-parent">${esc(parent)}</span>` : ""}${nodeTag(s0)}
          ${busy ? `<span class="dot busy" title="有会话在运行"></span>` : ""}
          <span class="proj-count">${list.length}</span>
          <button class="proj-new" data-new="${esc(k)}" title="在这个目录下发新任务">＋</button></div>`;
        if (closed) continue;
        html += `<div class="proj-items">` + shown.map((s) => rowItem(s, false)).join("")
          + (searching ? "" : moreRow(k, list.length - shown.length, expanded.has(k))) + `</div>`;
      }
      if (!searching && projects.size > PROJECT_LIMIT) {
        html += `<div class="more proj-more" data-more="~projects">${allProjects ? "收起项目" : `更多项目（还有 ${projects.size - PROJECT_LIMIT} 个）`}</div>`;
      }
    }

    if (loose.length) {
      const open = expanded.has("~loose") || searching;
      const shown = open ? loose : loose.slice(0, LOOSE_ROWS);
      html += `<div class="group-title">最近</div>` + shown.map((s) => rowItem(s, true)).join("")
        + (searching ? "" : moreRow("~loose", loose.length - shown.length, expanded.has("~loose")));
    }
    if (!items.length) html = `<div class="group-title">没有符合条件的会话</div>`;
    $("#list").innerHTML = html;
    renderStats();
  });
}

function renderStats() {
  const c = { busy: 0, waiting: 0, idle: 0, failed: 0 };
  for (const s of state.sessions.values()) if (s.status in c) c[s.status]++;
  $("#stats").innerHTML =
    `<span class="stat${c.waiting ? " hot" : ""}"><span class="dot waiting"></span>等待确认 <b>${c.waiting}</b></span>` +
    `<span class="stat"><span class="dot busy"></span>运行中 <b>${c.busy}</b></span>` +
    `<span class="stat"><span class="dot idle"></span>在线空闲 <b>${c.idle}</b></span>` +
    (c.failed ? `<span class="stat"><span class="dot failed"></span>失败 <b>${c.failed}</b></span>` : "");
  document.title = (c.waiting ? `(${c.waiting} 等待) ` : c.busy ? `(${c.busy} 运行) ` : "") + "AI 中控台";
}

// ------------------------------------------------------------------ detail
async function select(key) {
  if (state.selected !== key) { state.replyAtts = []; renderAtts("#replyAtts", state.replyAtts); }
  state.selected = key;
  state.gen = -1;
  state.lastSeq = -1;
  document.querySelector(".layout").classList.remove("list-mode");
  state.pickerSig = "";
  state.pendingSig = "";
  renderList();
  $("#emptyState").hidden = true;
  $("#sessionView").hidden = false;
  const s0 = state.sessions.get(key);
  $("#transcript").innerHTML = s0?.agent === "agy" && !s0.drv && s0.count === 0
    ? `<div class="msg system">— 正在从 Antigravity 读取这段对话… —</div>` : "";
  renderHead();
  try {
    const data = await api("/api/session?key=" + encodeURIComponent(key));
    if (state.selected !== key) return;
    state.sessions.set(key, data.session);
    state.gen = data.session.gen;
    $("#transcript").innerHTML = "";
    appendMessages(data.messages, true);
    if (data.stream) streamAppend(data.stream);
    renderHead();
    renderList();
  } catch (e) {
    toast(e.message, true);
  }
}

function renderUsage(s) {
  const u = s.usage || {};
  const d = s.drv;
  const chips = [];
  const model = d?.model || u.model;
  if (model) chips.push(`模型 <b>${esc(model)}</b>`);
  const effort = d?.effort || u.effort;
  if (effort) chips.push(`强度 <b>${esc(effort)}</b>`);
  if (u.context) {
    let bar = "";
    if (u.window) {
      const pct = Math.min(100, (u.context / u.window) * 100);
      bar = `<span class="u-bar${pct > 85 ? " hot" : pct > 65 ? " warn" : ""}" title="${pct.toFixed(0)}%"><i style="width:${pct}%"></i></span>`;
    }
    chips.push(`上下文 ${bar}<b>${tok(u.context)}</b>${u.window ? " / " + tok(u.window) : ""}`);
  }
  if (u.input) chips.push(`输入 <b>${tok(u.input)}</b>${u.cached ? `（缓存 ${tok(u.cached)}）` : ""}`);
  if (u.output) chips.push(`输出 <b>${tok(u.output)}</b>`);
  if (u.cost) chips.push(`费用 <b>$${Number(u.cost).toFixed(4)}</b>`);
  if (u.turns) chips.push(`轮次 <b>${u.turns}</b>`);
  $("#sUsage").innerHTML = chips.map((c) => `<span class="u-chip">${c}</span>`).join("");
}

function renderHead() {
  const s = state.sessions.get(state.selected);
  if (!s) return;
  $("#sAgent").className = "badge " + s.agent;
  $("#sAgent").textContent = AGENT[s.agent] || s.agent;
  $("#sTitle").textContent = s.title;
  $("#sStatus").className = "status " + s.status;
  $("#sStatus").innerHTML = `<span class="dot ${s.status}"></span>${STATUS[s.status]}`;
  const meta = [];
  if (multi()) meta.push(`🖥 ${esc(s.nodeLabel || s.node)}${offline(s) ? `<span style="color:var(--failed)">（离线）</span>` : ""}`);
  if (s.cwd) meta.push(`📁 ${esc(shortPath(s.cwd, s.node))}`);
  if (s.surface) meta.push(`来源：${esc(SURFACE[s.surface] || s.surface)}`);
  if (s.drv) meta.push(`<span style="color:var(--busy)">● 中控已连接</span>`);
  if (s.name) meta.push(`名称：${esc(s.name)}`);
  if (s.pid) meta.push(`PID ${s.pid}`);
  meta.push(`<code>${esc(s.id)}</code>`);
  meta.push(`更新于 ${ago(s.updated)}`);
  $("#sMeta").innerHTML = meta.map((m) => `<span>${m}</span>`).join("");
  renderUsage(s);
  const brain = isBrain(s);
  for (const id of ["#replyModel", "#replyEffort", "#replyMode", "#attachBtn", "#copyCmd"]) $(id).hidden = brain;
  if (brain) {
    $("#sMeta").innerHTML = (s.direct ? `<span style="color:var(--waiting)">● 直连中：${esc(s.direct)}（/退 回到大脑）</span>`
      : `<span>根据你的话给各台电脑的 Agent 派活、跟进，并汇报结果</span>`) +
      (s.watching ? `<span>正在关注 ${s.watching} 个会话</span>` : "") + `<span>更新于 ${ago(s.updated)}</span>`;
    $("#closeBtn").hidden = true;
    $("#composerNote").textContent = s.direct ? `直连中：消息直接发给「${s.direct}」，不经过大脑。/退 回到大脑。`
      : s.status === "busy" ? "大脑正在处理。现在发的消息会排队，等这一轮结束后处理；要停下点「打断」。" : "";
    $("#interruptBtn").hidden = s.status !== "busy";
    $("#sendBtn").textContent = s.status === "busy" ? "排队发送" : "发送";
    $("#sendBtn").disabled = state.sending;
    $("#reply").placeholder = "告诉大脑要做什么，例如：让台式机上的 Claude 把 center 项目的测试跑一遍，有问题修掉";
    $("#pending").innerHTML = "";
    updateTyping(s);
    return;
  }
  $("#reply").placeholder = "给这个会话发指令（Ctrl+Enter 发送，/ 查看命令，可粘贴或拖入图片和文件）";
  if (s.drv?.commands?.length) state.cmdCache[s.agent] = s.drv.commands;
  $("#closeBtn").hidden = !(s.drv && s.status !== "busy" && s.status !== "waiting");

  const busy = s.status === "busy" || s.status === "waiting";
  const ideBusy = !s.drv && s.live && busy;
  const otherBusy = !s.drv && !s.live && s.agent === "codex" && s.status === "busy";
  let note = "";
  if (offline(s)) note = "这台电脑现在离线（关机、睡眠或断网），等它重新连上网关再发。";
  else if (ideBusy) note = s.status === "waiting" ? "这个会话在 IDE 里等你确认，请到 IDE 里处理。" : "这个会话正在 IDE 里运行，等它停下再发。";
  else if (otherBusy) note = "这个 Codex 会话正在别处运行，等它停下再发。";
  else if (s.live && !s.drv) note = "这个会话也在 IDE 里打开着：从中控发消息会在后台接着同一个会话写，IDE 面板不会自动刷新。";
  else if (s.drv && s.status === "busy") note = s.agent === "agy" ? "正在运行。现在发送会先打断这一轮再发。" : "正在运行。现在发送是插话：Agent 会在这一轮里接着处理。";
  $("#composerNote").textContent = note;
  $("#interruptBtn").hidden = !(s.drv && busy);
  $("#sendBtn").textContent = s.drv && s.status === "busy" ? (s.agent === "agy" ? "打断并发送" : "插话") : "发送";
  $("#sendBtn").disabled = Boolean(offline(s) || ideBusy || otherBusy || state.sending || state.replyAtts.some((a) => a.loading));
  renderPickers(s);
  renderPending(s);
  updateTyping(s);
}

async function renderPickers(s) {
  const d = s.drv;
  const draft = state.draft[s.key] || {};
  const opt = await options(s.agent, s.node || "");
  if (state.selected !== s.key) return;
  const models = d?.models?.length ? d.models : opt.models || [];
  const efforts = d?.efforts?.length ? d.efforts : opt.efforts || [];
  const model = d ? d.model : draft.model || "";
  const effort = d ? d.effort : draft.effort || "";
  const mode = d ? d.mode : draft.mode || "full";
  const sig = JSON.stringify([s.key, !!d, models, efforts, model, effort, mode]);
  if (sig === state.pickerSig) return;
  state.pickerSig = sig;
  fillSelect($("#replyModel"), models, model, d ? undefined : "默认模型");
  fillSelect($("#replyEffort"), efforts, effort, d && effort ? undefined : "默认强度");
  fillSelect($("#replyMode"), Object.entries(MODES).map(([id, label]) => ({ id, label })), mode);
  $("#replyMode").title = MODE_HINT[mode];
}

async function changePicker(field, value) {
  const s = state.sessions.get(state.selected);
  if (!s) return;
  if (field === "mode") $("#replyMode").title = MODE_HINT[value];
  if (!s.drv) {
    state.draft[s.key] = { ...(state.draft[s.key] || {}), [field]: value };
    return;
  }
  try {
    await api("/api/settings", { key: s.key, [field]: value });
    toast({ model: "已切换模型", effort: "已切换推理强度", mode: "已切换权限模式" }[field] + "：" + (field === "mode" ? MODES[value] : value));
  } catch (e) {
    toast(e.message, true);
    state.pickerSig = "";
    renderHead();
  }
}

function updateTyping(s) {
  const t = $("#transcript");
  let el = t.querySelector(".typing");
  const busy = s && s.status === "busy";
  if (busy && !el) {
    el = document.createElement("div");
    el.className = "typing";
    el.textContent = "● 正在工作…";
    t.appendChild(el);
  } else if (!busy && el) el.remove();
  else if (busy && el && el !== t.lastElementChild) t.appendChild(el);
}

function keepTail() {
  const t = $("#transcript");
  for (const el of t.querySelectorAll(".msg.streaming")) t.appendChild(el);
  const typing = t.querySelector(".typing");
  if (typing) t.appendChild(typing);
}

function nearBottom() {
  const t = $("#transcript");
  return t.scrollHeight - t.scrollTop - t.clientHeight < 140;
}

function appendMessages(msgs, initial = false) {
  const t = $("#transcript");
  const stick = initial || nearBottom();
  for (const m of msgs) {
    if (m.seq <= state.lastSeq) continue;
    state.lastSeq = m.seq;
    const role = m.role;
    if (role === "assistant") for (const el of t.querySelectorAll(".msg.streaming")) el.remove();
    if (role === "result") {
      const tools = t.querySelectorAll(".tool-row:not([data-done])");
      const last = tools[tools.length - 1];
      if (last) {
        last.dataset.done = "1";
        if (m.error) last.classList.add("err");
        last.querySelector(".tool-body").insertAdjacentHTML("beforeend", `<span class="label">输出</span>${esc(m.text)}`);
        continue;
      }
      t.insertAdjacentHTML("beforeend", `<details class="tool-row${m.error ? " err" : ""}" data-done="1"><summary><span class="tool-name">↳ 输出</span><span class="tool-desc">${esc(m.text.split("\n")[0])}</span></summary><div class="tool-body">${esc(m.text)}</div></details>`);
      continue;
    }
    if (role === "tool") {
      const first = m.text.split("\n")[0];
      t.insertAdjacentHTML("beforeend", `<details class="tool-row"><summary><span class="tool-name">⚙ ${esc(m.name || "tool")}</span><span class="tool-desc">${esc(first)}</span>${docButtons(m.text)}<span class="card-time">${clock(m.ts)}</span></summary><div class="tool-body">${esc(m.text)}</div></details>`);
      continue;
    }
    const who = role === "user" ? "你" : (m.who || AGENT[state.sessions.get(state.selected)?.agent] || "AI");
    if (role === "system") {
      t.insertAdjacentHTML("beforeend", `<div class="msg system">— ${esc(m.text).replace(/\n/g, "<br>")} —</div>`);
    } else if (role === "meta") {
      t.insertAdjacentHTML("beforeend", `<div class="msg meta">⏱ ${esc(m.text)}</div>`);
    } else if (role === "error") {
      t.insertAdjacentHTML("beforeend", `<div class="msg error"><div class="bubble">⚠ ${esc(m.text)}</div></div>`);
    } else {
      const body = md(m.text);
      const docAttr = m.doc ? ` data-doc-node="${esc(m.doc.node || "")}" data-doc-base="${esc(MD.dirname(m.doc.path || ""))}"` : "";
      t.insertAdjacentHTML("beforeend", `<div class="msg ${role}${m.doc ? " doc-msg" : ""}"${docAttr}><div class="who">${who}${m.via ? " · " + esc(m.via) : ""} · ${clock(m.ts)}</div><div class="bubble">${body}</div></div>`);
    }
  }
  keepTail();
  updateTyping(state.sessions.get(state.selected));
  if (stick) t.scrollTop = t.scrollHeight;
}

// ---- text the agent is writing right now
function streamAppend(delta) {
  const t = $("#transcript");
  const stick = nearBottom();
  let el = t.querySelector(".msg.streaming:not(.ended)");
  if (!el) {
    el = document.createElement("div");
    el.className = "msg assistant streaming";
    el.dataset.text = "";
    el.innerHTML = `<div class="who">${AGENT[state.sessions.get(state.selected)?.agent] || "AI"} · 正在输出</div><div class="bubble"></div>`;
    t.appendChild(el);
  }
  el.dataset.text += delta;
  if (!el._raf) {
    el._raf = requestAnimationFrame(() => {
      el._raf = 0;
      el.querySelector(".bubble").innerHTML = md(el.dataset.text);
      keepTail();
      if (stick) t.scrollTop = t.scrollHeight;
    });
  }
}

function streamEnd() {
  const el = $("#transcript").querySelector(".msg.streaming:not(.ended)");
  if (!el) return;
  el.classList.add("ended");
  setTimeout(() => el.remove(), 2500);  // the finished message arrives from the transcript meanwhile
}

// ---- permission prompts
function renderPending(s) {
  const list = s.pending || [];
  const sig = list.map((p) => p.id).join("|") + "@" + s.key;
  if (sig === state.pendingSig) return;
  state.pendingSig = sig;
  const box = $("#pending");
  box.innerHTML = list.map((p) => {
    const reason = p.reason ? `<div class="perm-reason">${esc(p.reason)}</div>` : "";
    const detail = p.detail ? (p.kind === "plan" ? `<div class="perm-detail md">${md(p.detail)}</div>` : `<div class="perm-detail">${esc(p.detail)}</div>`) : "";
    const qs = (p.questions || []).map((q, qi) => `<div class="q" data-q="${qi}" data-multi="${q.multi ? 1 : 0}">
        <div class="q-title">${q.header ? `<span class="hdr">${esc(q.header)}</span>` : ""}${esc(q.question)}${q.multi ? "（可多选）" : ""}</div>
        <div class="q-opts">${(q.options || []).map((o) => `<button type="button" data-label="${esc(o.label)}">${esc(o.label)}${o.desc ? `<small>${esc(o.desc)}</small>` : ""}</button>`).join("")}</div>
        <input type="text" placeholder="或者自己写答案">
      </div>`).join("");
    const feedback = (p.options || []).some((o) => o.feedback);
    const buttons = (p.kind === "question" ? [`<button type="button" class="primary" data-opt="answer">提交回答</button>`] : [])
      .concat((p.options || []).map((o) => `<button type="button" class="${o.style === "primary" ? "primary" : o.style === "danger" ? "danger" : ""}" data-opt="${esc(o.id)}" title="${esc(o.hint || "")}">${esc(o.label)}</button>`));
    const hints = (p.options || []).filter((o) => o.hint).map((o) => `<span class="hint">${esc(o.label)}：${esc(o.hint)}</span>`).join("");
    return `<div class="perm" data-id="${esc(p.id)}">
      <div class="perm-head"><span class="tag">${p.kind === "question" ? "提问" : p.kind === "plan" ? "计划" : "需要确认"}</span>${esc(p.title)}</div>
      ${reason}${detail}${qs}
      ${feedback ? `<textarea rows="2" placeholder="（可选）拒绝时告诉它原因或该怎么改"></textarea>` : ""}
      <div class="perm-actions">${buttons.join("")}${hints}</div></div>`;
  }).join("");
  if (list.length && nearBottom()) setTimeout(() => { const t = $("#transcript"); t.scrollTop = t.scrollHeight; }, 0);
}

$("#pending").addEventListener("click", async (e) => {
  const qb = e.target.closest(".q-opts button");
  if (qb) {
    const q = qb.closest(".q");
    if (q.dataset.multi !== "1") q.querySelectorAll(".q-opts button").forEach((b) => b !== qb && b.classList.remove("on"));
    qb.classList.toggle("on");
    return;
  }
  const b = e.target.closest("button[data-opt]");
  if (!b) return;
  const card = b.closest(".perm");
  const s = state.sessions.get(state.selected);
  const p = (s?.pending || []).find((x) => String(x.id) === card.dataset.id);
  if (!p) return;
  const body = { key: s.key, id: p.id, option: b.dataset.opt, text: card.querySelector("textarea")?.value || "" };
  if (p.kind === "question" && b.dataset.opt === "answer") {
    const answers = {};
    for (const q of card.querySelectorAll(".q")) {
      const meta = p.questions[Number(q.dataset.q)];
      const picked = [...q.querySelectorAll(".q-opts button.on")].map((x) => x.dataset.label);
      const other = q.querySelector("input").value.trim();
      if (other) picked.push(other);
      if (!picked.length) return toast(`请回答：${meta.question}`, true);
      answers[meta.id] = picked;
    }
    body.answers = answers;
  }
  card.querySelectorAll("button").forEach((x) => (x.disabled = true));
  try { await api("/api/respond", body); } catch (err) { toast(err.message, true); card.querySelectorAll("button").forEach((x) => (x.disabled = false)); }
});

// ------------------------------------------------------------------ attachments
function readB64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",")[1] || "");
    r.onerror = () => reject(r.error);
    r.readAsDataURL(file);
  });
}

async function addFiles(files, list, target, node) {
  for (const f of files) {
    if (f.size > MAX_UPLOAD) { toast(`${f.name} 太大（上限 25 MB）`, true); continue; }
    const item = { id: null, name: f.name || "粘贴的图片.png", image: f.type.startsWith("image/"), loading: true,
                   url: f.type.startsWith("image/") ? URL.createObjectURL(f) : null };
    list.push(item);
    renderAtts(target, list);
    try {
      const res = await api("/api/upload", { node: node(), name: item.name, mime: f.type, data: await readB64(f) });
      item.id = res.id;
    } catch (e) {
      toast(e.message, true);
      list.splice(list.indexOf(item), 1);
    }
    item.loading = false;
    renderAtts(target, list);
  }
}

function renderAtts(target, list) {
  $(target).innerHTML = list.map((a, i) => `<span class="att${a.loading ? " loading" : ""}">${a.url ? `<img src="${a.url}" alt="">` : `<span class="ficon">📄</span>`}<span>${esc(a.name)}</span><button type="button" data-i="${i}" title="移除">✕</button></span>`).join("");
  if (target === "#replyAtts" && state.selected) renderHead();
}

function wireAttachments({ button, input, drop, paste, list, target, node }) {
  $(button).addEventListener("click", () => $(input).click());
  $(input).addEventListener("change", (e) => { addFiles([...e.target.files], list(), target, node); e.target.value = ""; });
  $(target).addEventListener("click", (e) => {
    const b = e.target.closest("button[data-i]");
    if (b) { list().splice(Number(b.dataset.i), 1); renderAtts(target, list()); }
  });
  $(paste).addEventListener("paste", (e) => {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) { e.preventDefault(); addFiles(files, list(), target, node); }
  });
  const zone = $(drop);
  zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("drag"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("drag"));
  zone.addEventListener("drop", (e) => {
    e.preventDefault();
    zone.classList.remove("drag");
    addFiles([...(e.dataTransfer?.files || [])], list(), target, node);
  });
}

// ------------------------------------------------------------------ slash commands
function slashItems() {
  const s = state.sessions.get(state.selected);
  if (!s) return [];
  if (isBrain(s)) return BRAIN_COMMANDS.map((c) => ({ ...c, src: "大脑" }));
  const hub = (state.config?.hubCommands || []).map((c) => ({ ...c, src: "中控" }));
  const own = s.agent === "codex" ? [] : (s.drv?.commands || state.cmdCache[s.agent] || []).map((c) => ({ ...c, src: AGENT[s.agent] }));
  const seen = new Set();
  return hub.concat(own).filter((c) => c.name && !seen.has(c.name) && seen.add(c.name));
}

function updateSlash() {
  const v = $("#reply").value;
  const menu = $("#slashMenu");
  const m = v.match(/^\/(\S*)$/);
  if (!m) { menu.hidden = true; return; }
  const items = slashItems().filter((c) => c.name.toLowerCase().startsWith(m[1].toLowerCase())).slice(0, 40);
  if (!items.length) { menu.hidden = true; return; }
  state.slashIndex = Math.min(state.slashIndex, items.length - 1);
  menu.innerHTML = items.map((c, i) => `<div class="${i === state.slashIndex ? "on" : ""}" data-name="${esc(c.name)}" data-hint="${esc(c.hint || "")}"><b>/${esc(c.name)}${c.hint ? " " + esc(c.hint) : ""}</b><span>${esc(c.desc || "")}</span><em>${esc(c.src)}</em></div>`).join("");
  menu.hidden = false;
}

function pickSlash(el) {
  if (!el) return;
  $("#reply").value = "/" + el.dataset.name + (el.dataset.hint ? " " : "");
  $("#slashMenu").hidden = true;
  $("#reply").focus();
}

$("#reply").addEventListener("input", () => { state.slashIndex = 0; updateSlash(); });
$("#reply").addEventListener("keydown", (e) => {
  const menu = $("#slashMenu");
  if (!menu.hidden) {
    const rows = menu.querySelectorAll("div");
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      state.slashIndex = (state.slashIndex + (e.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length;
      updateSlash();
      return;
    }
    if (e.key === "Tab" || (e.key === "Enter" && !e.ctrlKey && !e.metaKey)) { e.preventDefault(); pickSlash(rows[state.slashIndex]); return; }
    if (e.key === "Escape") { menu.hidden = true; return; }
  }
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) sendReply();
});
$("#slashMenu").addEventListener("mousedown", (e) => { e.preventDefault(); pickSlash(e.target.closest("div[data-name]")); });

// ------------------------------------------------------------------ notifications
function watchTransitions(s) {
  const prev = state.prevStatus.get(s.key);
  const prevPend = state.prevPending.get(s.key) || 0;
  state.prevStatus.set(s.key, s.status);
  state.prevPending.set(s.key, s.pending?.length || 0);
  if (!state.notify || Notification.permission !== "granted") return;
  let text = "";
  if ((s.pending?.length || 0) > prevPend) text = "需要你确认：" + (s.pending[s.pending.length - 1].title || "");
  else if (!prev || prev === s.status) return;
  else if (s.status === "waiting") text = "需要你确认";
  else if (prev === "busy" && (s.status === "idle" || s.status === "done")) text = "已完成本轮";
  else if (s.status === "failed") text = "任务失败";
  if (!text) return;
  const n = new Notification(`${AGENT[s.agent] || s.agent}：${text}`, { body: `${s.title}\n${(s.lastReply || "").slice(0, 120)}`, tag: s.key });
  n.onclick = () => { window.focus(); select(s.key); n.close(); };
}

function setNotifyLabel() {
  $("#notifyBtn").textContent = state.notify ? "🔔 通知：开" : "🔔 通知：关";
}

// ------------------------------------------------------------------ live events
function connect() {
  const es = new EventSource("/api/events?t=" + encodeURIComponent(TOKEN));
  const conn = $("#conn");
  es.onopen = () => { conn.textContent = "● 实时"; conn.className = "conn ok"; };
  es.onerror = () => { conn.textContent = "● 已断开，重连中"; conn.className = "conn bad"; };
  es.addEventListener("snapshot", (e) => {
    const { sessions } = JSON.parse(e.data);
    state.sessions.clear();
    for (const s of sessions) {
      state.sessions.set(s.key, s);
      state.prevStatus.set(s.key, s.status);
      state.prevPending.set(s.key, s.pending?.length || 0);
    }
    renderList();
    if (state.selected && state.sessions.has(state.selected)) select(state.selected);
  });
  es.addEventListener("upsert", (e) => {
    for (const s of JSON.parse(e.data).sessions) {
      state.sessions.set(s.key, s);
      watchTransitions(s);
      if (s.key === state.selected) {
        if (state.gen !== -1 && s.gen !== state.gen) { select(s.key); continue; }
        renderHead();
      }
    }
    renderList();
  });
  es.addEventListener("remove", (e) => {
    for (const k of JSON.parse(e.data).keys) state.sessions.delete(k);
    renderList();
  });
  es.addEventListener("msgs", (e) => {
    const d = JSON.parse(e.data);
    if (d.key !== state.selected || state.gen === -1) return;
    if (d.gen !== state.gen) return select(d.key);
    appendMessages(d.msgs);
  });
  es.addEventListener("stream", (e) => {
    const d = JSON.parse(e.data);
    if (d.key !== state.selected || state.gen === -1) return;
    if (d.delta) streamAppend(d.delta);
    if (d.end) streamEnd();
  });
  es.addEventListener("nodes", (e) => {
    if (!state.config) return;
    state.config.nodes = JSON.parse(e.data).nodes;
    renderNodeChips();
    renderList();
    renderHead();
  });
  es.addEventListener("xfer", (e) => {
    const t = JSON.parse(e.data);
    state.xfers.set(t.id, t);
    renderXfers();
  });
  es.addEventListener("redirect", (e) => {
    const d = JSON.parse(e.data);
    if (state.selected === d.from) setTimeout(() => select(d.to), 50);
  });
}

// ------------------------------------------------------------------ actions
async function sendReply() {
  const s = state.sessions.get(state.selected);
  const text = $("#reply").value.trim();
  if (!s || (!text && !state.replyAtts.length) || state.sending) return;
  if (state.replyAtts.some((a) => a.loading)) return toast("附件还在上传", true);
  if (isBrain(s) && state.replyAtts.length) return toast("大脑暂不支持附件，请直接发给具体的会话", true);
  state.sending = true;
  $("#sendBtn").disabled = true;
  try {
    const res = await api("/api/send", {
      key: s.key, prompt: text, attachments: state.replyAtts.map((a) => a.id),
      model: $("#replyModel").value, effort: $("#replyEffort").value, mode: $("#replyMode").value,
    });
    $("#reply").value = "";
    $("#slashMenu").hidden = true;
    state.replyAtts = [];
    renderAtts("#replyAtts", state.replyAtts);
    if (res.redirect && res.key) { toast("已开新会话"); setTimeout(() => select(res.key), 100); }
  } catch (e) {
    toast(e.message, true);
  } finally {
    state.sending = false;
    renderHead();
  }
}

function resumeCommand(s) {
  const cd = s.cwd ? `cd ${JSON.stringify(s.cwd)} && ` : "";
  if (s.agent === "claude") return `${cd}claude --resume ${s.id}`;
  if (s.agent === "codex") return `${cd}codex resume ${s.id}`;
  return `${cd}agy --conversation ${s.id}`;
}

async function refreshTaskPickers() {
  const agents = [...document.querySelectorAll("#agentPick input:checked")].map((i) => i.value);
  const single = agents.length === 1;
  $("#taskModelCol").hidden = !single;
  $("#taskEffortCol").hidden = !single;
  if (!single) return;
  const o = await options(agents[0], $("#taskNode").value || "");
  const saved = JSON.parse(localStorage.getItem("center.task." + agents[0]) || "{}");
  fillSelect($("#taskModel"), o.models || [], saved.model || "", "默认模型");
  fillSelect($("#taskEffort"), o.efforts || [], saved.effort || "", "默认强度");
}

function taskNode() {
  return nodeInfo($("#taskNode").value) || { agents: {}, cwds: [] };
}

function fillTaskNode(keepCwd) {
  const cfg = taskNode();
  const pick = $("#agentPick");
  const saved = JSON.parse(localStorage.getItem("center.agents") || '["claude"]');
  pick.innerHTML = Object.entries(cfg.agents || {}).map(([k, a]) =>
    `<label class="${a.ok ? "" : "off"}" title="${esc(a.bin || "未找到命令行程序")}"><input type="checkbox" value="${k}" ${a.ok ? "" : "disabled"} ${a.ok && saved.includes(k) ? "checked" : ""}> <span class="badge ${k}">${esc(a.label)}</span></label>`).join("")
    || `<span class="hint">这台电脑离线或没有可用的 Agent</span>`;
  const sync = () => { pick.querySelectorAll("label").forEach((l) => l.classList.toggle("on", l.querySelector("input").checked)); refreshTaskPickers(); };
  pick.onchange = sync;
  sync();
  $("#cwdList").innerHTML = (cfg.cwds || []).map((c) => `<option value="${esc(c)}">`).join("");
  const cur = state.sessions.get(state.selected);
  const allowed = (p) => !cfg.allowDirs || cfg.allowDirs.some((d) => p === d || p.startsWith(d.replace(/[\\/]$/, "") + (d.includes("\\") ? "\\" : "/")));
  if (!keepCwd || !$("#taskCwd").value || !allowed($("#taskCwd").value)) {
    const here = cur && (cur.node || "") === (cfg.id || "") && cur.cwd && allowed(cur.cwd) ? cur.cwd : "";
    $("#taskCwd").value = here || (cfg.cwds || [])[0] || (cfg.allowDirs || [])[0] || cfg.home || "";
  }
  $("#taskCwd").placeholder = cfg.home ? cfg.home + "/…" : "";
  $("#allowHint").textContent = cfg.allowDirs ? `这台电脑允许远程使用的目录：${cfg.allowDirs.join("、")}` : "";
  const order = Object.keys(MODES);
  const max = cfg.maxMode ? order.indexOf(cfg.maxMode) : order.length - 1;
  let mode = localStorage.getItem("center.mode") || "full";
  if (order.indexOf(mode) > max) mode = order[max];
  fillSelect($("#taskMode"), order.slice(0, max + 1).map((id) => ({ id, label: MODES[id] })), mode);
  $("#modeHint").textContent = MODE_HINT[mode];
}

async function openTaskDialog(preset) {
  if (preset instanceof Event) preset = null;
  state.config = await api("/api/config").catch(() => state.config);
  const nodes = state.config?.nodes || [];
  const cur = state.sessions.get(state.selected);
  const want = [preset?.node, cur?.node, localStorage.getItem("center.node"), ...nodes.map((n) => n.id)]
    .find((id) => id != null && nodes.some((n) => n.id === id && n.online)) ?? nodes[0]?.id ?? "";
  $("#taskNodeRow").hidden = !multi();
  fillSelect($("#taskNode"), nodes.map((n) => ({ id: n.id, label: n.label + (n.online ? "" : "（离线）") })), want);
  [...$("#taskNode").options].forEach((o) => (o.disabled = !nodeInfo(o.value)?.online));
  fillTaskNode(true);
  if (preset?.cwd && (preset.node || "") === ($("#taskNode").value || "")) $("#taskCwd").value = preset.cwd;
  $("#taskError").textContent = "";
  $("#taskDialog").showModal();
  $("#taskPrompt").focus();
}

async function submitTask(e) {
  e.preventDefault();
  const agents = [...document.querySelectorAll("#agentPick input:checked")].map((i) => i.value);
  const prompt = $("#taskPrompt").value.trim();
  const cwd = $("#taskCwd").value.trim();
  if (!agents.length) return ($("#taskError").textContent = "至少选一个 Agent");
  if (!prompt && !state.taskAtts.length) return ($("#taskError").textContent = "写一下任务内容");
  if (state.taskAtts.some((a) => a.loading)) return ($("#taskError").textContent = "附件还在上传");
  const model = agents.length === 1 ? $("#taskModel").value : "";
  const effort = agents.length === 1 ? $("#taskEffort").value : "";
  const mode = $("#taskMode").value;
  $("#taskSubmit").disabled = true;
  $("#taskSubmit").textContent = "启动中…";
  try {
    const node = $("#taskNode").value || "";
    const res = await api("/api/task", { node, agents, prompt, cwd, mode, model, effort, attachments: state.taskAtts.map((a) => a.id) });
    localStorage.setItem("center.agents", JSON.stringify(agents));
    localStorage.setItem("center.node", node);
    localStorage.setItem("center.mode", mode);
    if (agents.length === 1) localStorage.setItem("center.task." + agents[0], JSON.stringify({ model, effort }));
    $("#taskDialog").close();
    $("#taskPrompt").value = "";
    state.taskAtts = [];
    renderAtts("#taskAtts", state.taskAtts);
    toast(`已下发给 ${res.keys.length} 个 Agent` + (res.errors.length ? `；失败：${res.errors.join("；")}` : ""), res.errors.length > 0);
    if (res.keys[0]) setTimeout(() => select(res.keys[0]), 80);
  } catch (err) {
    $("#taskError").textContent = err.message;
  } finally {
    $("#taskSubmit").disabled = false;
    $("#taskSubmit").textContent = "下发（Ctrl+Enter）";
  }
}

// ------------------------------------------------------------------ wiring
$("#list").addEventListener("click", (e) => {
  const add = e.target.closest("[data-new]");
  if (add) {
    const [node, ...cwd] = add.dataset.new.split("|");
    return openTaskDialog({ node, cwd: cwd.join("|") });
  }
  const proj = e.target.closest("[data-proj]");
  if (proj) {
    const k = proj.dataset.proj;
    collapsed.has(k) ? collapsed.delete(k) : collapsed.add(k);
    localStorage.setItem("center.collapsed", JSON.stringify([...collapsed]));
    return renderList();
  }
  const more = e.target.closest("[data-more]");
  if (more) {
    const k = more.dataset.more;
    expanded.has(k) ? expanded.delete(k) : expanded.add(k);
    return renderList();
  }
  const card = e.target.closest(".card");
  if (card) select(card.dataset.key);
});
$("#search").addEventListener("input", (e) => { state.query = e.target.value.trim(); renderList(); });
$("#scopeChips").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.scope = b.dataset.scope;
  $("#scopeChips").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
  renderList();
});
$("#agentChips").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.agent = b.dataset.agent;
  $("#agentChips").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
  renderList();
});
$("#stats").addEventListener("click", () => { state.scope = "active"; renderList(); });
$("#showTools").addEventListener("change", (e) => $("#transcript").classList.toggle("hide-tools", !e.target.checked));
$("#sendBtn").addEventListener("click", sendReply);
$("#interruptBtn").addEventListener("click", async () => {
  try { await api("/api/interrupt", { key: state.selected }); toast("已打断"); } catch (e) { toast(e.message, true); }
});
$("#closeBtn").addEventListener("click", async () => {
  try { await api("/api/close", { key: state.selected }); toast("已断开，下次发消息会自动重连"); } catch (e) { toast(e.message, true); }
});
$("#replyModel").addEventListener("change", (e) => changePicker("model", e.target.value));
$("#replyEffort").addEventListener("change", (e) => changePicker("effort", e.target.value));
$("#replyMode").addEventListener("change", (e) => changePicker("mode", e.target.value));
$("#copyCmd").addEventListener("click", async () => {
  const s = state.sessions.get(state.selected);
  if (!s) return;
  const cmd = resumeCommand(s);
  try { await navigator.clipboard.writeText(cmd); toast("已复制：" + cmd); } catch { prompt("复制这条命令：", cmd); }
});
$("#newTaskBtn").addEventListener("click", openTaskDialog);
$("#taskNode").addEventListener("change", () => {
  if (state.taskAtts.length) { state.taskAtts = []; renderAtts("#taskAtts", state.taskAtts); toast("换了电脑，附件要重新添加", true); }
  fillTaskNode(false);
});
$("#nodeChips").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-node]");
  if (!b) return;
  state.node = b.dataset.node;
  localStorage.setItem("center.nodeFilter", state.node);
  renderNodeChips();
  renderList();
});
$("#logoutBtn").addEventListener("click", async () => {
  await api("/logout", {}).catch(() => {});
  location.reload();
});
// ------------------------------------------------------------------ WeChat ClawBot
async function wxRefresh() {
  let st;
  try { st = await api("/api/clawbot"); } catch (e) { $("#wxState").textContent = e.message; return; }
  const lg = st.login;
  const done = st.connected && (!lg || ["confirmed", "failed", "timeout"].includes(lg.status));
  let text = st.connected ? "● 已连接微信" : st.state === "登录失效" ? "● 登录已失效，请重新扫码" : "● 未连接";
  if (lg && !["confirmed"].includes(lg.status) && lg.message) text = lg.message;
  else if (lg && lg.status === "wait") text = "用手机微信扫描下面的二维码";
  if (st.error && st.connected) text += `（${st.error}）`;
  $("#wxState").textContent = text;
  $("#wxState").className = st.connected ? "ok" : (lg && ["failed", "timeout"].includes(lg.status)) || st.state === "登录失效" ? "bad" : "";
  const showQr = lg && ["wait", "scaned", "need_verifycode"].includes(lg.status);
  // the SVG comes from the gateway's own qrencode, not from the page or a third party
  $("#wxQr").innerHTML = showQr ? (lg.svg || `<a href="${esc(lg.url)}" target="_blank" rel="noopener">${esc(lg.url)}</a>`) : "";
  $("#wxVerifyRow").hidden = !(lg && lg.status === "need_verifycode");
  $("#wxLogout").hidden = !st.connected;
  $("#wxLogin").textContent = st.connected ? "重新扫码" : "扫码连接";
  $("#wxLogin").hidden = Boolean(showQr);
  return done;
}

$("#wxBtn").addEventListener("click", async () => {
  $("#wxDialog").showModal();
  await wxRefresh();
  clearInterval(state.wxTimer);
  state.wxTimer = setInterval(() => { if ($("#wxDialog").open) wxRefresh(); else clearInterval(state.wxTimer); }, 2000);
});
$("#wxClose").addEventListener("click", () => { $("#wxDialog").close(); clearInterval(state.wxTimer); });
$("#wxLogin").addEventListener("click", async () => {
  $("#wxState").textContent = "正在获取二维码…";
  try { await api("/api/clawbot/login", {}); } catch (e) { toast(e.message, true); }
  wxRefresh();
});
$("#wxVerifyBtn").addEventListener("click", async () => {
  try { await api("/api/clawbot/verify", { code: $("#wxVerify").value }); $("#wxVerify").value = ""; } catch (e) { toast(e.message, true); }
  wxRefresh();
});
$("#wxLogout").addEventListener("click", async () => {
  if (!confirm("断开微信 ClawBot？之后要重新扫码才能用。")) return;
  try { await api("/api/clawbot/logout", {}); } catch (e) { toast(e.message, true); }
  wxRefresh();
});

// ------------------------------------------------------------------ Feishu
async function fsRefresh() {
  let st;
  try { st = await api("/api/feishu"); } catch (e) { $("#fsState").textContent = e.message; return; }
  const lg = st.login;
  const scanning = lg && lg.status === "wait";
  let text = !st.hasApp ? "● 还没有机器人" : st.connected ? (st.bound ? "● 已连接飞书" : "● 已连接，等你绑定") : `● ${st.state}`;
  if (lg && lg.status !== "confirmed" && lg.message) text = lg.message;
  else if (scanning) text = "用飞书扫描下面的二维码，按提示创建机器人";
  if (st.error && st.hasApp) text += `（${st.error}）`;
  $("#fsState").textContent = text;
  $("#fsState").className = st.connected && st.bound ? "ok" : (lg && ["failed", "timeout"].includes(lg.status)) ? "bad" : "";
  $("#fsBind").hidden = !(st.hasApp && !st.bound && st.bindCode);
  $("#fsBind").textContent = `在飞书里私聊这个机器人，发送：绑定 ${st.bindCode || ""}`;
  // the SVG comes from the gateway's own qrencode, not from the page or a third party
  $("#fsQr").innerHTML = scanning ? (lg.svg || `<a href="${esc(lg.url)}" target="_blank" rel="noopener">${esc(lg.url)}</a>`) : "";
  $("#fsLogout").hidden = !st.hasApp || st.fromEnv;
  $("#fsLogin").textContent = st.hasApp ? "重新扫码创建" : "扫码创建机器人";
  $("#fsLogin").hidden = Boolean(scanning);
}

$("#fsBtn").addEventListener("click", async () => {
  $("#fsDialog").showModal();
  await fsRefresh();
  clearInterval(state.fsTimer);
  state.fsTimer = setInterval(() => { if ($("#fsDialog").open) fsRefresh(); else clearInterval(state.fsTimer); }, 2000);
});
$("#fsClose").addEventListener("click", () => { $("#fsDialog").close(); clearInterval(state.fsTimer); });
$("#fsLogin").addEventListener("click", async () => {
  $("#fsState").textContent = "正在获取二维码…";
  try { await api("/api/feishu/login", {}); } catch (e) { toast(e.message, true); }
  fsRefresh();
});
$("#fsLogout").addEventListener("click", async () => {
  if (!confirm("断开飞书？网关会忘掉这个机器人的凭据（飞书上的应用不会删除，可在飞书开放平台删）。")) return;
  try { await api("/api/feishu/logout", {}); } catch (e) { toast(e.message, true); }
  fsRefresh();
});

$("#backBtn").addEventListener("click", () => {
  state.selected = null;
  $("#sessionView").hidden = true;
  $("#emptyState").hidden = false;
  document.querySelector(".layout").classList.add("list-mode");
  renderList();
});
$("#taskCancel").addEventListener("click", () => $("#taskDialog").close());
$("#taskForm").addEventListener("submit", submitTask);
$("#taskPrompt").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) submitTask(e); });
$("#taskMode").addEventListener("change", (e) => ($("#modeHint").textContent = MODE_HINT[e.target.value]));
$("#notifyBtn").addEventListener("click", async () => {
  if (!("Notification" in window)) return toast("这个浏览器不支持桌面通知", true);
  if (!state.notify && Notification.permission !== "granted") {
    if ((await Notification.requestPermission()) !== "granted") return toast("浏览器没有允许通知", true);
  }
  state.notify = !state.notify;
  localStorage.setItem("center.notify", state.notify ? "1" : "0");
  setNotifyLabel();
});
wireAttachments({ button: "#attachBtn", input: "#fileInput", drop: "#composer", paste: "#reply", list: () => state.replyAtts, target: "#replyAtts",
                   node: () => state.sessions.get(state.selected)?.node || "" });
wireAttachments({ button: "#taskAttachBtn", input: "#taskFileInput", drop: "#taskForm", paste: "#taskPrompt", list: () => state.taskAtts, target: "#taskAtts",
                   node: () => $("#taskNode").value || "" });
setInterval(renderList, 30000);   // keep "x 分钟前" fresh

setNotifyLabel();
document.querySelector(".layout").classList.add("list-mode");
api("/api/config").then((c) => {
  state.config = c;
  $("#logoutBtn").hidden = !c.multi;
  $("#wxBtn").hidden = !c.clawbot;
  $("#fsBtn").hidden = !c.feishu;
  $("#xferBtn").hidden = !c.multi;
  renderNodeChips();
  renderList();
  // on a wide screen, open the brain first; on a phone the list comes first
  if (c.brain && !state.selected && matchMedia("(min-width: 901px)").matches) select("brain/main");
}).catch(() => {});
connect();

// ------------------------------------------------------------------ file transfer between computers
state.xfers = new Map();
state.xferNodes = [];
const XFER_ACTIVE = ["preparing", "connecting", "hashing", "running", "verifying", "retrying"];

function fmtBytes(n) {
  n = Number(n || 0);
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i ? n.toFixed(n >= 100 ? 0 : 1) : n) + " " + u[i];
}
function fmtDur(s) {
  if (s == null || !isFinite(s)) return "—";
  s = Math.round(s);
  if (s < 60) return s + " 秒";
  if (s < 3600) return Math.floor(s / 60) + " 分 " + (s % 60) + " 秒";
  return Math.floor(s / 3600) + " 小时 " + Math.round((s % 3600) / 60) + " 分";
}

function renderXfers() {
  const items = [...state.xfers.values()].sort((a, b) => b.started - a.started).slice(0, 30);
  const active = items.filter((t) => XFER_ACTIVE.includes(t.state)).length;
  $("#xferBtn").textContent = active ? `⇄ 传文件（${active}）` : "⇄ 传文件";
  if (!$("#xferDialog").open) return;
  $("#xferList").innerHTML = items.map((t) => {
    const pct = t.size ? Math.min(100, (t.bytes / t.size) * 100) : 0;
    const live = XFER_ACTIVE.includes(t.state);
    const rate = t.rate || t.avg;
    const bits = [
      `${fmtBytes(t.bytes)} / ${fmtBytes(t.size)}（${pct.toFixed(1)}%）`,
      live && rate ? `速率 ${(rate / 1048576).toFixed(2)} MB/s` : (t.state === "done" && t.avg ? `平均 ${(t.avg / 1048576).toFixed(2)} MB/s` : ""),
      live && t.eta != null ? `预计剩余 ${fmtDur(t.eta)}` : "",
      t.offsetStart ? `续传自 ${fmtBytes(t.offsetStart)}（偏移 ${t.offsetStart}）` : "",
    ].filter(Boolean);
    const btns = live ? `<button class="ghost small" data-xcancel="${esc(t.id)}">取消</button>`
      : (t.state !== "done" ? `<button class="ghost small" data-xretry="${esc(t.id)}" title="同一个文件再发一次，会从断点续传">重新发起（续传）</button>` : "");
    return `<div class="xfer-item ${esc(t.state)}">
      <div class="xfer-top"><b>${esc(t.fromLabel)} → ${esc(t.toLabel)}</b><span class="xfer-name">${esc(t.name)}</span>
        <span class="xfer-state">${esc(t.stateText)}</span></div>
      <div class="xfer-sub">${esc(t.route)}${t.peer ? " · " + esc(t.peer) : ""} · 编号 ${esc(t.id)}</div>
      <div class="xfer-bar"><i style="width:${pct}%"></i></div>
      <div class="xfer-sub">${bits.map(esc).join(" · ")}</div>
      ${t.state === "done" ? `<div class="xfer-sub ok">✓ SHA256 一致：<code>${esc((t.sha256 || "").slice(0, 16))}…</code> · 存为 ${esc(t.dest)}</div>` : ""}
      ${t.error ? `<div class="xfer-sub err">${esc(t.error)}</div>` : ""}
      ${(t.notes || []).length ? `<details class="xfer-notes"><summary>过程</summary>${t.notes.map((n) => `<div>${esc(n)}</div>`).join("")}</details>` : ""}
      <div class="xfer-actions">${btns}</div></div>`;
  }).join("") || `<p class="hint">还没有传输记录</p>`;
}

async function openXfer() {
  try {
    const r = await api("/api/xfer");
    state.xferNodes = r.nodes;
    for (const t of r.transfers) state.xfers.set(t.id, t);
  } catch (e) { return toast(e.message, true); }
  const nodes = state.xferNodes;
  const items = nodes.map((n) => ({ id: n.id, label: n.label + (n.ok ? "" : "（不支持文件互传）") }));
  const okIds = nodes.filter((n) => n.ok).map((n) => n.id);
  fillSelect($("#xferFrom"), items, localStorage.getItem("center.xferFrom") || okIds[0] || "");
  fillSelect($("#xferTo"), items, localStorage.getItem("center.xferTo") || okIds[1] || "");
  for (const sel of ["#xferFrom", "#xferTo"]) [...$(sel).options].forEach((o) => (o.disabled = !okIds.includes(o.value)));
  const bad = nodes.filter((n) => !n.ok);
  const winNoRule = nodes.filter((n) => n.ok && n.os === "windows" && n.fwRule === false);
  $("#xferHint").innerHTML = [
    bad.length ? "不支持：" + bad.map((n) => esc(n.reason)).join("；") : "",
    winNoRule.length ? winNoRule.map((n) => `「${esc(n.label)}」没有加 Windows 防火墙入站规则：它当接收方时会自动改用反向连接；规则见 docs/file-transfer.md`).join("；") : "",
  ].filter(Boolean).join("<br>");
  $("#xferError").textContent = "";
  $("#xferDialog").showModal();
  renderXfers();
}

async function startXfer(body) {
  $("#xferError").textContent = "";
  try {
    const t = await api("/api/xfer/start", body);
    state.xfers.set(t.id, t);
    renderXfers();
    return true;
  } catch (e) { $("#xferError").textContent = e.message; return false; }
}

$("#xferBtn").addEventListener("click", openXfer);
$("#xferClose").addEventListener("click", () => $("#xferDialog").close());
$("#xferStart").addEventListener("click", async () => {
  const body = { from: $("#xferFrom").value, to: $("#xferTo").value, path: $("#xferPath").value.trim(), destDir: $("#xferDest").value.trim() };
  if (!body.path) return ($("#xferError").textContent = "写一下源文件的完整路径");
  if (body.from === body.to) return ($("#xferError").textContent = "源和目标是同一台电脑");
  localStorage.setItem("center.xferFrom", body.from);
  localStorage.setItem("center.xferTo", body.to);
  if (await startXfer(body)) $("#xferPath").value = "";
});
$("#xferList").addEventListener("click", async (e) => {
  const c = e.target.closest("[data-xcancel]"), r = e.target.closest("[data-xretry]");
  if (c) { try { await api("/api/xfer/cancel", { id: c.dataset.xcancel }); } catch (err) { toast(err.message, true); } }
  if (r) {
    const t = state.xfers.get(r.dataset.xretry);
    if (t) startXfer({ from: t.from, to: t.to, path: t.path, destDir: t.destDir });
  }
});

// ------------------------------------------------------------------ markdown documents
// Paths to .md files in messages, plans and tool calls are links; this viewer fetches the file from the
// computer the session runs on (through the gateway when there is one) and renders it.
const doc = { node: "", path: "", text: "", raw: false, history: [] };

function docButtons(text) {
  const docs = [];
  MD.render(String(text || "").split("\n").slice(0, 6).join("\n"), { docs });
  return docs.slice(0, 3).map((p) => `<a href="#" class="doc-link doc-btn" data-doc="${esc(p)}" title="打开文档 ${esc(p)}">📄 ${esc(p.split(/[\\/]/).pop())}</a>`).join("");
}

function docNodeOptions(selected) {
  const nodes = (state.config?.nodes || []).filter((n) => n.id !== undefined);
  const sel = $("#docNode");
  sel.hidden = !multi();
  sel.innerHTML = nodes.map((n) => `<option value="${esc(n.id)}"${n.online === false ? " disabled" : ""}>${esc(n.label || n.id)}</option>`).join("");
  sel.value = selected || (nodes.find((n) => n.online !== false) || nodes[0] || {}).id || "";
}

// Where a link should be read from: the open document's directory, else the selected session's working dir.
function docContext(el) {
  if (el && el.closest("#docBody") && doc.path) return { node: doc.node, base: MD.dirname(doc.path) };
  const shown = el && el.closest("[data-doc-base]");          // a document the brain showed in its chat
  if (shown) return { node: shown.dataset.docNode, base: shown.dataset.docBase };
  const s = state.sessions.get(state.selected);
  const real = s && !isBrain(s) && nodeInfo(s.node || "");
  return { node: real ? s.node || "" : $("#docNode").value || "", base: real ? s.cwd || "" : "" };
}

async function openDoc(path, ctx, push = true) {
  const full = MD.resolve(ctx.base, path);
  const dlg = $("#docDialog");
  if (!dlg.open) { doc.history = []; dlg.showModal(); }
  else if (push && doc.path) doc.history.push({ node: doc.node, path: doc.path });
  docNodeOptions(ctx.node);
  $("#docBack").hidden = !doc.history.length;
  $("#docPathInput").value = full;
  $("#docName").textContent = full.split(/[\\/]/).pop() || full;
  $("#docMeta").textContent = "读取中…";
  $("#docBody").innerHTML = "";
  if (!/^(\/|~|[A-Za-z]:[\\/]|\\\\)/.test(full)) {
    $("#docMeta").textContent = "";
    $("#docBody").innerHTML = `<p class="form-error">要写完整路径（以 / 、~ 或盘符开头）：${esc(full)}</p>`;
    return;
  }
  doc.node = $("#docNode").value || ctx.node || "";
  try {
    const q = `/api/doc?path=${encodeURIComponent(full)}` + (multi() ? `&node=${encodeURIComponent(doc.node)}` : "");
    const r = await api(q);
    if ((r.path || full) !== doc.path) doc.raw = false;
    Object.assign(doc, { path: r.path || full, text: r.text || "" });
    $("#docName").textContent = r.name || full;
    const where = multi() ? (nodeInfo(doc.node)?.label || doc.node) + " · " : "";
    $("#docMeta").textContent = `${where}${shortPath(doc.path, doc.node)} · ${r.size < 1024 ? r.size + " 字节" : (r.size / 1024).toFixed(1) + " KB"}`;
    $("#docPathInput").value = doc.path;
    renderDoc();
  } catch (e) {
    doc.text = "";
    $("#docMeta").textContent = "";
    $("#docBody").innerHTML = `<p class="form-error">${esc(e.message)}</p>`;
  }
}

function renderDoc() {
  const markdown = MD.isDoc(doc.path) && !doc.raw;
  $("#docRaw").textContent = doc.raw ? "渲染" : "源码";
  $("#docRaw").hidden = !MD.isDoc(doc.path);
  $("#docBody").classList.toggle("raw", !markdown);
  $("#docBody").innerHTML = markdown ? md(doc.text, { breaks: false }) : `<pre><code>${esc(doc.text)}</code></pre>`;
  $("#docBody").scrollTop = 0;
}

document.addEventListener("click", (e) => {
  const a = e.target.closest("a.doc-link");
  if (!a) return;
  e.preventDefault();
  e.stopPropagation();
  openDoc(a.dataset.doc, docContext(a));
}, true);

$("#docBtn").addEventListener("click", () => {
  const ctx = docContext(null);
  $("#docDialog").showModal();
  doc.history = [];
  docNodeOptions(ctx.node);
  $("#docBack").hidden = true;
  $("#docName").textContent = "打开文档";
  $("#docMeta").textContent = "";
  $("#docBody").innerHTML = `<p class="hint">输入 .md 文件的完整路径（也可以是其他文本文件），回车打开。消息里出现的 .md 路径可以直接点开。只能看这台电脑允许远程访问的目录。</p>`;
  const inp = $("#docPathInput");
  inp.value = ctx.base ? ctx.base.replace(/[\\/]$/, "") + (ctx.base.includes("\\") && !ctx.base.includes("/") ? "\\" : "/") : "";
  inp.focus();
});
$("#docOpenForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const p = $("#docPathInput").value.trim();
  if (p) openDoc(p, { node: $("#docNode").value, base: "" });
});
$("#docNode").addEventListener("change", () => { if (doc.path) openDoc(doc.path, { node: $("#docNode").value, base: "" }, false); });
$("#docRaw").addEventListener("click", () => { doc.raw = !doc.raw; renderDoc(); });
$("#docCopy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText(doc.text); toast("已复制文档内容"); } catch { toast("复制失败", true); }
});
$("#docReload").addEventListener("click", () => doc.path && openDoc(doc.path, { node: doc.node, base: "" }, false));
$("#docBack").addEventListener("click", () => {
  const prev = doc.history.pop();
  if (prev) openDoc(prev.path, { node: prev.node, base: "" }, false);
});
$("#docClose").addEventListener("click", () => $("#docDialog").close());
