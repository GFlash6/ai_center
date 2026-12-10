const api = require("../../utils/api");
const live = require("../../utils/live");

Page({
  data: { server: "", password: "", error: "", busy: false },

  onLoad() {
    this.setData({ server: api.server() });
  },

  onServer(e) { this.setData({ server: e.detail.value }); },
  onPassword(e) { this.setData({ password: e.detail.value }); },

  async submit() {
    if (this.data.busy) return;
    if (!this.data.password) return this.setData({ error: "填一下密码" });
    this.setData({ busy: true, error: "" });
    try {
      await api.login(this.data.server, this.data.password);
      live.start();
      wx.reLaunch({ url: "/pages/index/index" });
    } catch (e) {
      this.setData({ error: e.message, busy: false });
    }
  },
});
