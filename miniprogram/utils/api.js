// HTTP calls to the gateway. The login token lives in storage; there are no cookies in a mini program.

const K_SERVER = "center.server";
const K_TOKEN = "center.token";

const server = () => wx.getStorageSync(K_SERVER) || "";
const token = () => wx.getStorageSync(K_TOKEN) || "";
const loggedIn = () => Boolean(server() && token());

function normalizeServer(url) {
  url = String(url || "").trim().replace(/\/+$/, "");
  if (url && !/^https?:\/\//i.test(url)) url = "https://" + url;
  return url;
}

let leaving = false;
function toLogin() {
  wx.removeStorageSync(K_TOKEN);
  if (leaving) return;
  leaving = true;
  require("./live").stop();
  wx.reLaunch({ url: "/pages/login/login", complete: () => (leaving = false) });
}

function raw(url, method, body, header) {
  return new Promise((resolve, reject) => {
    wx.request({
      url, method, header,
      data: body === undefined ? undefined : JSON.stringify(body),
      dataType: "json",
      timeout: 130000,
      success: (res) => resolve(res),
      fail: (e) => {
        const m = (e && e.errMsg) || "";
        reject(new Error(/timeout/i.test(m) ? "请求超时" : /domain list|合法域名/.test(m)
          ? "这个地址不在小程序的合法域名里（见 README 的小程序一节）" : "连不上网关：" + m.replace(/^request:fail ?/, "")));
      },
    });
  });
}

// GET when body is undefined, otherwise POST JSON. Resolves with the parsed body; rejects with Error(message).
async function call(path, body) {
  const res = await raw(server() + path, body === undefined ? "GET" : "POST", body,
    { "X-Center-Token": token(), "Content-Type": "application/json" });
  const data = res.data && typeof res.data === "object" ? res.data : {};
  if (res.statusCode === 401) { toLogin(); throw new Error("登录已过期"); }
  if (res.statusCode >= 400) throw new Error(data.error || `HTTP ${res.statusCode}`);
  return data;
}

function query(params) {
  return Object.keys(params).filter((k) => params[k] !== undefined && params[k] !== null)
    .map((k) => encodeURIComponent(k) + "=" + encodeURIComponent(params[k])).join("&");
}

async function login(url, password) {
  url = normalizeServer(url);
  if (!url) throw new Error("填一下网关地址");
  const res = await raw(url + "/login", "POST", { password, client: "miniprogram" }, { "Content-Type": "application/json" });
  const data = res.data && typeof res.data === "object" ? res.data : {};
  if (res.statusCode !== 200 || !data.token) {
    throw new Error(data.error || (res.statusCode === 200 ? "网关版本太旧，请先更新网关" : `HTTP ${res.statusCode}`));
  }
  wx.setStorageSync(K_SERVER, url);
  wx.setStorageSync(K_TOKEN, data.token);
}

async function logout() {
  await call("/logout", {}).catch(() => {});
  toLogin();
}

module.exports = { server, token, loggedIn, call, query, login, logout, toLogin, normalizeServer };
