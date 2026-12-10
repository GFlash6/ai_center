// The live connection: one WebSocket to the gateway's /api/ws, plus the shared session store.
// Pages subscribe with on(event, fn) and get: conn, sessions (list changed), upsert, snapshot, msgs, stream,
// nodes, redirect, alert.

const api = require("./api");
const { AGENT } = require("./util");

const store = {
  sessions: new Map(),
  config: null,
  connected: false,
  options: {},        // "node|agent" -> {models, efforts}
  cmdCache: {},       // agent -> slash commands seen from a live session
};

const handlers = {};
function on(ev, fn) {
  (handlers[ev] = handlers[ev] || []).push(fn);
  return () => { handlers[ev] = (handlers[ev] || []).filter((f) => f !== fn); };
}
function emit(ev, data) {
  for (const fn of (handlers[ev] || []).slice()) {
    try { fn(data); } catch (e) { console.error(ev, e); }
  }
}

let task = null, wanted = false, retry = 0, retryTimer = null, pingTimer = null, generation = 0;
const prevStatus = new Map(), prevPending = new Map();

async function loadConfig() {
  store.config = await api.call("/api/config");
  emit("nodes", store.config.nodes);
  return store.config;
}

async function open() {
  clearTimeout(retryTimer);
  if (!wanted || task) return;
  const gen = ++generation;
  try {
    await loadConfig();          // also sends us to the login page when the token has expired
  } catch (e) {
    if (gen === generation) schedule();
    return;
  }
  if (!wanted || gen !== generation || task) return;
  const url = api.server().replace(/^http/i, "ws") + "/api/ws?t=" + encodeURIComponent(api.token());
  const t = wx.connectSocket({ url, timeout: 15000, fail: () => {} });
  task = t;
  t.onOpen(() => {
    retry = 0;
    setConnected(true);
    clearInterval(pingTimer);
    pingTimer = setInterval(() => t.send({ data: '{"t":"ping"}', fail: () => {} }), 20000);
  });
  t.onMessage((m) => {
    let msg;
    try { msg = JSON.parse(m.data); } catch (e) { return; }
    handle(msg.ev, msg.d || {});
  });
  const down = () => {
    if (task !== t) return;
    task = null;
    clearInterval(pingTimer);
    setConnected(false);
    schedule();
  };
  t.onClose(down);
  t.onError(down);
}

function schedule() {
  clearTimeout(retryTimer);
  if (!wanted) return;
  retry = Math.min(retry + 1, 5);
  retryTimer = setTimeout(open, [0, 1000, 2000, 4000, 8000, 15000][retry]);
}

function setConnected(v) {
  if (store.connected === v) return;
  store.connected = v;
  emit("conn", v);
}

function start() {
  wanted = true;
  if (!task) open();
}

function pause() {
  wanted = false;
  clearTimeout(retryTimer);
  clearInterval(pingTimer);
  generation++;
  if (task) { const t = task; task = null; t.close({ code: 1000 }); }
  setConnected(false);
}

function stop() {
  pause();
  store.sessions.clear();
  store.config = null;
  store.options = {};
}

function watch(s) {
  const prev = prevStatus.get(s.key);
  const prevPend = prevPending.get(s.key) || 0;
  const pend = (s.pending || []).length;
  prevStatus.set(s.key, s.status);
  prevPending.set(s.key, pend);
  let text = "";
  if (pend > prevPend) text = "需要你确认：" + (s.pending[pend - 1].title || s.title);
  else if (!prev || prev === s.status) return;
  else if (s.status === "waiting") text = "需要你确认：" + s.title;
  else if (s.status === "failed") text = "任务失败：" + s.title;
  else if (prev === "busy" && (s.status === "idle" || s.status === "done") && s.agent !== "brain") text = "已完成：" + s.title;
  if (text) emit("alert", { key: s.key, text: `${AGENT[s.agent] || s.agent}｜${text}` });
}

function handle(ev, d) {
  if (ev === "snapshot") {
    store.sessions.clear();
    for (const s of d.sessions || []) {
      store.sessions.set(s.key, s);
      prevStatus.set(s.key, s.status);
      prevPending.set(s.key, (s.pending || []).length);
    }
    emit("sessions");
    emit("snapshot");
  } else if (ev === "upsert") {
    for (const s of d.sessions || []) {
      store.sessions.set(s.key, s);
      if (s.drv && s.drv.commands && s.drv.commands.length) store.cmdCache[s.agent] = s.drv.commands;
      watch(s);
    }
    emit("upsert", d.sessions || []);
    emit("sessions");
  } else if (ev === "remove") {
    for (const k of d.keys || []) store.sessions.delete(k);
    emit("sessions");
  } else if (ev === "nodes") {
    if (store.config) store.config.nodes = d.nodes || [];
    emit("nodes", d.nodes || []);
    emit("sessions");
  } else if (ev === "msgs" || ev === "stream" || ev === "redirect") {
    emit(ev, d);
  }
}

// Model and effort choices for an agent on a computer (cached).
async function options(agent, node) {
  const k = (node || "") + "|" + agent;
  if (!store.options[k]) {
    store.options[k] = await api.call("/api/options?" + api.query({ agent, node: node || "" })).catch(() => ({ models: [], efforts: [] }));
  }
  return store.options[k];
}

const nodeInfo = (id) => ((store.config && store.config.nodes) || []).find((n) => n.id === (id || "")) || null;

module.exports = { store, on, start, pause, stop, loadConfig, options, nodeInfo };
