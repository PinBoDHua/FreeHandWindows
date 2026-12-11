# Freehand Windows 移植对齐评估与跟进

评估日期为 2026 年 12 月 11 日。被测版本是 Windows 移植仓库的 `36cedfe`，对照微软发布的 `v0.1.5`
预览版和当日的官方主分支 `c6cf586`。本地已合入上游的会话锁和 API 密钥隔离修复。评估时公开分支
停在 `380c2a6`，落后被测版本 15 个提交，公开发布页还没有 Release。
[官方预览版][upstream-release] · [官方主分支][upstream-main] · [公开分支快照][windows-public] · [Windows 发布页][windows-releases]

核心功能已基本对齐。优先补齐跨平台 CI 和 Windows 安装升级的验证，再打磨首次连接、窄窗口和日常操作。
移植版对本地凭据和桌面桥接已有加固。终端渲染在离线对照中更快，三平台整体性能仍需同条件测量。

## 基线功能对齐情况

- **核心使用。** CLI、TUI、无界面模式、Web、桌面端、ACP/MCP、会话恢复、撤销、Git 工作树和文件预览都有对应实现。
  [平台说明](windows.md) · [工作台](workbench.md)
- **Windows 集成。** 可以从资源管理器拖入项目，集成终端可选 Git Bash、PowerShell 7、Windows PowerShell 和命令提示符。
  [终端配置](windows.md#web-terminal)
- **终端兼容性。** Windows 10 本机 ConPTY 输出实测通过。受限环境回退到行模式后，普通命令可用，`vim` 等全屏程序需
  在外部控制台运行。缺少 Git Bash 时可用 PowerShell 回退，POSIX 命令的兼容性会下降。[平台限制](windows.md#limitations)
- **安装与更新。** 官方 Linux 的 AppImage、deb 支持原地更新，RPM 使用包管理器手动升级，官方 macOS 当前预览包也需
  手动升级。Windows 已有 NSIS 安装包和便携包，`freehand update` 目前只提示手动安装。抽验的本地 x64 安装包和便携包
  均未签名。签名 NSIS 有更新流程，x64、ARM64 的实际发布和签名升级待验收。
  [官方桌面更新][upstream-updates] · [Windows 更新命令](windows.md#install)

## 基线安全情况

- Windows 用当前用户的 DPAPI 加密 `auth.json`，默认过滤常见凭据环境变量。受保护的模型和 OAuth 请求限制跨源重定向，
  桌面原生桥接检查调用是否来自 Freehand 主页面。Web 服务和 Windows 本地 MCP 守护进程通过回环地址及令牌限制访问。
  [安全模型](security.md) · [重定向检查](../src/freehand/runtime/auth.py#L124) · [桌面桥接](../desktop/main.js#L519)
- 默认模型命令以当前用户权限访问文件和网络。可选的 Docker 隔离覆盖模型 Shell 命令，本次未实测 Docker。已有或自定义状态
  目录的 ACL 由 `freehand doctor` 检查，权限过宽时需要处理。会话和草稿保存在未加密的本地存储中。
  [隔离模式](windows.md#isolated-model-commands) · [ACL 检查](../src/freehand/cli.py#L1019)

## 性能基线

离线基准在同一台 Windows 10 x64（19045）机器上运行，配置为 i5-14600KF、32 GiB 内存、Python 3.15.2 和
Chrome 159.0.8154.59。每项测量 7 轮，表中记录中位数。终端对照在同一个 Chrome 中运行两套源码的渲染器，
使用同样的输出。服务冷启动统计从源码 CLI 启动到后台服务地址可用，热启动统计复用已有服务的耗时。
[离线基准脚本](../scripts/benchmark-local.py)

| 场景 | 中位耗时 |
| --- | ---: |
| 从源码启动后台服务 | 649.99 ms |
| 复用后台服务 | 146.00 ms |
| 600 个合成会话的侧栏重复刷新 | 50.46 ms |
| 小型 Git 仓库的摘要请求 | 159.73 ms |
| 渲染 20 批终端输出 | 移植版 28 ms，官方渲染器 254 ms |

在 `port/` 下准备好开发依赖后，可用以下命令复测 Windows 基线。Chrome 无法自动发现时，把
`FREEHAND_CHROME` 设为浏览器可执行文件的完整路径。

```sh
uv run --no-sync python scripts/benchmark-local.py --samples 7 --browser
```

文件列表已分页，每页仍需扫描目录。长会话首次只展示最近 24 轮，后端仍会先读取会话历史。这两条路径值得测量
大输入下的耗时。后续跨平台对照应记录桌面窗口可用时间、空闲内存、长会话切换和大目录打开的中位数与 P95。
[目录分页](../src/freehand/workbench.py#L97) · [历史读取](../src/freehand/control.py#L154) ·
[会话分页](../src/freehand/web/app.js#L2062)

## 基线 UI/UX 走查

1. **首次连接。** 欢迎页的 OpenAI 卡片已直达对应表单，表单仍嵌在带完整导航的模型设置窗口中。
   在 840 × 600 CSS 像素、1.5 倍像素密度的 Chrome 模拟视口中走查了中文界面，设置导航与表单共用有限的空间。
   建议把登录或密钥输入、连接验证和「返回会话」放在同一处，失败原因和重试贴近输入框。
   [首用入口](../src/freehand/web/app.js) · [模型表单](../src/freehand/web/workbench.js)
2. **会话和工作台。** 给工作区入口加短标签，在输入区附近显示当前项目和模型。任务运行时，让「补充当前任务」
   「排队下一条」「停止」的区别直接可见。窄窗口优先留出对话阅读宽度，文件和终端通过抽屉切换。
   [现有工作台布局](workbench.md#layout-and-navigation) · [输入与快捷键](web-ui.md#composer-and-appearance)
3. **Windows 可用性。** 自动化已覆盖对话框焦点回归、状态播报和部分文字对比度。实机验收重点是 125% 和 150%
   系统缩放、中文输入法、键盘和讲述人下的中文长标签、点击区域、阅读宽度及焦点顺序。
   [现有无障碍覆盖](web-ui.md#accessibility)

## 修复与验收清单

完成一项后可勾选，并在该项记录关联提交或 PR 及验收结果。

### P0 · 恢复跨平台 CI

- [x] **修复共享 Web 模块导入。** `workbench.py` 在模块顶层导入 POSIX Python 缺少的 Windows 专用
  `IO_REPARSE_TAG_MOUNT_POINT`。本机模拟缺少该属性时，导入 `freehand.server` 失败。将 Windows 专用常量放在
  平台分支内。验收覆盖 Linux、macOS 的模块导入和 Web 启动，以及 Windows 的目录联接点处理。
  Windows 定向测试通过，模拟缺少该常量时可导入 Web 服务。Linux 和 macOS 实机留在 CI 项验收。
  [导入位置](../src/freehand/workbench.py#L20) · [CPython 常量定义][cpython-stat]
- [ ] **确认三平台 CI 通过。** 公开 `380c2a6` 的 CI 停在快速检查中的「CI 契约与文档资源」步骤，后续矩阵未运行。
  在包含修复的提交上核对快速检查、Linux/macOS/Windows 核心和浏览器作业以及 `CI result`。
  当前配置已开放手动运行，并为 Windows 补齐三个浏览器分片。等待包含修复的远程 CI 结果。
  [公开 CI 记录][windows-ci] · [当前 CI 配置](../../.github/workflows/ci.yml)

### P1 · 验收安装升级与本地数据保护

- [ ] **验证 Windows 签名发行链路。** 在干净的 x64 和 ARM64 环境验证签名与时间戳、首次安装和启动、卸载和便携启动。
  首个签名版作为升级基线，下一版用它验证原地升级。确认更新指向正确的架构和包型，升级后已有会话与草稿可继续使用。
  Windows 10 上的独立应用身份通过 x64 未签名包安装、同版本重装、卸载和便携启动。重装后能读取原会话和草稿。
  正式签名安装、ARM64 和基于公开签名版本的跨版本升级待验收。
  [签名工作流](../../.github/workflows/windows-release.yml) · [安装验收说明](windows.md#desktop-app)
- [x] **完善独立 CLI 更新入口。** 补齐 `freehand update` 面向 Windows 安装用户的更新路径。验收时确认入口指向
  Windows 移植版，用户能识别目标版本，更新失败后能继续使用当前安装。
  已验证版本选择、空发布列表和离线失败。独立 uv 工具目录可从固定源码版本安装，获取无效版本失败后原 CLI 仍可运行。
  [Windows 更新说明](windows.md#install)
- [x] **补齐状态目录的 ACL 处置。** 验证默认私有目录、历史目录和继承了较宽权限的自定义 `FREEHAND_HOME`。
  `doctor` 已增加诊断和 `--fix-permissions`。隔离测试验证了继承过宽的自定义目录和已有草稿文件，草稿内容完整。
  [Windows ACL 说明](windows.md#locks-snapshots-and-paths)
- [x] **跟进 Windows 回归中的不稳定项。** 排查浏览器下载文件的读写时序，以及 `freehand-watch` 后台线程无法确定
  主目录的告警。下载用例等待文件可读后逐字节比对，打包夹具恢复其修改的证书环境。Windows 核心与浏览器分片已通过复测。
  [文件预览与下载](../tests/test_web_file_review.py) · [后台会话监视](../src/freehand/control.py#L421)

### P2 · 打磨日常工作流并补齐性能对照

- [x] **压缩首用连接流程。** 独立弹窗在保存前校验连接。离线真实浏览器覆盖验证失败、取消、重试、回到草稿和发送第一条消息。
- [ ] **验收窄窗和高缩放交互。** 在明暗主题、125% 与 150% 系统缩放下，用中文输入法、键盘和讲述人走完「打开项目 →
  发送 → 查看改动 → 回到草稿」。工作区标签、项目与模型信息、发送和排队按钮已实装，两档缩放通过 Electron 烟测和
  Chrome 输入区回归。真实中文输入法与讲述人联合走查待验收。
- [ ] **采集三平台性能基线。** 用相同版本、数据和动作记录冷启动、服务复用、空闲内存、长会话切换和大目录首屏及翻页。
  记录操作系统、硬件、构建类型、样本数、中位数和 P95，依据对照结果决定优先优化的路径。
  三平台工作流已配置统一夹具、P95 和 JSON 报告，Linux 与 macOS 结果待在 GitHub Actions 采集。
  [离线基准脚本](../scripts/benchmark-local.py) · [工作流](../../.github/workflows/desktop-benchmark.yml)

## 修复前的验证记录

| 检查 | Windows 10 x64 结果 |
| --- | --- |
| 核心回归，3 分片 | 2,317 通过，75 跳过。出现一条 `freehand-watch` 后台线程告警。 |
| Chrome 全量回归，3 分片 | 474 通过，13 跳过，1 失败。文件预览与下载用例在读取已出现的 CSV 时遇到 `PermissionError`，单独复跑通过。 |
| 原生桌面与更新 | 当前源码通过 Electron 启动烟测，中文菜单和工作台正常加载。构建依赖与更新契约检查通过。 |
| 依赖与环境 | 桌面 npm 审查通过仓库门槛，含一项已审查的构建依赖例外。Python 3.9 运行时导入及本机 ConPTY 输出检查通过。 |

跳过项包含 POSIX 专用用例、Windows 符号链接权限相关用例和部分可选依赖测试。签名升级、ARM64、Docker 隔离和
Linux/macOS 实机性能仍待验证。[CI 验证说明](ci.md) · [桌面依赖审查规则](../.github/scripts/npm_audit.py)

## 修复后的 Windows 验收

- Windows 10 x64 的核心回归 2,319 项通过、75 项跳过。三分片均把未处理的后台线程告警视为失败。
- Chrome 的三个浏览器分片共 478 项通过、13 项跳过，含文件下载、紧凑连接和窄窗口交互。
- Python 3.10 快速检查 138 项通过、5 项跳过。专门复测 ACL 和版本更新的 5 项用例也通过。
- 独立应用身份的 x64 未签名安装包完成首次安装、同版本重装和卸载，便携包成功启动。隔离会话与草稿在重装后可读。
- 原生 Electron 在 125% 和 150% 缩放参数下完成启动烟测，真实 Chrome 在两档缩放覆盖项目、模型、排队及焦点。

### Windows 性能复测

版本 `5c49a8a` 在同一台 Windows 10 x64 机器上跑了七轮。桌面一项用 Electron 开发应用，后端为 Python 3.15.2
源码构建。P95 使用最邻近秩，七轮样本的 P95 是最高采样值。长会话读取最近 24 轮，文件页每页 120 项。

| 项目 | 中位数 | P95 |
| --- | ---: | ---: |
| 冷启动本地服务 | 651.55 ms | 673.76 ms |
| 复用本地服务 | 136.91 ms | 155.95 ms |
| 桌面页面可用 | 1,012.23 ms | 1,027.11 ms |
| 600 个会话的侧栏刷新 | 57.06 ms | 63.32 ms |
| Git 摘要 | 159.60 ms | 182.00 ms |
| 1,500 轮长会话中最近一页 | 22.99 ms | 28.12 ms |
| 10,000 个文件的首页 | 17.29 ms | 26.95 ms |
| 10,000 个文件的第二页 | 17.43 ms | 18.09 ms |
| 20 批终端输出渲染 | 26.50 ms | 27.80 ms |
| 空闲本地服务工作集 | 50.97 MiB | 51.16 MiB |
| 空闲 Electron 进程工作集合计 | 354.91 MiB | 357.40 MiB |

同负载的 Linux 和 macOS 数据等待三平台工作流采集，完整矩阵测试及正式签名包仍需在对应运行器上验收。
[性能工作流](../../.github/workflows/desktop-benchmark.yml)

[upstream-release]: https://github.com/microsoft/FreeHand/releases/tag/v0.1.5
[upstream-main]: https://github.com/microsoft/FreeHand/commit/c6cf586ae2cf9819b6ac9084a6e5b9c9339fef23
[upstream-updates]: https://github.com/microsoft/FreeHand/blob/v0.1.5/desktop/README.md#checking-and-installing-updates
[windows-public]: https://github.com/PinBoDHua/FreeHandWindows/commit/380c2a60f6ba7b3c2d2f7c38458df6058a1afeb5
[windows-releases]: https://github.com/PinBoDHua/FreeHandWindows/releases
[windows-ci]: https://github.com/PinBoDHua/FreeHandWindows/actions/runs/48573851626
[cpython-stat]: https://github.com/python/cpython/blob/v3.10.20/Modules/_stat.c#L576-L607
