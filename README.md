# Freehand for Windows（Windows 原生移植）

这是 [microsoft/FreeHand](https://github.com/microsoft/FreeHand) 的 **Windows 原生移植**。原始项目只支持 macOS 和
Linux；本工作区中的版本让 CLI、交互式终端界面、Web 界面、ACP 编辑器集成和桌面端都能直接在 Windows 上运行，不再要求
WSL2。

源码位于 [`port/`](port/)。它基于上游 `main` 分支（v0.1.4）移植，并保留了原有的 MIT 许可证。

## Windows 本地更新 · 2026-12-10

- `mcp add --persistent` 在 Windows 上可用：守护进程只监听 `127.0.0.1` 的随机端口，端口和随机 token 写入
  `~/.freehand/mcp/`（由用户配置目录的 ACL 保护），空闲 5 分钟后自动退出并删除状态文件；启动失败时同一目录会留下日志。
- Git Bash / mintty 检测改为识别 MSYS 伪终端管道。此前 `isatty()` 会把 NUL 设备也当成终端，导致以 DEVNULL 启动的
  子进程被 winpty 重新拉起后立刻失败（持久 MCP 守护进程正是这样启动的）。
- 原子写入（会话 `meta.json`/`transcript.json`、设置、凭据、Web 状态）在 Windows 上会短暂重试：Windows 在文件被
  读取方打开时拒绝 `os.replace`（WinError 5/32），此前并发保存会在后台线程抛出 `PermissionError`。
- 新增 Windows 专项测试：持久 MCP 守护进程的 token 校验与状态清理、Mintty 管道识别、DEVNULL 不触发 winpty。

## Windows 本地更新 · 2026-12-09

- 集成终端在 ConPTY 无法传递输出时提供行模式输入框，支持编辑、粘贴和回车执行。`freehand doctor` 会实测 ConPTY 输出。
- 桌面端在后台读取服务启动结果，避免输出仍在传输时误报启动失败。
- 桌面打包直接读取当前源码，并校验包内的终端界面资源。
- 重新运行 `port/install.ps1` 可以刷新同版本的本地 CLI，脚本会验证新装的 `freehand.exe` 能否启动。
- Windows x64 构建位于 [`port/desktop/dist/windows-2026-12-09`](port/desktop/dist/windows-2026-12-09)，包含 NSIS 安装包和便携版。

## 已完成的内容

- **原生运行**：去除了 `freehand` 启动时的 Windows 拒绝逻辑；`freehand`、`freehand doctor`、`freehand web`、
  `-p` 无界面模式、TUI 和 ACP 均可原生运行。
- **bash 工具**：优先使用 Git for Windows 的 POSIX bash（不经过 WSL，项目文件就是本机文件）；找不到 Git Bash 时
  自动回退到 PowerShell，并把实际 shell 告诉模型。可用 `FREEHAND_BASH` / `FREEHAND_SHELL` 显式选择。
- **进程管理**：命令在独立进程组中运行，超时/取消用 `taskkill /T /F` 终止整棵进程树；命令输出中的 CRLF 统一为 LF。
- **Windows 锁**：`msvcrt.locking` 实现跨进程会话锁；锁文件放在 `%TEMP%\freehand-locks`，不会挡住会话移入回收站，
  也不会被 `/undo` 的快照 Git 收录。
- **Web 终端（ConPTY）**：`src/freehand/winpty.py` 用 ctypes 调用 Windows 伪控制台 API，无额外依赖；提供自检和
  行模式回退，`freehand doctor` 会显示 ConPTY 是否可用。
- **Git Bash / mintty**：检测到 MSYS 伪终端时自动用 Git 自带的 `winpty` 重新启动，让 prompt_toolkit 拿到真正的
  Windows 控制台。
- **路径与编码**：MSYS 路径转换、Windows 命令行拆分、驱动器路径、Unicode 控制台、Git 元数据强制 LF、文件列表统一
  使用 `/` 分隔符。
- **ACP/MCP**：ACP 的 stdio 循环改用读队列（Windows 的 `select` 不支持管道）；没有 `AF_UNIX` 的 Python 构建使用带
  token 的本地 TCP 回环 socket，`--persistent` 守护进程在 Windows 上也走同样的回环 socket，状态文件与日志位于
  `~/.freehand/mcp/`。
- **安装器**：新增 `install.ps1`（PowerShell），自动处理 uv、Git for Windows 和 PATH。
- **桌面端**：可生成 Windows x64 的 NSIS 安装包和便携版，均内置 CLI。便携版把 CLI 缓存到应用数据目录，
  关闭窗口后后台服务仍能继续运行。
- **文档**：新增 [`port/docs/windows.md`](port/docs/windows.md)；README 的中英文安装说明已更新。

## 初版移植验证

在 Windows 10 19045 / Python 3.15 上：

- 完整非浏览器测试：**2056 passed, 68 skipped**（跳过的都是 POSIX PTY、符号链接、POSIX 文件名等 Windows 不适用项）。
- 运行时测试 32 passed；ACP 18 passed；Web/工作台/快照/MCP 全部通过。
- Windows 专项测试（`tests/test_windows_port.py`）9 passed：shell 发现、路径转换、命令行拆分、锁、安装器语法、桌面配置、
  `freehand doctor`。
- 桌面内置 CLI 构建通过：`desktop/runtime/freehand/freehand.exe --version` → `freehand 0.1.4`。
- Windows x64 发行包验证通过：NSIS 安装、启动和卸载，便携版启动、服务退出和临时解包清理。
- PowerShell 安装脚本已用独立 uv 工具目录验证，调用脚本时可以位于源码目录之外。

## 安装（本机源码）

PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File D:\FreeHandWindows\port\install.ps1
```

或者手工：

```powershell
uv tool install --python 3.12 D:\FreeHandWindows\port
freehand doctor
```

首次使用需要登录：`freehand login`（ChatGPT）或 `freehand login openai` / `anthropic`。

> bash 工具需要 Git for Windows。`install.ps1` 检测不到时会用 winget 提示安装；没有 Git 时仍可使用 PowerShell 回退。

## 桌面端

```powershell
cd D:\FreeHandWindows\port\desktop
npm install
npm run dist -- --win --x64 --publish never
```

默认输出目录为 `desktop/dist`，其中会生成 `Freehand-0.1.4-x64.exe` 和 `Freehand-0.1.4-x64-portable.exe`。

## 测试

```powershell
cd D:\FreeHandWindows\port
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
.venv\Scripts\python -m pytest -q -m "not browser"
```

## 已知限制

- 需要 POSIX 文件名（含反斜杠、引号、换行）的测试在 Windows 上无意义，已跳过。
- Git 无法创建文件夹名含双引号的工作树；Freehand 自己的工作树使用安全名称，不受影响。
- 没有可用 ConPTY 的受限/远程会话中，Web 终端回退为行模式（普通命令可用，`vim` 等全屏程序不可用）。
- 预览版安装包未签名，SmartScreen 可能提示未知发布者。

## 结构

```
port/                 Freehand 源码（Windows 移植）
  install.ps1         Windows 安装脚本
  docs/windows.md     Windows 平台说明、限制与排错
  src/freehand/
    runtime/host.py   跨平台 shell / 进程 / 锁 / 路径基础层
    winpty.py         ConPTY 实现
    terminals.py      Web 终端（ConPTY + 行模式回退）
  desktop/            桌面端（Windows 打包配置与 bundle-cli.js）
  tests/test_windows_port.py
```

---

## English summary

This workspace contains a native **Windows port of microsoft/FreeHand**, based on v0.1.4. The CLI, TUI, web UI, ACP
integration and desktop app run natively (no WSL required). The single `bash` tool uses Git for Windows' POSIX bash
(never WSL) and falls back to PowerShell when Git is absent. The port also adds `install.ps1`, Windows session locks,
ConPTY web terminals with a line-mode fallback, winpty re-exec for Git Bash/mintty, CRLF/LF and path fixes, ACP stdio
and TCP MCP transport (including `--persistent` daemons), and Windows desktop packaging (NSIS/portable + `icon.ico`).

Verification on Windows 10: **2056 passed, 68 skipped** in the non-browser suite, plus 9 Windows-specific tests. The
Windows desktop build produces both the NSIS installer and a portable executable, each with a bundled CLI.

See [`port/docs/windows.md`](port/docs/windows.md) for details.
