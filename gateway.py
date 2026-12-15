#!/usr/bin/env python3
"""AI 中控台网关：跑在 VPS 上，把各台电脑汇总到一个网页，供手机等设备从公网访问。

    python3 gateway.py init --ip 1.2.3.4          # 生成证书和登录密码（只需一次）
    python3 gateway.py add-node desk --label 台式机  # 登记一台电脑，打印它要填的配置
    python3 gateway.py passwd                      # 改登录密码
    python3 gateway.py clawbot                     # 开启微信 ClawBot 入口，然后在网页上扫码
    python3 gateway.py feishu                      # 开启飞书入口，然后在网页上扫码创建机器人
    python3 gateway.py wechat --appid wx…          # 开启微信入口（会提示输入 appsecret）
    python3 gateway.py brain --model qwen4-max     # 开启调度大脑（API Key 默认读 DASHSCOPE_API_KEY）
    python3 gateway.py miniapp --domain mp.example.com --cert … --key …   # 给微信小程序开一个用正式证书的端口
    python3 gateway.py                             # 运行（默认 0.0.0.0:8443）
"""
from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import os
import re
import secrets
import signal
import ssl
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hub.gateway import Gateway, hash_password, serve, sha256  # noqa: E402

GW_DIR = os.environ.get("CENTER_GATEWAY_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gateway")
CFG = os.path.join(GW_DIR, "gateway.json")


def load() -> dict:
    try:
        with open(CFG, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        sys.exit("还没初始化：先运行 python3 gateway.py init --ip <VPS 公网 IP>")


def save(cfg: dict):
    os.makedirs(GW_DIR, mode=0o700, exist_ok=True)
    tmp = CFG + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG)


def openssl(*args: str):
    r = subprocess.run(["openssl", *args], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"openssl 出错：{r.stderr.strip()}")


OPENSSL_CNF = """[req]
distinguished_name = dn
prompt = no
[dn]
CN = placeholder
[v3_ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
"""


