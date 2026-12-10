// Labels, formatting and a small markdown renderer, shared by the pages. Mirrors web/app.js.

const STATUS = { waiting: "等待确认", busy: "运行中", failed: "失败", idle: "在线空闲", done: "已结束" };
const AGENT = { claude: "Claude", codex: "Codex", agy: "Antigravity", brain: "大脑" };
const SURFACE = {
  "claude-vscode": "VS Code", cli: "终端", "sdk-cli": "命令行", "sdk-ts": "SDK", "sdk-py": "SDK",
  codex_vscode: "VS Code", codex_exec: "exec", codex_cli_rs: "终端", hub: "中控", "agent-center": "中控", vscode: "VS Code", agy: "Antigravity",
};
const ORDER = { waiting: 0, failed: 1, busy: 2, idle: 3, done: 4 };
const MODES = { readonly: "只读", ask: "需确认", auto: "自动编辑", full: "完全放行" };
const MODE_HINT = {
  readonly: "只读：只分析、不改文件；需要越权时会来问你。",
  ask: "需确认：改文件、跑命令之前会弹出确认，由你允许或拒绝。",
  auto: "自动编辑：改工作目录里的文件不用问，其他操作（比如执行命令）仍会来问你。",
  full: "完全放行：自动允许所有操作。只在信任的任务和目录上用。",
};
const BRAIN_COMMANDS = [
  { name: "进", hint: "关键词", desc: "直连某个会话（序号、标题片段、电脑名都行）" },
  { name: "退", hint: "", desc: "退出直连，回到大脑" },
  { name: "会话", hint: "", desc: "列出最近的会话" },
  { name: "历史", hint: "", desc: "直连时：再看最近 10 轮" },
  { name: "允许", hint: "[序号]", desc: "直连时：允许它的权限请求" },
  { name: "拒绝", hint: "[序号] [理由]", desc: "直连时：拒绝它的权限请求" },
  { name: "停", hint: "", desc: "打断（直连时打断那个 Agent）" },
  { name: "状态", hint: "", desc: "现在是大脑还是直连" },
  { name: "清空", hint: "", desc: "清空大脑的对话和关注列表" },
  { name: "帮助", hint: "", desc: "命令说明" },
];
const MAX_UPLOAD = 25 * 1024 * 1024;

const pad = (n) => (n < 10 ? "0" : "") + n;

function ago(ms) {
  if (!ms) return "";
  const s = (Date.now() - ms) / 1000;
  if (s < 45) return "刚刚";
  if (s < 3600) return Math.round(s / 60) + " 分钟前";
  if (s < 86400) return Math.round(s / 3600) + " 小时前";
  if (s < 86400 * 30) return Math.round(s / 86400) + " 天前";
  const d = new Date(ms);
  return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`;
}

function clock(ms) {
  if (!ms) return "";
  const d = new Date(ms);
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return d.toDateString() === new Date().toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}

function tok(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1000) return (n / 1000).toFixed(1) + "k";
  return String(n);
}

function shortPath(p, home) {
  if (!p) return "";
  if (home && p.indexOf(home) === 0) return "~" + p.slice(home.length);
  return p;
}

function clip(s, n) {
  s = String(s || "");
  return s.length > n ? s.slice(0, n) + `\n…（共 ${s.length} 字，已截断）` : s;
}

// ---- markdown → HTML for <rich-text>. Input is escaped first, so nothing from a transcript becomes markup.
function esc(s) {
  // text content only (never attribute values), so quotes can stay as they are
  return String(s == null ? "" : s).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
}

function inline(s) {
  return s
    .replace(/`([^`]+)`/g, '<code class="md-code">$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<span class="md-a">$1</span>');
}

function preBlock(text) {
  const body = esc(text).replace(/ {2}/g, " &nbsp;").replace(/\t/g, "&nbsp;&nbsp;&nbsp;&nbsp;").replace(/\n/g, "<br>");
  return `<div class="md-pre">${body}</div>`;
}

function md(text) {
  const out = [];
  String(text || "").split(/```/).forEach((part, i) => {
    if (i % 2 === 1) { out.push(preBlock(part.replace(/^[\w+-]*\n/, "").replace(/\n$/, ""))); return; }
    const lines = esc(part).split("\n");
    let para = [], list = null, table = [];
    const flushPara = () => { if (para.length) out.push(`<p class="md-p">${inline(para.join("<br>"))}</p>`); para = []; };
    const flushList = () => {
      if (list) out.push(`<${list.tag} class="md-list">${list.items.map((x) => `<li>${inline(x)}</li>`).join("")}</${list.tag}>`);
      list = null;
    };
    const flushTable = () => {
      if (!table.length) return;
      const rows = table.filter((r) => !/^\|?\s*:?-{2,}/.test(r));
      out.push('<table class="md-table">' + rows.map((r, ri) => "<tr>" + r.replace(/^\||\|$/g, "").split("|")
        .map((c) => `<${ri === 0 ? "th" : "td"} class="md-td">${inline(c.trim())}</${ri === 0 ? "th" : "td"}>`).join("") + "</tr>").join("") + "</table>");
      table = [];
    };
    for (const line of lines) {
      const h = line.match(/^(#{1,4})\s+(.*)/);
      const ul = line.match(/^\s*[-*]\s+(.*)/);
      const ol = line.match(/^\s*\d+[.)]\s+(.*)/);
      if (/^\s*\|.*\|\s*$/.test(line)) { flushPara(); flushList(); table.push(line.trim()); continue; }
      flushTable();
      if (h) { flushPara(); flushList(); out.push(`<div class="md-h">${inline(h[2])}</div>`); }
      else if (ul || ol) {
        flushPara();
        const tag = ul ? "ul" : "ol";
        if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
        list.items.push((ul || ol)[1]);
      } else if (!line.trim()) { flushPara(); flushList(); }
      else { flushList(); para.push(line); }
    }
    flushPara(); flushList(); flushTable();
  });
  return out.join("");
}

// Model / effort lists come as strings or {id, label}; a current value not in the list is kept.
function choices(items, value, emptyLabel) {
  const out = [];
  if (emptyLabel !== undefined) out.push({ id: "", label: emptyLabel });
  for (const it of items || []) out.push(typeof it === "string" ? { id: it, label: it } : { id: it.id, label: it.label || it.id });
  if (value && !out.some((o) => o.id === value)) out.push({ id: value, label: value });
  let index = out.findIndex((o) => o.id === (value || ""));
  if (index < 0) index = 0;
  return { list: out, labels: out.map((o) => o.label), index };
}

function toast(text, err) {
  wx.showToast({ title: String(text || "").slice(0, 60), icon: "none", duration: err ? 4000 : 2000 });
}

module.exports = {
  STATUS, AGENT, SURFACE, ORDER, MODES, MODE_HINT, BRAIN_COMMANDS, MAX_UPLOAD,
  ago, clock, tok, shortPath, clip, md, choices, toast,
};
