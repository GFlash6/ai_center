# AI 中控台

在一个网页里实时查看本机所有 AI Agent 的会话，并直接指挥它们：下发任务、逐字看输出、批准或拒绝操作、中途打断或插话、切换模型和推理强度、附带图片和文件、查看用量和费用。

```bash
./start.sh                      # 启动并打开 http://127.0.0.1:8790
python3 center.py --port 9000   # 换端口
```

只用 Python 标准库，不需要 pip 安装。服务只监听 127.0.0.1。

有好几台电脑、想用手机看和管？在 VPS 上跑一个网关，各台电脑主动连上去，见下面的[多台电脑和手机](#多台电脑和手机)。

## 安装包（个人电脑）

不想装 Python 也可以用安装包，里面自带 Python 3.14。这些包只含个人电脑这一端，不含网关。

| 系统 | 文件 | 安装 |
| --- | --- | --- |
| Debian / Ubuntu 等，x86_64 | `agent-center_<版本>_amd64.deb` | `sudo apt install ./agent-center_<版本>_amd64.deb` |
| Debian / Ubuntu / 树莓派 OS 等，ARM64 | `agent-center_<版本>_arm64.deb` | 同上 |
| 其他 Linux，x86_64 / ARM64 | `agent-center-<版本>-linux-<架构>.tar.gz` | 解压后运行 `./install.sh`，不需要 root，装到 `~/.local` |
| Windows 10/11 x64 | `AgentCenter-<版本>-windows-x64-setup.exe` | 双击安装，不需要管理员权限 |

装好之后：

- **Linux**：点桌面图标「AI 中控台」会启动后台服务，再打开页面，关掉浏览器也不会停。在终端里运行 `agent-center --open` 则是在前台运行。想在后台常驻，就执行 `systemctl --user enable --now agent-center`，每个用户执行一次，不要加 sudo。没有桌面、不登录也要一直运行的机器，再执行 `sudo loginctl enable-linger $USER`。升级后执行 `systemctl --user restart agent-center`。
- **Windows**：从开始菜单打开「AI 中控台」。运行时有一个最小化的窗口，关掉这个窗口就是退出。安装时可以勾选「登录 Windows 时自动在后台启动」。卸载在「设置 → 应用」里。
- **配置目录**：安装版不把配置放在程序旁边，而是放在这里：Linux 是 `~/.config/agent-center/`，Windows 是 `%APPDATA%\AgentCenter\`。下文说的 `data/config.json`、`data/ca.crt`，安装版都放到这个目录。启动时第一行会显示配置目录的位置。
- 用后台服务运行时 PATH 很短，可能找不到装在别处的 `claude`、`codex`。这时在 `config.json` 的 `bins` 里写上它们的完整路径。

自己打包，在 Linux 上执行（需要 curl、dpkg-deb；Windows 安装程序要用 makensis，本机没有时用 Docker）：

```bash
packaging/build.sh                    # 全部，产物在 dist/
packaging/build.sh linux-arm64        # 只打一种：linux-x64 / linux-arm64 / windows
```

## 怎么连接各个 Agent

| Agent | 看会话（被动读取） | 指挥会话（中控常驻连接） |
| --- | --- | --- |
| Claude Code | `~/.claude/projects/*/*.jsonl`，`~/.claude/sessions/<pid>.json` | `claude -p --input-format stream-json`，SDK 控制协议 |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl` | `codex app-server`（JSON-RPC） |
| Antigravity | `agy acp` 的 `session/list` 和 `session/load` | `agy acp`（Agent Client Protocol） |

- **看**：IDE 和终端里的会话都能看到，中控不改动任何配置或 hook。
- **指挥**：给会话发第一条消息时，中控会给它开一个常驻进程（列表里标"中控"）。进程空闲 15 分钟后自动关闭，下次发消息再自动接回同一个会话。

## 功能

| 功能 | Claude Code | Codex | Antigravity |
| --- | --- | --- | --- |
| 逐字输出 | ✓ | ✓ | ✓ |
| 权限确认（允许 / 拒绝 / 总是允许） | ✓ 含 AskUserQuestion 问答、计划审批 | ✓ 命令、改文件、额外权限、提问 | ✓ |
| 打断 | ✓ | ✓ | ✓ |
| 运行中插话 | ✓（排在当前步骤之后） | ✓（`turn/steer`，并入当前这一轮） | 先打断再发送 |
| 切换模型 | ✓ 随时 | ✓ 下一轮生效 | ✓ |
| 推理强度 | ✓（空闲时切换，会自动重开同一会话） | ✓ 下一轮生效 | ✓ |
| 图片附件 | ✓ | ✓ | ✓ |
| 文件附件 | 以本机路径告诉 Agent | 同左 | 以资源链接发送 |
| 用量 | 上下文、输入、输出、**费用** | 上下文 / 窗口、输入（含缓存）、输出 | 上下文 / 窗口、输入、输出 |
| 斜杠命令 | 中控命令 + Claude 自带的全部命令 | 中控命令 | 中控命令 + Antigravity 自带命令 |

每一轮结束后，对话里会加一行小结：耗时、输入、输出，Claude 还有这一轮的费用。

**Markdown 文档**：

- 对话里你的消息和 Agent 的回复、计划审批，都按 Markdown 显示，支持标题、列表（含嵌套和待办）、表格、引用、代码块、链接。
- 消息里出现的 `.md` 路径会变成链接，比如 `docs/设计.md`、`/home/me/report.md`。相对路径按会话的工作目录算。工具调用那一行如果写的是 `.md` 文件，右边会多一个「📄 文件名」按钮。
- 点开后在文档查看器里排版显示。可以切换「源码」、复制、刷新；文档里链到的其他 `.md` 也能接着点开，用「‹」返回。
- 也可以点会话上方的「📄 看文档」，输入任意路径打开。其他文本文件按原样显示，单个文件最大 2 MB。
- 本机网页可以看任何目录，但密钥、配置类文件除外。经过网关只能看那台电脑 `allow_dirs` 里的文件。

**中控命令**（输入框里打 `/` 会弹出补全）：

| 命令 | 作用 |
| --- | --- |
| `/model <名称>` | 切换模型 |
| `/effort <强度>` | 切换推理强度 |
| `/mode readonly\|ask\|auto\|full` | 切换权限模式 |
| `/compact` | 压缩上下文 |
| `/clear` | 用同样的目录和设置开一个新会话 |
| `/stop` | 打断当前这一轮 |
| `/usage` | 在对话里显示用量 |

Claude 和 Antigravity 自己的命令原样转给它们。

**权限模式**：

| 模式 | Claude Code | Codex | Antigravity |
| --- | --- | --- | --- |
| 只读 | `plan` | 只读沙箱，越权时来问 | `plan` |
| 需确认（默认） | `default`，每次改文件、跑命令前都来问 | `untrusted` + 工作区沙箱 | `default` |
| 自动编辑 | `acceptEdits` | `on-request` + 工作区沙箱 | `accept-edits` |
| 完全放行 | `bypassPermissions` | `never` + 不用沙箱 | `auto`，其余请求由中控自动允许 |

## 和 IDE 同时用

- 会话在 IDE 里**正在运行或等确认**时，中控不让你发消息。IDE 里的确认请求只能在 IDE 里处理。
- 会话在 IDE 里**打开着但空闲**时可以发：中控在后台接着同一个会话写，IDE 面板不会自动刷新。

## 命令行程序的位置

自动查找，优先使用 VS Code 插件自带的版本（比 PATH 上的新）：

- Claude：`~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude`
- Codex：`~/.vscode/extensions/openai.chatgpt-*/bin/linux-x86_64/codex`（PATH 上的 `codex` 0.117 读不了现在的 `config.toml`）
- Antigravity：`~/.gemini/bin/agy`（`~/.local/bin/agy` 是旧版）

Windows 上找的是同样位置的 `.exe`（Codex 在 `bin/windows-x86_64/` 下）。找不到时用下面的 `bins` 手动指定；尽量指向 `.exe`，不要用 npm 装的 `.cmd` 包装脚本。

要指定程序或给子进程加环境变量，建 `data/config.json`：

```json
{
  "bins": { "claude": "/path/to/claude" },
  "env":  { "HTTPS_PROXY": "http://127.0.0.1:17897" }
}
```

排查问题时，可以设置 `CENTER_DEBUG=/某个/日志文件` 再启动。中控和各个 Agent 之间的每一行收发都会记到这个文件里。

## 多台电脑和手机

```text
手机浏览器 ──HTTPS──▶ VPS：gateway.py（登录、汇总、转发）◀──WSS── 每台电脑：center.py（节点）
```

每台电脑照常运行 `center.py`，本机网页 `127.0.0.1:8790` 也照常能用。配置了 `uplink` 的电脑会**主动连到** VPS，家里不用开端口、不用公网 IP。VPS 上的网页把所有电脑的会话汇总在一起：每张卡片标着是哪台电脑，可以按电脑筛选，下发任务时先选电脑。电脑关机或睡眠时，它的会话还在列表里，标成离线；重新联网后自动接上。

### 1. VPS（网关）

需要 Python 3.8+ 和 openssl。安全组或防火墙放行 TCP 8443。系统自带的 Python 太旧时（比如 Alibaba Cloud Linux 3 自带 3.6），装一个新的：`dnf install -y python3.11`，下面的命令和 service 文件里改用 `python3.11`。

```bash
git clone … /opt/center && cd /opt/center
python3 gateway.py init --ip <VPS公网IP>      # 生成私有 CA 和证书，设置登录密码
python3 gateway.py add-node desk --label 台式机   # 每台电脑登记一次，打印它要用的配置（令牌只显示这一次）
python3 gateway.py add-node win-pc --label Win电脑
python3 gateway.py                            # 运行；长期运行用 deploy/center-gateway.service
```

没有域名也可以用：证书直接签给 IP，用的是自己生成的 CA，**不需要备案**。其他命令：`remove-node <名字>` 吊销一台电脑，`passwd` 改密码（所有浏览器会被登出）。

### 2. 每台电脑（节点）

1. 把 VPS 上的 `data/gateway/ca.crt` 复制到这台电脑的 `center/data/ca.crt`（安装版放到[配置目录](#安装包个人电脑)）。
2. 把 `add-node` 打印的那段配置并入 `center/data/config.json`（安装版同样放到配置目录）：

   ```json
   {
     "uplink": {
       "url": "wss://<VPS公网IP>:8443/node",
       "node": "desk",
       "token": "……",
       "ca": "ca.crt",
       "label": "台式机",
       "allow_dirs": ["~/projects", "~/center"],
       "max_mode": "full"
     }
   }
   ```

3. 重启 `center.py`（Windows 上双击 `start-windows.bat`；安装版重启 `agent-center` 或开始菜单里的「AI 中控台」）。日志里出现 `[网关] 已连接` 就好了。

`allow_dirs` 和 `max_mode` 是**这台电脑自己的底线**，网关和网页都改不了：

| 设置 | 作用 | 默认 |
| --- | --- | --- |
| `allow_dirs` | 从网关来的任务只能在这些目录里开；不在这些目录里的已有会话，从网关也不能发消息；大脑往微信发文件时，也只能取这些目录里的文件（密钥和配置类文件除外） | `["~"]` |
| `max_mode` | 从网关来的任务最高能用到的权限模式；`/mode` 命令同样受限 | `full`（新会话默认也是“完全放行”；想收紧就改成 `auto` / `ask` / `readonly`） |

### 3. 手机

1. 用手机浏览器打开 `https://<VPS公网IP>:8443/ca.crt`，第一次会提示不安全，继续，下载证书。
2. 安装并信任证书：
   - iPhone：设置 → 已下载描述文件 → 安装；再到 设置 → 通用 → 关于本机 → 证书信任设置，打开它。
   - Android：设置 → 安全 → 加密与凭据 → 安装证书 → CA 证书。
3. 打开 `https://<VPS公网IP>:8443`，输入密码登录（30 天内免登录）。可以“添加到主屏幕”当 App 用。

### 4. 调度大脑（可选）

在网关上开启后，列表最上面会固定一个「大脑」会话。你用自然语言跟它说要做什么，它会：
1. 查各台电脑的会话，选电脑、Agent 和目录；
2. 新开会话派活，或者接着已有会话继续；
3. 自动关注这些会话：完成、失败或需要你确认时，它会收到通知，读结果后用两三句话告诉你。

```bash
python3 gateway.py brain                       # 开启，默认 qwen4-max（阿里云百炼），Key 读环境变量 DASHSCOPE_API_KEY
python3 gateway.py brain --key                 # 改为把 Key 存进 gateway.json（不想用环境变量时）
python3 gateway.py brain --model qwen3.8-max   # 换模型；任何 OpenAI 兼容接口都行：--base-url …
python3 gateway.py brain --off                 # 关闭
```

改完要重启网关。用 systemd 跑时，环境变量写进 service 的 `Environment=DASHSCOPE_API_KEY=…`，或者直接用 `--key`。

大脑能做和不能做的：

| 能 | 不能 |
| --- | --- |
| 列出、读取各电脑的会话 | 批准任何权限请求（只能提醒你去点） |
| 新开会话、给会话发消息、打断（默认「完全放行」，超不过每台电脑自己的上限） | 超过 `brain.max_mode` 或电脑自己的上限 |
| 关注会话，完成后汇报 | 发 `/mode`、`/clear` 等命令（只能发 `/compact` `/stop` `/usage`） |
| 把某台电脑上的 Markdown 文档直接显示给你：网页里排版显示，飞书按 Markdown，微信转成纯文本。文档内容不经过模型 | |

它没有执行命令的工具，所有操作都经过网关，和网页一样受每台电脑本地策略的限制。

它的对话里可以用 `/clear`（清空对话和关注列表）和 `/stop`（打断）。对话保存在 `data/gateway/brain.json`，网关重启后接着聊。

注意：大脑工作时，会把会话标题、目录和 Agent 回复的摘要发给模型平台。每轮结束后会显示用了多少 token。

### 5. 微信 ClawBot（推荐的微信入口）

在微信里给 ClawBot 发消息，就是在跟大脑说话。大脑的回复会发到微信；任务完成或需要你确认时的汇报，也会发到微信。网页上聊的内容不会推到微信。

```bash
cd /opt/center && sudo -u center python3.11 gateway.py clawbot && systemctl restart center-gateway
```

然后在电脑上打开网页，点右上角「微信」→「扫码连接」，用手机微信扫码并确认。不用开端口，也不用申请任何账号。登录失效时，在同一处重新扫码即可。二维码由 VPS 上的 `qrencode` 生成，没装的话会显示成链接。

- 可以打字，也可以发语音（微信会把语音转成文字）。发「停」打断大脑，发「清空」清空它的对话。
- 微信不显示 Markdown，回复会转成纯文本：标题显示成【标题】，列表显示成 •，表格的每一行变成一行「列名：值」。说"给我看看台式机上的 README.md"，大脑会把文档转成文字发来，太长时只发前 6000 字。
- **图片和文件**（单个不超过 25 MB）：
  - **从微信发给电脑**：先发截图，再发一句"让台式机上的 Claude 看看这个报错"。大脑会把图片作为附件交给那个 Agent。大脑本身看不到图片内容，只负责转交。收到的附件在网关上保留 7 天。
  - **从电脑发到微信**：比如"把刚生成的报告发我"，大脑会从那台电脑取文件发到微信。图片显示为图片，其他格式显示为文件。只能取那台电脑 `allow_dirs` 里的文件；看起来像密钥或配置的文件（`.ssh`、`.env`、`*.pem`、`*.key`、`config.json` 等）一律不给。
  - 加解密用的是 VPS 上的 `openssl` 命令。
- 只有扫码的那个微信号发的消息会被处理，别人发的一律忽略。
- 实现方式：网关直接实现了腾讯给 OpenClaw 用的微信渠道协议，所以不用装 OpenClaw 和 Node。请求里如实声明自己是 `AgentCenter/1.0`。**这不是官方支持的客户端**：腾讯随时可能改协议或限制使用，到时候换用下面的测试号。
- 关闭：`sudo -u center python3.11 gateway.py clawbot --off`，会同时清除登录。

### 5b. 飞书（通知和对话的第二通道）

用法和微信 ClawBot 一样，但飞书**没有"每条消息最多回 10 条"的限制**，适合收任务通知。微信和飞书可以同时开：你从哪边说话，回复就回到哪边；任务完成、失败、需要确认的通知两边都会推送。

```bash
cd /opt/center && sudo -u center python3.11 gateway.py feishu && systemctl restart center-gateway
```

然后打开网页，点右上角「飞书」→「扫码创建机器人」，用飞书 App 扫码，按提示创建。飞书会自动建好一个自建应用机器人，网关拿到它的凭据，并把扫码的你设为唯一的主人。之后在飞书里搜这个机器人，直接私聊它即可。

- **不用开端口，也不用域名**：网关主动和飞书建立长连接（WebSocket）收消息，和飞书官方 SDK 的方式一样。
- **支持的消息**：文字、富文本、图片、文件都能收发。直连命令（`/会话` `/进` `/退` 等）、「停」、「清空」都和微信一样。语音暂不支持，请打字。
- **推送规则**：
  - **待确认**和**失败**的通知立刻发。
  - 普通回复在 2 秒内合并成一条；一分钟内发了 12 条以上，合并时间放宽到 10 秒，避免刷屏。
  - 回复按 Markdown 显示。飞书消息不支持标题和表格：标题改成粗体，表格改成对齐的等宽文字块。文档最多显示前 2 万字。
- **大小限制**：大脑发图片最大 10 MB（更大的按文件发），发文件最大 30 MB。收到的附件和微信一样，上限 25 MB、保留 7 天。
- **已有自建应用时**：可以不扫码，直接填凭据。
  - 运行 `sudo -u center python3.11 gateway.py feishu --app-id cli_xxx`，会提示输入 App Secret。也可以设置环境变量 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`。
  - 应用需要开启：机器人能力；权限 `im:message.p2p_msg:readonly`（读取用户发给机器人的单聊消息）、`im:message:send_as_bot`（以应用身份发消息）、`im:resource`（获取与上传图片或文件资源）；事件订阅方式选「使用长连接接收事件」，并添加事件 `im.message.receive_v1`（接收消息）。改完要发布版本。
  - 注意：飞书后台保存「长连接」设置时，要求网关已经连上，所以要先填好凭据、重启网关，再去后台保存。
  - 这种方式飞书不会告诉网关谁是主人，所以第一次要私聊机器人，发送「绑定 XXXXXXXX」。绑定码在网页「飞书」里或命令输出里能看到。
- **只听主人的**：别人私聊一律忽略，群聊消息也不处理。
- **断开**：在网页「飞书」里点「断开」，网关会忘掉凭据。飞书上的应用要去[飞书开放平台](https://open.feishu.cn/app)删除。关闭入口用 `gateway.py feishu --off`。
- **国际版 Lark**：扫码时自动识别；手填凭据时加 `--lark`。
- 扫码创建用的是飞书给 OpenClaw 安装器提供的应用注册接口（`accounts.feishu.cn/oauth/v1/app/registration`），**不是正式文档化的开放接口**，以后可能变化。到时候改用上面手填凭据的方式。

### 直连模式：绕过大脑，直接和某个会话对话

在微信、飞书或网页的大脑对话框里都能用：

| 命令 | 作用 |
| --- | --- |
| `/进 关键词`（`/进入` `/go`） | 进入直连。关键词可以是 `/会话` 列表里的序号、标题片段、电脑名、Agent 名、目录名。先在本地按关键词打分，没有匹配上再交给大脑的模型猜；对得上多个时列出候选，再用 `/进 序号` 选 |
| `/退`（`/退出` `/back`） | 回到大脑 |
| `/会话`（`/ls`） | 列出最近的会话 |
| `/历史` | 再看一遍最近 10 轮 |
| `/停` | 直连时打断那个 Agent，平时打断大脑 |
| `/允许 [序号]`、`/拒绝 [序号] [理由]` | 答复直连会话的权限确认（只对当前直连的会话有效） |
| `/看 路径`（`/文档` `/doc`） | 显示一个 Markdown 文档。直连时相对路径按会话目录算；不在直连时交给大脑去找是哪台电脑的哪个文件 |
| `/状态`、`/帮助` | 当前模式；命令说明 |

- 进入后，先给你看最近 10 轮对话，再提示"已进入 电脑 · Agent · 标题"。
- 之后的普通消息不经过大脑，原样发给该会话，附带的图片也一起转交。它的回复原样转回来：1.5 秒内连续到达的几段合并成一条。
- 需要确认时，会把要执行的内容和 `/允许` `/拒绝` 的用法一起发过来。
- 每一轮结束提示"✅"并附上耗时，失败时提示"❌"。
- 直连期间，`/` 开头的消息都由中控处理，不会发给 Agent。
- 大脑对其他会话的汇报照常推送，前面带【大脑】。

状态规则：

| 情况 | 行为 |
| --- | --- |
| 本轮完成或失败 | 只提示，不退出直连 |
| 会话被删除 | 自动退出 |
| 网关重启 | 保持直连。电脑还没重新连上时，发出的消息会提示稍后再发 |
| 超过 1 小时没说话 | 下一条照常转发，但先提醒你仍在直连 |
| 超过 12 小时没说话 | 下一条消息到来时先自动退出，告诉你一声，再把这条交给大脑。不会主动发消息打扰你 |
| 退出时 | 在大脑那里留一条记录，大脑接着聊时知道你刚才和谁说了什么 |

### 6. 微信公众号测试号（备选）

用微信公众号的**接口测试号**（免费、官方接口、不会封号）跟大脑对话：在微信里给测试号发消息就是在跟大脑说话。大脑的回复会推到微信，任务完成、需要确认时的汇报也会推。网页上聊的内容不会推到微信。

1. 用微信扫码登录 <https://mp.weixin.qq.com/debug/cgi-bin/sandbox?t=sandbox/login>，记下 appID 和 appsecret。
2. 在 VPS 上运行（会提示输入 appsecret），然后重启网关：

   ```bash
   cd /opt/center && sudo -u center python3.11 gateway.py wechat --appid wx…
   systemctl restart center-gateway
   ```

3. 安全组放行 **TCP 80**：微信回调只能走 80 或 443 端口。
4. 回到测试号页面，在「接口配置信息」里填上第 2 步打印出来的 URL 和 Token，点提交。
5. 用微信扫页面上的测试号二维码关注，然后发送 `绑定 XXXXXXXX`（第 2 步打印的绑定码）。绑定码只能用一次，只有绑定过的微信号发的消息会被理会。

在微信里可以：直接打字或发语音（要微信那边给出语音识别结果才行）；发「停」打断；发「清空」清空大脑的对话。

`gateway.py wechat` 的其他选项：`--rebind` 再绑定一个微信号，`--unbind` 解除所有绑定，`--off` 关闭微信入口。

限制：
- 微信只允许在你最后一次给测试号发消息后 48 小时内主动推送。超过了就随便发一条，即可恢复推送。
- 腾讯服务器和 VPS 之间走的是明文 HTTP。每个请求都有签名，别人伪造不了，但内容不加密。

### 7. 微信小程序（可选）

`miniprogram/` 是同一个界面的微信小程序版，连的是同一个网关：会话列表（按状态分组、搜索、按电脑和 Agent 筛选）、实时对话和逐字输出、允许或拒绝权限请求和回答提问、打断和插话、切换模型 / 推理强度 / 权限模式、斜杠命令、和大脑对话、下发新任务。附件可以从相册、相机选，也可以直接选**微信聊天里的文件**。会话需要确认、失败或完成时手机会震动提示（只在小程序打开时；右上角「···」里可以关掉）。

微信要求小程序只能连**已备案的域名 + 正式证书**，网关自己的私有 CA 证书它不认。所以网关为小程序另开一个端口，用这个域名的证书；电脑和浏览器照旧走 8443 和私有 CA，互不影响。

1. **准备**：在 <https://mp.weixin.qq.com> 注册一个小程序（个人主体就行），记下 AppID；一个解析到 VPS、已经 ICP 备案的域名；这个域名的证书，比如用 certbot 或 acme.sh 申请的 Let's Encrypt 证书。
2. **网关**：把证书和私钥放到网关用户能读的地方（`/etc/letsencrypt` 默认只有 root 能读，可以在 certbot 的 deploy hook 里复制一份到 `/opt/center/data/gateway/mp/` 并 `chown center`），然后：

   ```bash
   sudo -u center python3.11 gateway.py miniapp --domain mp.example.com \
       --cert /opt/center/data/gateway/mp/fullchain.pem --key /opt/center/data/gateway/mp/privkey.pem   # 默认端口 443，--port 改
   systemctl restart center-gateway
   ```

   安全组放行这个端口。证书文件更新后网关会自动换上新证书，不用重启。`--off` 关闭。
3. **小程序后台**：开发管理 → 开发设置 → 服务器域名，`request 合法域名` 填 `https://mp.example.com`，`socket 合法域名` 填 `wss://mp.example.com`（端口不是 443 时要带上端口）。
4. **装到手机**：用[微信开发者工具](https://developers.weixin.qq.com/miniprogram/dev/devtools/download.html)导入 `miniprogram/` 目录，把 `project.config.json` 里的 `appid` 换成你的 AppID，点「上传」，再到小程序后台把这个版本设成**体验版**，用微信扫体验版二维码打开。自用不需要提交审核发布。
5. 打开后填网关地址 `https://mp.example.com` 和网页登录用的密码。登录保持 30 天；「···」→「退出登录」会让这个登录在网关上立即失效。

只想先试一下：开发者工具「详情 → 本地设置」里勾上「不校验合法域名、web-view（业务域名）、TLS 版本以及 HTTPS 证书」，就能直接连 `https://<VPS公网IP>:8443`。这只在开发者工具里有效，手机上必须按上面配好域名。

消息里的 `.md` 路径会在气泡下方显示成「📄 文件名」按钮，点开是排版好的文档页。也可以从「···」→「看文档」输入路径打开。

小程序里没有：微信 ClawBot 和飞书的扫码连接（用网页）、后台推送（小程序关着时收不到提醒，要推送请用 ClawBot 或飞书）。

### 常见问题

- **节点日志反复出现 `连不上 … UNEXPECTED_EOF`**：先检查云服务器的安全组有没有放行 TCP 8443。注意：电脑开着 Clash 之类代理的 TUN 模式时，代理会先在本机接下连接，用 telnet 或 `/dev/tcp` 测端口会显示“通”，其实数据根本没到 VPS。要以网关日志里有没有出现 `上线` 为准。
- **手机打开显示证书不受信任**：证书没装或没在系统里开启信任，见上面第 3 步。

### 网关的安全设计

- 网页和小程序都要密码登录。连续输错 5 次，这个 IP 锁 15 分钟。
- 每台电脑一个令牌，可以单独吊销。网关只存令牌的哈希。
- 节点只信任你自己的 CA，连不到冒充的网关。
- 网关只缓存会话摘要；完整对话、文件和附件都留在各自的电脑上，需要时现取。
- 权限确认只能由人在网页上点，网关和节点都不会替你批准；但默认模式是“完全放行”，这种会话不会弹确认。要确认就在建任务时选「需确认」，或把 `max_mode` 调低。

## 安全

- 本机服务只监听 127.0.0.1，并校验 `Host`，防止 DNS 重绑定攻击。公网访问只走网关，见上一节。
- 每次启动生成随机令牌，写进页面。其他网站读不到这个令牌，所以不能借浏览器向中控发指令。
- 附件存在 `data/uploads/`，单个不超过 25 MB。

## 结构

```text
center.py         节点入口（每台电脑）
packaging/        个人电脑端的安装包：build.sh、Linux 启动脚本和服务、Windows 安装程序
gateway.py        网关入口（VPS）：init / add-node / remove-node / passwd / 运行
hub/model.py      会话模型、状态计算、事件推送
hub/sources.py    读取 Claude / Codex 会话文件（增量跟随）
hub/rpc.py        子进程上的逐行 JSON / JSON-RPC
hub/drivers.py    三个 Agent 的常驻连接：输出、权限、打断、模型、用量、Antigravity 历史
hub/api.py        所有操作的统一入口；远程调用在这里按本机策略检查
hub/server.py     本机 HTTP API + SSE
hub/ws.py         标准库实现的 WebSocket（TLS 下读写串行化）
hub/uplink.py     节点到网关的长连接，断线自动重连
hub/gateway.py    网关：节点汇总、登录、转发
hub/brain.py      调度大脑：OpenAI 兼容接口 + 工具调用 + 会话关注
hub/direct.py     直连模式：模糊匹配进入会话、原样转发、事件转达
hub/clawbot.py    微信 ClawBot 入口：扫码登录、长轮询收消息、发消息
hub/wechat.py     微信公众号入口：消息回调 + 客服消息推送
hub/mdtext.py     Markdown 转换：微信用的纯文本、飞书能显示的子集
web/              前端页面（本机和网关共用）；web/md.js 是 Markdown 渲染，miniprogram/utils/md.js 是它的副本，两边要一起改
miniprogram/      微信小程序（连网关；实时事件走 /api/ws）
deploy/           网关的 systemd 服务
```
