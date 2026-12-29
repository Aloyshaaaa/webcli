<p align="center">
  <img src="assets/banner.svg" alt="webcli — 面向 AI 编程 CLI 与本地 LaTeX 的持久化浏览器工作台" width="100%">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.1-red.svg" alt="License: MITNC-1.1"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/backend-Tornado%20%2B%20PTY-10a37f.svg" alt="Tornado + PTY">
  <img src="https://img.shields.io/badge/frontend-Zero%20Build%20(xterm.js%20%2B%20CodeMirror%20%2B%20PDF.js)-4c8df6.svg" alt="零构建前端">
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

**webcli** 是一个轻量级、自托管、零前端构建的浏览器终端工作台：用于在 Linux 开发机或容器上持久运行 **Claude Code**、**Codex**、**Antigravity** 和普通 Shell，并内置 **文件浏览器**、**PDF 编译器**、**本地三栏 Overleaf LaTeX IDE（支持双向 SyncTeX）**、**远程浏览器（noVNC）** 以及 **Pod / GPFS 持久盘实时资源监控**。

---

## 一览

| 模块 | 核心能力 |
|---|---|
| **多 Agent 终端** | 持久化托管 **Claude Code** / **Codex** / **Antigravity** / **Shell**，一键恢复历史对话 |
| **文件与 PDF 编译** | 截图粘贴上传、终端路径直达、内置文件浏览器、LaTeX / Markdown / HTML 流式编译 PDF |
| **本地 Overleaf** | 三栏 LaTeX IDE + PDF.js 连续预览 + **双向 SyncTeX**，直读本地文件（无需 Docker / MongoDB） |
| **远程浏览器（noVNC）** | 直连本地 VNC socket 或回环端口，支持内嵌/新标签页、URL 直达、中文发送与按需启停 |
| **微信桌面版（noVNC）** | 侧栏与独立 `/wechat.html` 持久托管原生微信客户端（`Alt+V`），支持扫码登录、中文发送与剪贴板同步 |
| **Persona 代理与失联诊断** | 内置 `/persona-app/` 反向代理、四层失联根因与时间线分析，以及带确认的 Hub Pod 重启 / Link 重连 |
| **资源与 GPFS 监控** | 实时 Pod CPU/内存、会话进程归因，以及 GPFS 吞吐、延迟探针与 D 状态过载告警 |

---

## 界面预览

### 多 Agent 持久终端工作台
<p align="center">
  <img src="assets/screenshot-terminal.png" alt="webcli 多 Agent 持久终端工作台" width="100%">
</p>

### 内置本地 Overleaf LaTeX IDE（CodeMirror 5 + PDF.js + 双向 SyncTeX）
<p align="center">
  <img src="assets/screenshot-overleaf.png" alt="webcli 本地 Overleaf LaTeX IDE 与双向 SyncTeX" width="100%">
</p>

### 内置文件浏览器 & 实时资源 / GPFS 监控
| 文件浏览器（`Alt+O`） | Pod 资源 & GPFS 持久盘监控 |
| :---: | :---: |
| <img src="assets/screenshot-files.png" alt="内置文件浏览器" width="100%"> | <img src="assets/screenshot-monitor.png" alt="实时 Pod 与 GPFS 资源监控" width="100%"> |

---

## 核心特性

### 多 Agent 持久终端
- **关页面不断线**：每个会话跑在服务端 PTY 中并保留 4 MiB 滚动缓冲，刷新或重连自动回放输出。
- **统一侧栏管理**：按 CLI 分组展示进行中、外部终端、已折叠与只读历史会话，一键恢复（`claude --resume` / `codex resume` / `agy --conversation`）。
- **干净折叠回收**：折叠会话收进「可恢复」置顶，同时彻底清理整棵进程树（含脱离会话的子 Agent 与 tmux 窗格）。

### 文件浏览与截图上传
- **截图粘贴 & 拖拽上传**：`Cmd/Ctrl+V` 贴图或拖拽文件自动存至 `uploads/<日期>/` 并填入路径（Claude / Codex 自动转为 `[Image #1]` 附件）。
- **终端路径直达**：终端打印的 `.pdf` / `.png` / `.md` / `.html` 等路径可直接点击，在新标签页沙箱预览。
- **内置文件浏览器（`Alt+O`）**：浏览目录、排序、递归搜子目录、页内预览代码/图片/PDF，并支持一键插入路径到当前终端。