def make_certs(ips: list[str]):
    """A private CA (install it on the phone once) and a server certificate for the VPS's IP.

    Uses its own minimal OpenSSL config: the system default adds extensions of its own, and with
    OpenSSL 1.1.1 that gives the CA a duplicate basicConstraints, which OpenSSL 3 clients reject.
    """
    ca_key, ca_crt = os.path.join(GW_DIR, "ca.key"), os.path.join(GW_DIR, "ca.crt")
    key, crt = os.path.join(GW_DIR, "server.key"), os.path.join(GW_DIR, "server.crt")
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    with tempfile.TemporaryDirectory() as tmp:
        cnf, csr, ext = os.path.join(tmp, "req.cnf"), os.path.join(tmp, "s.csr"), os.path.join(tmp, "ext.cnf")
        with open(cnf, "w") as f:
            f.write(OPENSSL_CNF)
        if not os.path.exists(ca_crt):
            openssl("req", "-x509", "-config", cnf, "-extensions", "v3_ca", *ec, "-keyout", ca_key, "-out", ca_crt,
                    "-days", "3650", "-sha256", "-subj", "/CN=Agent Center Private CA")
        with open(ext, "w") as f:
            f.write("subjectAltName=" + ",".join(f"IP:{ip}" for ip in ips) + "\n"
                    "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                    "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
        openssl("req", "-new", "-config", cnf, *ec, "-keyout", key, "-out", csr, "-subj", f"/CN={ips[0]}")
        # iOS refuses server certificates from a private CA that are valid for more than 825 days
        openssl("x509", "-req", "-in", csr, "-CA", ca_crt, "-CAkey", ca_key, "-CAcreateserial",
                "-out", crt, "-days", "825", "-sha256", "-extfile", ext)
    for p in (ca_key, key):
        os.chmod(p, 0o600)


def ask_password() -> str:
    env = os.environ.get("CENTER_GATEWAY_PASSWORD")
    if env:                     # non-interactive setup
        if len(env) < 10:
            sys.exit("CENTER_GATEWAY_PASSWORD 至少 10 位")
        return env
    while True:
        pw = getpass.getpass("设置网页登录密码（至少 10 位）：")
        if len(pw) < 10:
            print("太短了")
            continue
        if getpass.getpass("再输一次：") != pw:
            print("两次不一样")
            continue
        return pw


def cmd_init(a):
    try:
        ips = [str(ipaddress.ip_address(x)) for x in a.ip]
    except ValueError as e:
        sys.exit(f"IP 不对：{e}")
    os.makedirs(GW_DIR, mode=0o700, exist_ok=True)
    cfg = {}
    if os.path.exists(CFG):
        cfg = load()
    make_certs(ips + ([] if "127.0.0.1" in ips else ["127.0.0.1"]))
    cfg.update(listen=a.listen, port=a.port, public=f"{ips[0]}:{a.port}")
    cfg.setdefault("nodes", {})
    if not cfg.get("password"):
        cfg["password"] = hash_password(ask_password())
    save(cfg)
    print(f"\n已初始化：{GW_DIR}\n"
          f"  手机先装证书：https://{ips[0]}:{a.port}/ca.crt （第一次会提示不安全，继续即可；装完后不再提示）\n"
          f"  下一步登记电脑：python3 gateway.py add-node <名字> --label <显示名>")


def cmd_add_node(a):
    cfg = load()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", a.name):
        sys.exit("节点名只能用小写字母、数字和 -，例如 desk、win-pc")
    token = secrets.token_urlsafe(32)
    cfg.setdefault("nodes", {})[a.name] = {"label": a.label or a.name, "token": sha256(token)}
    save(cfg)
    uplink = {"url": f"wss://{cfg['public']}/node", "node": a.name, "token": token, "ca": "ca.crt",
              "label": a.label or a.name, "allow_dirs": ["~"], "max_mode": "full"}
    print(f"已登记「{a.label or a.name}」。网关正在运行的话要重启一下才生效。\n\n"
          f"那台电脑的配置目录：用安装包装的在 ~/.config/agent-center/（Linux）或 %APPDATA%\\AgentCenter\\（Windows），"
          f"直接用源码跑的在 center/data/。启动时第一行也会显示。\n"
          f"  1. 把 {os.path.join(GW_DIR, 'ca.crt')} 复制到配置目录，文件名 ca.crt\n"
          f"  2. 在配置目录的 config.json 里加上（令牌只显示这一次）：\n\n"
          + json.dumps({"uplink": uplink}, ensure_ascii=False, indent=2))


def cmd_remove_node(a):
    cfg = load()
    if (cfg.get("nodes") or {}).pop(a.name, None) is None:
        sys.exit("没有这个节点")
    save(cfg)
    print("已删除，重启网关后生效")


def cmd_passwd(_):
    cfg = load()
    cfg["password"] = hash_password(ask_password())
    save(cfg)
    sessions = os.path.join(GW_DIR, "sessions.json")
    if os.path.exists(sessions):
        os.remove(sessions)       # log every browser out
    print("已修改，所有浏览器需要重新登录（重启网关后生效）")


def cmd_brain(a):
    cfg = load()
    b = cfg.setdefault("brain", {})
    if a.off:
        b["enabled"] = False
    else:
        b["enabled"] = True
        for k, v in (("model", a.model), ("base_url", a.base_url), ("api_key_env", a.key_env), ("max_mode", a.max_mode)):
            if v:
                b[k] = v
        if a.key_stdin:
            b["api_key"] = sys.stdin.readline().strip()
        elif a.key:
            b["api_key"] = getpass.getpass("API Key（输入时不显示）：").strip()
    save(cfg)
    from hub.brain import DEFAULTS
    eff = {**DEFAULTS, **b}
    print(f"大脑{'已关闭' if a.off else '已开启'}：模型 {eff['model']}，接口 {eff['base_url']}，"
          f"Key 来自 {'gateway.json' if eff.get('api_key') else '环境变量 ' + eff['api_key_env']}，最高模式 {eff['max_mode']}。重启网关后生效。")


def cmd_wechat(a):
    cfg = load()
    w = cfg.setdefault("wechat", {})
    if a.off:
        w["enabled"] = False
        save(cfg)
        print("微信入口已关闭，重启网关后生效")
        return
    w["enabled"] = True
    if a.appid:
        w["appid"] = a.appid
    if a.secret_stdin:
        w["secret"] = sys.stdin.readline().strip()
    elif a.appid or not w.get("secret"):
        w["secret"] = getpass.getpass("appsecret（输入时不显示）：").strip()
    if a.port:
        w["port"] = a.port
    if a.unbind:
        w["openids"] = []
    if not w.get("token"):
        w["token"] = secrets.token_hex(16)            # 3-32 letters and digits, as the account page requires
    if a.rebind or a.unbind or (not w.get("openids") and not w.get("bind_code")):
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        w["bind_code"] = "".join(secrets.choice(alphabet) for _ in range(8))
        w["bind_fails"] = 0
    save(cfg)
    ip, port = cfg.get("public", "").split(":")[0], int(w.get("port", 80))
    print(f"""微信入口已开启（重启网关后生效）。在测试号页面「接口配置信息」里填：
  URL：   http://{ip}{'' if port == 80 else ':' + str(port)}/wechat
  Token： {w['token']}
安全组要放行 TCP {port}。""")
    if w.get("bind_code"):
        print(f"然后用微信扫码关注测试号，发送：绑定 {w['bind_code']}")
    print(f"已绑定 {len(w.get('openids') or [])} 个微信号。")


def cmd_clawbot(a):
    cfg = load()
    cb = cfg.setdefault("clawbot", {})
    cb["enabled"] = not a.off
    if a.off:
        for k in ("token", "bot_id", "owner"):
            cb.pop(k, None)
    save(cfg)
    print("微信 ClawBot 已" + ("关闭并清除登录" if a.off else "开启：重启网关后，在网页右上角「微信」里扫码连接") + "。")


def cmd_feishu(a):
    cfg = load()
    f = cfg.setdefault("feishu", {})
    if a.off:
        f["enabled"] = False
        save(cfg)
        print("飞书入口已关闭（凭据保留），重启网关后生效")
        return
    f["enabled"] = True
    if a.app_id:
        f["app_id"] = a.app_id.strip()
        f.pop("owner", None)
        f["app_secret"] = (sys.stdin.readline() if a.secret_stdin else getpass.getpass("App Secret（输入时不显示）：")).strip()
    if a.lark is not None:
        f["domain"] = "lark" if a.lark else "feishu"
    if a.rebind:
        f.pop("owner", None)
        f.pop("bind_code", None)
    from hub.feishu import credentials, new_bind_code
    app_id, secret = credentials(f)
    if app_id and secret and not f.get("owner") and not f.get("bind_code"):
        f["bind_code"], f["bind_fails"] = new_bind_code(), 0
    save(cfg)
    if not (app_id and secret):
        print("飞书入口已开启：重启网关后，在网页右上角「飞书」里扫码，飞书会自动创建机器人。\n"
              "已有自建应用的话也可以：python3 gateway.py feishu --app-id cli_xxx（会提示输入 App Secret），"
              "或设置环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET。")
        return
    src = "gateway.json" if f.get("app_id") else "环境变量"
    print(f"飞书入口已开启，应用 {app_id}（凭据来自{src}）。重启网关后生效。")
    if f.get("owner"):
        print("已绑定主人。换人用 --rebind。")
    else:
        print(f"还没绑定：在飞书里私聊这个机器人，发送「绑定 {f['bind_code']}」。")


def cmd_miniapp(a):
    cfg = load()
    m = cfg.setdefault("miniapp", {})
    if a.off:
        m["enabled"] = False
        save(cfg)
        print("小程序端口已关闭，重启网关后生效")
        return
    for k, v in (("domain", a.domain), ("cert", a.cert), ("key", a.key), ("port", a.port)):
        if v:
            m[k] = os.path.abspath(v) if k in ("cert", "key") else v
    missing = [k for k in ("domain", "cert", "key") if not m.get(k)]
    if missing:
        sys.exit("还缺：" + "、".join("--" + k for k in missing))
    for k in ("cert", "key"):
        if not os.access(m[k], os.R_OK):
            sys.exit(f"读不了 {m[k]}：网关用哪个用户运行，就要让哪个用户能读证书和私钥")
    m["enabled"] = True
    m.setdefault("port", 443)
    save(cfg)
    url = f"{m['domain']}{'' if int(m['port']) == 443 else ':' + str(m['port'])}"
    print(f"小程序端口已开启：{m['port']}（重启网关后生效，安全组要放行这个端口）。\n"
          f"在微信公众平台「开发管理 → 开发设置 → 服务器域名」里填：\n"
          f"  request 合法域名：https://{url}\n  socket 合法域名：wss://{url}\n"
          f"小程序登录页的「网关地址」填 https://{url}")


def cmd_run(a):
    sys.stdout.reconfigure(line_buffering=True, errors="replace")
    cfg = load()
    host, port = a.listen or cfg.get("listen", "0.0.0.0"), a.port or cfg.get("port", 8443)
    cert = os.path.join(GW_DIR, "server.crt")
    gw = Gateway(cfg, GW_DIR)
    b = cfg.get("brain") or {}
    if b.get("enabled"):
        from hub.brain import Brain
        gw.brain = Brain(gw, b, GW_DIR)
        if not gw.brain.llm.key:
            print(f"大脑：没有 API Key（环境变量 {gw.brain.cfg['api_key_env']} 为空，也没有用 brain --key 保存）")
    httpd = serve(gw, host, port, None if a.no_tls else cert, None if a.no_tls else os.path.join(GW_DIR, "server.key"))
    if gw.brain:
        print(f"大脑：{gw.brain.cfg['model']} @ {gw.brain.cfg['base_url']}")
    cb = cfg.get("clawbot") or {}
    if cb.get("enabled") and gw.brain:
        from hub.clawbot import ClawBot, qr_svg
        gw.clawbot = ClawBot(gw.brain, cb, lambda: save(cfg), GW_DIR)
        print("微信 ClawBot：" + ("有登录记录，正在连接（失效的话日志会提示重新扫码）" if cb.get("token") else "未连接，在网页右上角「微信」里扫码")
              + ("" if qr_svg("x") else "（没装 qrencode，二维码只能显示成链接）"))
    env_app = bool(os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET"))
    fc = cfg.get("feishu") or {}
    if gw.brain and (fc.get("enabled") or (fc.get("enabled") is None and env_app)):
        from hub.feishu import Feishu
        fc = cfg.setdefault("feishu", fc)
        gw.feishu = Feishu(gw.brain, fc, lambda: save(cfg), GW_DIR)
        st = gw.feishu.login_status()
        print("飞书：" + ("未创建机器人，在网页右上角「飞书」里扫码" if not st["hasApp"] else
                          "正在连接" + ("" if st["bound"] else f"；还没绑定，私聊机器人发送「绑定 {st['bindCode']}」")))
    w = cfg.get("wechat") or {}
    if w.get("enabled"):
        if not gw.brain:
            print("微信：没开启大脑，微信入口不启动")
        else:
            from hub.gateway import TLSServer, make_wechat_handler
            from hub.wechat import WeChat
            wc = WeChat(gw.brain, w, lambda: save(cfg))
            wport = int(w.get("port", 80))
            whttpd = TLSServer((host, wport), make_wechat_handler(wc), None)
            threading.Thread(target=whttpd.serve_forever, daemon=True, name="wechat").start()
            print(f"微信：回调 http://{cfg.get('public', '').split(':')[0]}{'' if wport == 80 else ':' + str(wport)}/wechat，"
                  f"已绑定 {len(w.get('openids') or [])} 个微信号" + ("，有待用的绑定码" if w.get("bind_code") else ""))
    m = cfg.get("miniapp") or {}
    if m.get("enabled"):
        try:
            mhttpd = serve(gw, host, int(m.get("port", 443)), m["cert"], m["key"], reload=True)
        except (OSError, ssl.SSLError, KeyError) as e:
            print(f"小程序端口没有启动：{e}")
        else:
            threading.Thread(target=mhttpd.serve_forever, daemon=True, name="miniapp").start()
            print(f"小程序：https://{m.get('domain')}{'' if int(m.get('port', 443)) == 443 else ':' + str(m['port'])}")
    print(f"网关已启动：{'http' if a.no_tls else 'https'}://{cfg.get('public') if host in ('0.0.0.0', '::') else host + ':' + str(port)}"
          f"  节点：{', '.join(gw.nodes) or '（还没有，用 add-node 登记）'}")
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description="AI 中控台网关")
    ap.add_argument("--listen", help="监听地址，默认 0.0.0.0")
    ap.add_argument("--port", type=int, help="端口，默认 8443")
    ap.add_argument("--no-tls", action="store_true", help="不用 TLS（只用于本机测试）")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("init", help="生成证书和登录密码")
    p.add_argument("--ip", action="append", required=True, help="VPS 公网 IP，可写多次")
    p.add_argument("--listen", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8443)
    p = sub.add_parser("add-node", help="登记一台电脑")
    p.add_argument("name")
    p.add_argument("--label")
    p = sub.add_parser("remove-node", help="删除一台电脑")
    p.add_argument("name")
    sub.add_parser("passwd", help="修改登录密码")
    p = sub.add_parser("brain", help="开启或设置调度大脑")
    p.add_argument("--model", help="模型名，默认 qwen4-max")
    p.add_argument("--base-url", help="OpenAI 兼容接口地址，默认阿里云百炼")
    p.add_argument("--key-env", help="从哪个环境变量读 API Key，默认 DASHSCOPE_API_KEY")
    p.add_argument("--key", action="store_true", help="输入 API Key 存进 gateway.json（不用环境变量时）")
    p.add_argument("--key-stdin", action="store_true", help="同上，但从标准输入读一行（用于脚本）")
    p.add_argument("--max-mode", choices=["readonly", "ask", "auto", "full"], help="大脑派任务最高能用的权限模式，默认 full")
    p.add_argument("--off", action="store_true", help="关闭大脑")
    p = sub.add_parser("clawbot", help="开启微信 ClawBot 入口（扫码连接，不用开端口）")
    p.add_argument("--off", action="store_true", help="关闭并清除登录")
    p = sub.add_parser("feishu", help="开启飞书入口（网页上扫码创建机器人，或填已有自建应用的凭据；不用开端口）")
    p.add_argument("--app-id", help="已有自建应用的 App ID（会提示输入 App Secret）")
    p.add_argument("--secret-stdin", action="store_true", help="从标准输入读 App Secret（用于脚本）")
    p.add_argument("--lark", action="store_true", default=None, help="国际版 Lark")
    p.add_argument("--rebind", action="store_true", help="生成新的绑定码，换一个人绑定")
    p.add_argument("--off", action="store_true", help="关闭飞书入口")
    p = sub.add_parser("miniapp", help="给微信小程序开一个用正式证书（域名、已备案）的端口")
    p.add_argument("--domain", help="小程序里配置的域名，例如 mp.example.com")
    p.add_argument("--cert", help="证书链文件，例如 /etc/letsencrypt/live/<域名>/fullchain.pem")
    p.add_argument("--key", help="私钥文件，例如 /etc/letsencrypt/live/<域名>/privkey.pem")
    p.add_argument("--port", type=int, help="端口，默认 443")
    p.add_argument("--off", action="store_true", help="关闭小程序端口")
    p = sub.add_parser("wechat", help="开启或设置微信入口（公众号或接口测试号）")
    p.add_argument("--appid", help="appID")
    p.add_argument("--secret-stdin", action="store_true", help="从标准输入读 appsecret（用于脚本）")
    p.add_argument("--port", type=int, help="回调端口，默认 80（微信只接受 80 或 443）")
    p.add_argument("--rebind", action="store_true", help="生成新的绑定码，再绑定一个微信号")
    p.add_argument("--unbind", action="store_true", help="解除所有已绑定的微信号，并生成新的绑定码")
    p.add_argument("--off", action="store_true", help="关闭微信入口")
    a = ap.parse_args()
    {"init": cmd_init, "add-node": cmd_add_node, "remove-node": cmd_remove_node, "passwd": cmd_passwd,
     "brain": cmd_brain, "wechat": cmd_wechat, "miniapp": cmd_miniapp, "clawbot": cmd_clawbot, "feishu": cmd_feishu}.get(a.cmd, cmd_run)(a)


if __name__ == "__main__":
    main()
