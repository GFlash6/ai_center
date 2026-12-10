const api = require("./utils/api");
const live = require("./utils/live");

App({
  onLaunch() {
    // a session needs you: buzz and say so, unless you are already looking at it
    live.on("alert", (a) => {
      if (wx.getStorageSync("center.alerts") === "off") return;
      const pages = getCurrentPages();
      const top = pages[pages.length - 1];
      if (top && top.route === "pages/session/session" && top.key === a.key) return;
      wx.vibrateShort({ type: "heavy" });
      wx.showToast({ title: a.text.slice(0, 28), icon: "none", duration: 2500 });
    });
  },
  onShow() {
    if (api.loggedIn()) live.start();
  },
  onHide() {
    live.pause();     // WeChat suspends a hidden mini program; reconnect fresh when it comes back
  },
});