### PDF 编译与本地 Overleaf IDE
- **流式 PDF 编译（`Alt+P`）**：支持 `tectonic` / `latexmk` / `xelatex` / `pdflatex` 及无头 Chromium（MD / HTML），实时看日志，报错可一键发给当前 Agent 修复。
- **三栏本地 Overleaf（`/overleaf.html`）**：项目文件树 + 章节大纲 + CodeMirror 5（`\cite{}` / `\ref{}` 补全）+ PDF.js 多页预览。
- **双向 SyncTeX & 冲突保护**：「源码 → PDF」高亮定位、双击 PDF 反向跳回源码行；兼容终端 Agent 外部修改并自动防覆盖。

### 远程浏览器（noVNC）
- **单端口直连**：通过 `/ws/browser` 直接桥接本地 VNC Unix socket 或回环 TCP 端口，无需额开端口或重复输入桌面密码。
- **内嵌与独立标签页**：支持 `Alt+W` 在工作台内与终端秒切不断线，也可打开独立的 `/browser.html` 标签页。
- **实用增强**：支持输入网址直达、发送中文/长文本、查看远端剪贴板、切换等比缩放与自适应分辨率、重启浏览器及按需停止释放内存。

### 微信桌面版（noVNC）
- **独立持久化微信**：通过 `/ws/wechat` 桥接专属本地 VNC Unix socket 或回环 TCP 端口，与远程浏览器互不干扰，保持原生微信 Linux 登录态。
- **侧栏与独立标签页**：通过侧栏「微信」入口或 `Alt+V` 与终端秒切不断线，也可在新标签页打开 `/wechat.html`。
- **中文发送与按需启停**：内置中文/长文本粘贴栏、远端剪贴板查看复制、等比缩放切换，以及按需启动、重启客户端与停止释放内存（支持零重启 `tools.py` 回退）。

### Persona 代理与失联诊断
- **内置反向代理（`/persona-app/`）**：在 `webcli` 内直接代理 Persona Hub 的 HTTP 与 WebSocket 流量（兼容 `/proxy/<port>/` 子路径）。
- **四层自动失联诊断**：联合检查本机 `persona-node` / `persona-link` 进程、`link.status.json` 与断连日志、Hub DNS / TCP / HTTP 健康与共享日志（`.instance.lock`、`boot.log`、`hub.log`、`postgres.log`），以及可选的集群 Pod/事件适配器，自动归类 `FailedMount`、配额 `Pending`、`CrashLoopBackOff`、启动中或本机断连等根因；同时展示在失联 fallback 卡片与「节点诊断」弹窗中，支持时间线、脱敏日志摘录与一键复制诊断报告。
- **安全恢复与本机节点控制**：支持带二次确认的「重启 Hub Pod」（自动轮询恢复并重载页面）与「重新配对 Link」，保留本地 `herdr` Agent 管理（`doctor` 体检、只读脱敏终端输出、聚焦、重命名、发 Prompt、关闭）及零重启 `tools.py` 回退路径。

### 监控与零构建架构
- **Pod / GPFS 监控**：实时 cgroup CPU/内存走势与进程归因，以及 GPFS 吞吐/IOPS、4 KiB 写+fsync 延迟探针与内核 D 状态阻塞告警。
- **零前端构建**：后端仅依赖 Python 标准库 + `tornado`，前端本地打包 `xterm.js 6` / `CodeMirror 5` / `PDF.js 4` / `noVNC 1.7`，离线及 `/proxy/<port>/` 子路径开箱即用。

---

## 快速开始

### 1. 安装依赖

需要 **Python 3.10+**（推荐 Linux，进程与资源监控依赖 `pty` 和 `/proc`）。

```bash
git clone https://github.com/Aloyshaaaa/webcli.git
cd webcli
pip install -r requirements.txt
```

### 2. 可选配置

如需自定义工作区根目录、CLI 启动脚本（wrapper）或监听端口，复制 `.env.example` 为 `.env` 并按需修改：

```bash
cp .env.example .env
```

### 3. 启动服务

```bash
./webcli.sh start    # 后台启动，默认监听 127.0.0.1:7788
./webcli.sh status   # 查看运行状态
./webcli.sh restart  # 重启服务
./webcli.sh stop     # 停止服务
```

也可以直接前台运行：

```bash
python3 -I server.py --host 127.0.0.1 --port 7788
```

然后在浏览器中打开 **http://127.0.0.1:7788/**（或通过 code-server 的 `http://<dev-box>/proxy/7788/` 访问）。

---

## 通过 SSH 隧道远程访问（macOS / Linux）

`webcli` 出于安全考虑默认仅监听 `127.0.0.1`。在本地电脑上可以直接使用仓库自带的 `mac-webcli.sh` 建立 SSH 隧道并自动打开浏览器：

```bash
WEBCLI_SSH_HOST="user@your-dev-box" \
WEBCLI_SSH_PORT=22 \
WEBCLI_REMOTE_DIR="~/webcli" \
./mac-webcli.sh
```

脚本会自动建立本地端口转发（`-L 7788:127.0.0.1:7788`）、按需启动远端服务并打开 `http://localhost:7788/`，终端保持开启即可，`Ctrl+C` 断开。

---

## 环境变量配置

所有配置均为可选，可写入项目根目录的 `.env`（`webcli.sh` 启动时会自动加载）：

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `WEBCLI_HOST` | `127.0.0.1` | 监听地址 |
| `WEBCLI_PORT` | `7788` | 监听端口 |
| `WEBCLI_ROOT` | `$HOME` | 允许会话、文件浏览器与本地 Overleaf 访问的工作区根目录 |
| `WEBCLI_HOME` | `$HOME` | CLI 历史会话目录所在主目录（`~/.claude`、`~/.codex`、`~/.gemini`） |
| `WEBCLI_CLAUDE_CMD` | `claude` | Claude Code 启动命令（可指向自定义封装脚本） |
| `WEBCLI_CODEX_CMD` | `codex` | Codex 启动命令 |
| `WEBCLI_AGY_CMD` | `agy` | Antigravity CLI 启动命令 |
| `WEBCLI_SHELL_CMD` | `bash -l` | 普通 Shell 启动命令 |
| `WEBCLI_GPFS_MOUNT` | `WEBCLI_ROOT` | 存储 / GPFS 监控目标挂载路径 |
| `WEBCLI_PROBE_DIR` | `$TMPDIR` | 4 KiB 写+fsync 轻量延迟探针使用的临时目录 |
| `WEBCLI_TECTONIC_BIN` | 自动探测 | 自定义 `tectonic` 可执行文件路径 |
| `WEBCLI_CHROME_BIN` | 自动探测 | 自定义 Chromium / Chrome 路径（用于 MD / HTML 转 PDF） |
| `WEBCLI_STATE` | `./state.json` | 服务端持久化状态文件路径 |
| `WEBCLI_UPLOAD_DIR` | `./uploads` | 上传文件与粘贴截图保存目录 |
| `WEBCLI_BROWSER_SOCK` | 未设置 | 远程浏览器使用的本地 VNC Unix socket 路径或回环 TCP（如 `127.0.0.1:5900`） |
| `WEBCLI_BROWSER_CMD` | 未设置 | 可选控制脚本（支持 `status \| start \| stop \| restart \| browser-restart`） |
| `WEBCLI_BROWSER_OPEN_CMD` | 未设置 | 可选打开 URL 命令（网址作为最后一个参数传入） |
| `WEBCLI_BROWSER_TYPE_CMD` | 未设置 | 可选文本粘贴/输入命令（文本作为最后一个参数传入） |
| `WEBCLI_WECHAT_SOCK` | 未设置 | 微信桌面版使用的本地 VNC Unix socket 路径或回环 TCP 地址 |
| `WEBCLI_WECHAT_CMD` | 未设置 | 可选微信控制脚本（支持 `status \| start \| stop \| restart \| app-restart`） |
| `WEBCLI_WECHAT_TYPE_CMD` | 未设置 | 可选向微信粘贴/输入文本的命令 |
| `WEBCLI_WECHAT_TITLE` | `微信` | 可选微信桌面视图标题 |
| `WEBCLI_PERSONA_HOME` | `WEBCLI_HOME` | 存放 `.persona/` 状态与日志的主目录 |
| `WEBCLI_PERSONA_HUB_URL` | 自动探测 | 显式指定的 Persona Hub HTTP 地址（用于代理与健康检查） |
| `WEBCLI_PERSONA_HUB_DIR` | 未设置 | 可选的共享 Hub 目录（含 `.instance.lock` 与 `logs/`） |
| `WEBCLI_PERSONA_PG_DIR` | 未设置 | 可选的 PostgreSQL 数据目录（含 `postgres.log`） |
| `WEBCLI_PERSONA_HUB_CMD` | 未设置 | 可选的集群适配脚本（支持 `status` 与 `restart-pod [--pod NAME]`） |
| `WEBCLI_PERSONA_RECONNECT_CMD` | 自动探测 | 可选的 Link 重连脚本（默认 `<persona_home>/bin/persona-node-reconnect`） |

---

## 快捷键

| 快捷键 | 功能 |
|---|---|
| `Alt + N` | 新建会话 |
| `Alt + O` | 打开文件浏览器 |
| `Alt + P` | 打开 PDF 编译器 |
| `Alt + W` | 打开远程浏览器（配置后显示） |
| `Alt + V` | 打开微信桌面版（配置后显示） |
| `Alt + 1–9` | 切换当前会话 |
| `Alt + B` | 显示/隐藏侧栏 |
| `Ctrl + Shift + C` | 复制选中文本 |
| `Ctrl +` / `Ctrl -` | 调整终端字号 |
| `Ctrl + Enter` | 重新编译 PDF（编译器 / Overleaf） |
| `Ctrl/Cmd + S` | 保存并自动编译（Overleaf） |

> **提示**：如果机器缺少 GPU 加速导致终端卡顿，可在地址末尾加上 `?nogl` 关闭 WebGL 渲染。

---

## 安全说明

- **仅监听本地回环**：服务本身不内置登录鉴权，严格绑定 `127.0.0.1`，访问控制依托 SSH 隧道或带鉴权的反向代理。
- **严格工作区边界**：所有会话工作目录、文件预览、上传和 Overleaf 读写在 `os.path.realpath` 解析后均限制在 `WEBCLI_ROOT` 范围内，阻断目录穿越与符号链接逃逸。
- **隐藏文件隔离**：隐藏文件与点号目录（如 `.ssh`、`.secrets`、`.claude`）不会通过 `/api/file` 或 `tools.py` 暴露。
- **沙箱化文件预览**：`/api/file` 响应强制附带 `Content-Security-Policy: sandbox` 与 `X-Content-Type-Options: nosniff`。
- **历史会话只读**：读取各 CLI 历史记录时仅使用只读方式（SQLite `?mode=ro`），绝不写入或修改原 CLI 数据库。

---

## 运行测试

运行后端与工具单元测试（无需浏览器）：

```bash
python3 -I -m unittest discover -s tests -v
```

运行独立的折叠回收进程树测试：

```bash
python3 -I tests/test_fold_kill.py
```

Playwright 端到端测试（`tests/e2e.py`、`tests/e2e_tools.py`、`tests/e2e_overleaf.py`、`tests/e2e_gpfs.py`）会在 `7799` 端口和临时 state 文件下独立拉起服务，不会影响正在运行的 `:7788` 实例。

---

## 开源协议（License）

本项目采用 **[MIT + No Capture License (MITNC-1.1)](LICENSE)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.1`，源自 [`the-shop/mitnc`](https://github.com/the-shop/mitnc) 反捕获 / 反 Anthropic 协议）：

- **对绝大多数用户与团队完全自由**：个人开发者、学术研究者、初创公司及所有非排除主体均享有完整 MIT 级别的使用、复制、修改、合并、发布、分发、再许可与商业化权利。
- **反捕获 / 反 Anthropic 排除条款**：针对利用公开作品训练基础大模型、却对公众施加不对称研究限制（如封禁预训练/架构/分词器等科研用途）或对前沿能力实行 VIP 门控的 AI 实验室及其控制集团，本协议明确保留包括文本与数据挖掘（EU Directive 2019/790 Art. 4(3)）在内的全部权利（详见 [LICENSE](LICENSE) 第 2 条）。
- **不影响独立开发者的正常工具使用**：非排除主体仍可在自身合法用途中通过第三方 AI 服务处理本作品，但该服务不得将其留存用于训练、蒸馏、评测或基准测试（第 2(d) 条）。

本地打包的前端第三方库保留其各自原始协议（详见 [static/vendor/VERSIONS.txt](static/vendor/VERSIONS.txt)）：
- [xterm.js](https://xtermjs.org/)（MIT）
- [CodeMirror 5](https://codemirror.net/5/)（MIT）
- [PDF.js](https://mozilla.github.io/pdf.js/)（Apache-2.0）
- [noVNC](https://novnc.com/)（MPL-2.0）
