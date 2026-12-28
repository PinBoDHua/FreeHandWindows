# Freehand for Windows（Windows 原生移植）

这是 [microsoft/FreeHand](https://github.com/microsoft/FreeHand) 的 **Windows 原生移植**。原始项目只支持 macOS 和
Linux；本工作区中的版本让 CLI、交互式终端界面、Web 界面、ACP 编辑器集成和桌面端都能直接在 Windows 上运行，不再要求
WSL2。

源码位于 [`port/`](port/)，基于微软 FreeHand 的源码标签
[`v0.1.6`](https://github.com/microsoft/FreeHand/tree/v0.1.6)（`e4bfb39`），并保留 MIT 许可证。
Windows 安装包和便携版由本移植项目从该源码构建。

[下载 Windows 预览版](https://github.com/PinBoDHua/FreeHandWindows/releases) ·
[Code signing policy](CODE_SIGNING.md)

首个预览版由本社区项目独立发布，安装包和便携版均**未签名**。使用前请查看发布说明中的来源和 SHA-256 校验方法。
桌面版已内置 Python。单独运行源码时，Python 3.10 终端可以直接发送符合模型大小限制的图片，
需要自动压缩大图时请使用 Python 3.11 以上版本、Web 界面或桌面版。

截至 2026-12-28，官方 `main` 的 [`5052c5e`](https://github.com/microsoft/FreeHand/commit/5052c5e71852cfef2aa38a565363526aa48c5aad) 已同步（v0.2.0 Preview）。
本移植包含 0.1.6 的主要改动：模型与认证请求不再跟随 HTTP 重定向；Harbor 使用模型定价并在成本未知时留空，
无头与 Harbor 运行不请求 bash `description`；会话计数文件缺失时恢复对话与命令输出；删除会话前检查占用并
处理交互确认；预算上限在历史花费未知时停止后续请求；摘要被拒后恢复原对话并停止重复计费；本地图片快照与
不完整图片重放更可靠；API 密钥会去除首尾空白、拒绝无效字符且不回显；Python 3.10 终端大图改为提示使用
Web/桌面版或升级 Python 3.11+（Pillow 13）；并包含 Web 附件分组、AI/ML API 预设、折叠会话指示点等改进。
0.1.6 之后同步了 132 个官方提交：模型选择器一次只浏览一个连接并支持跨连接搜索与按连接收藏，调整推理强度无需
关闭选择器；`invalid_prompt` 流错误不再重试；纯文本回复无需等待文件检查点即可结束；Web 界面在快速命令后
只刷新一次文件变更，并保护历史差异不受过期响应影响；新增 `instruction_fallbacks` 设置，可配置目录缺少
`AGENTS.md` 时按顺序回退读取的项目指令文件名（默认 `CLAUDE.md`，设为 `[]` 关闭）；Web 界面多标签页保存
草稿时只写入本标签页修改过的附件列表，不再覆盖其他会话的附件草稿。终端可在消息中间补全并展开多个技能引用
（跳过行内与围栏代码示例）；新增个人状态栏命令（`status_line` / `footer_command`，支持 `refresh_s` 空闲刷新，
输出不进入模型上下文）；流式回复结束时保持阅读位置；会话搜索可跨行内 Markdown 匹配并支持 Unicode，在切换
会话时重新计算且忽略过期结果；发送失败时保留原会话的草稿与附件；重新打开会话时通过日志快照与事件游标恢复
完整流式回复；会话可标为未读，Activity 分别显示运行中与待查看数量且不重复计数置顶会话；统计用户轮次不再
重建时间线，并避免 Unicode 行分隔符影响回退；HTTP、HTTPS 与 WebSocket 共用 TCP 连接截止时间，在解析出的
地址间错峰重试并交替地址族，取消时关闭未完成的套接字；Web 界面时间线跳转会缓动到目标消息，
回复图片加载导致布局变化时仍保持定位，滚轮、Esc 或点击可中断跳转；后台保存文件检查点时阻止删除会话，
检查点索引原子写入并在快照锁内更新，避免写入中断丢失全部检查点；撤销后已丢弃的文件检查点不再提供
预览或恢复，防止覆盖后续编辑；官方新增原生 Windows 支持（Preview），侧栏可分页浏览并搜索会话、会话列表和
项目，返回时恢复原列表与滚动位置；Responses 流中重放的输出项在同一响应内按索引替换，重放的工具调用只执行
一次；在其他端点列出 Anthropic 模型时必须显式指定密钥，不再回退读取环境变量中的 Anthropic 凭据；Git 丢弃
操作只作用于选中的符号链接，不覆盖其指向目标的内容；Electron 打包改用修补后的 plist 5 并验证 entitlements
往返；快照在 Windows 上按字节保留换行并忽略仅换行符差异的 diff，Git 路径参数按命令行长度分批并在删除前
校验全部批次；Windows 下守护进程状态文件先改名再删除、编辑器 `.cmd` 调用安全加引号、目录联接按链接处理；Markdown 表格的单元格间距改为均分，拖过单词开头不会再误选到上一单元格的换行文本；交互式代理可通过 `request_user_input` 提问（支持异步与阻塞等待），并在用户回复时继续工作，终端、Web 与桌面端均可作答且保留草稿（无头模式不提供该工具）；恢复会话时按所选模型的上下文窗口与输出上限运行，不改变已保存的默认设置；设置文件在会话中途不可读时仍会发送首条消息；OpenAI Responses 重放会话记录时保留消息的 `phase` 以区分过程更新与最终回答，仍省略消息 ID；终端密集搜索匹配改为单趟高亮；openai-chat 提供方示例补上必需的 `--model`；在对话中途追加截图时保留已生成的推理前缀，新图片始终追加在当前工具输出之后（不受说明文字长度或重复图片影响）；首个快照测试改为与进行中的回复同步，不再依赖固定延迟；终端与 Web 文件选择器支持为项目添加额外文件夹参与 `@` 补全（`/add-dir`、`/remove-dir` 与项目菜单的“额外文件夹…”，沿绝对路径插入、不改工作目录，长路径下仍显示文件名且只移除所选文件夹）；后台会话失败后未送达的排队跟进会在草稿保存前保留，并跨标签页只恢复一次；
失败的 turn 会撤回未发送的 Web 消息与图片并按原顺序放回输入框；其他标签切换聊天时刷新草稿附件，重载会话时保留
新会话草稿；Changes 中的整文件还原改为按新增/修改/删除显式确认并提供可撤销的恢复操作，拒绝过期确认或覆盖目录；
Markdown 与 HTML 导出遵循回退边界，被回退的消息和附件不再进入导出；Responses API 明确移除的 reasoning 项不再重发
（包括空回复重试），Copilot 溢出时中止阻塞 turn 的 SDK 压缩并显式报告错误；本地化更新跳过隐藏的文件预览；
交互式提问测试与 Git 检查点延迟隔离；Web 界面在模型运行期间同时显示当前与下一轮的推理强度，
切换模型时显示下一轮实际使用的档位。Web 界面把已发送消息显示为靠右并按文字宽度收缩的气泡，导出页面也使用
同样布局并为深色主题提供可读链接颜色；错误提示与重试状态改为带图标的淡色块，不再使用红色文本或侧边竖条，
提示条避开输入框与“回到最新”按钮；查找栏按钮改用图标并只保留一个关闭按钮，深色主题下填充删除按钮文字
对比度达标，GitHub Copilot 服务显示品牌标记；滚动列表在仍有内容的一侧边缘渐隐；对话框标题、空用量卡片与
外观页分组标题更一致；非 Git 仓库的 Git 面板显示空状态而非错误；终端会话在切换或退出时按所属目录发送配对的
`on_session_start` / `on_session_end` 钩子；默认配置会只读发现 `~/.agents/skills/` 中的共享个人技能（受管
技能与受信任项目技能按优先级覆盖，自定义配置目录仍与共享技能隔离），技能元数据读取限制在 64 KiB 内且不完整
头信息的技能仅保留手动调用。新增原生 Persistent 持续推理模式：`gpt-6.3-astra` 在 OpenAI Responses API 使用 API 密钥时可从推理
选择器、`/effort persistent` 或 `--effort persistent` 启用，可运行最长 24 小时，运行时回放 API 返回的
截止时间与时钟项并在过期时报告错误；恢复会话时重复传入相同的 `--model` 不再覆盖已保存的会话设置
（如显式推理强度）；粘贴大段文本时的图片路径扫描改为线性时间，避免无分隔文本卡顿；桌面端查找默认
只搜索用户消息与最终回复，可选择“包含执行过程”或一键切换到执行过程搜索。受信任项目在打开时后台预热文件快照，
首条命令最多等待 2 秒（Windows 为 5 秒）后先运行并在本回合提示无法撤销；两次连续超时后本次会话关闭撤销；
在终端和浏览器中可在对话中途把会话切换到另一已保存连接的模型（转换记录格式并按模型适配推理强度），
`/model` 选择器按连接分页；后台自动同步模型价格与上下文窗口并优先采用厂商自己的定价；自动主题首次启动不再
静默退出；无头 `--fork` 在副本中继续且不改动原会话，原会话在别处运行时也可复制（只复制完整日志行）；回退与
历史分页中的图片编号保持稳定；持久 MCP 服务器繁忙时视为存活，并发启动被串行化；被拒绝的压缩不再重复支付
同一摘要；修复消息跳转与输出打印之间的死锁；清空输入框后恢复下一问题建议；Linux 桌面运行时改用便携 Python
并在 Debian 12 上验证启动；桌面端使用已安装的 Copilot SDK 并显示登录错误；撤销不会删除已删除文件位置上的
文件夹或未跟踪文件，而是提示先移走；Web 界面把进行中发出的消息之前的工作折叠到该消息上方；Web 界面与导出
页面统一字号与圆角变量、折叠每轮工作、支持代码高亮与本地文件链接降级，窄布局更紧凑；CI 对少量失败的测试
重试一次并报告不稳定测试，macOS 浏览器测试分为四片；无头模式的启动错误与中断返回结构化 JSON 结果并保留退出码。
0.2.0 预览同步了最后 8 个官方提交：远程 MCP 服务器支持浏览器 OAuth 登录（`freehand mcp login/logout`，首次 401
自动打开浏览器，令牌保存在 `~/.freehand/mcp-oauth.json` 并按需续期）；终端 `/model` 选择器显示标准的输入、缓存读、
缓存写与输出价格（每百万 token，未知与零分开）；同轮内下一次保存前的第二次 transcript 编辑不再重复或丢条目；
排队消息使用本轮中途切换的模型、连接与推理强度，切换失败时把排队消息原样退回；被 API 拒绝的 transcript 编辑会
保留新增与排队的消息、附件和已完成的工具结果（重启后同样有效）；上游预览版发布加入 Windows x64 安装包
（`Freehand-Setup-VERSION.exe`，安装、启动、重装、卸载后才允许发布）；终端每天后台检查 PyPI 新版本并提示
`freehand update`（`update_check` 或 `FREEHAND_NO_UPDATE_CHECK=1` 可关）；版本号升至 0.2.0 Preview。
2026-12-27 再同步 7 个官方提交：`/api/models` 一次读取同步的模型目录再列出各模型的推理强度（网关的上百个模型不再重复
解析几 MB 的 models.json），新会话只查一次上下文窗口；侧栏概览只问一次 git 目录（信任、项目键、是否有仓库都由它得出），
文件 @ 补全对同名路径去重并减少逐项开销；界面翻译只处理变化的区域，侧栏更新不再重扫整段对话；新会话经一次概览就出现在
侧栏，慢服务下先到的概览答案不再被丢弃，定时刷新在上一回答未到（30 秒内）时不再叠加请求；服务很慢时所选项目从点击起就
显示在欢迎页（名称带加载动画）并拥有自己的草稿，首条消息显示“正在开始会话…”占位，没发出去时保留为原处草稿并可一键
“回到那里”；长回复按每次绘制耗时自适应降频，滚动和输入保持流畅；跟随另一窗口的会话时增量追加日志，保留展开的步骤、
滚动位置与查找结果位置。
2026-12-28 再同步 29 个官方提交：侧栏摘要与已缓存的会话立即显示、只在文件变化时重读，运行中会话的侧栏计时与等待回答标签实时更新；
Go anywhere 与侧栏会话搜索使用本地 SQLite 索引并增量更新；切换会话期间当前会话保持实时连接，读取可中止并报告超时，
第二次提交 shell 不会重复创建会话；桌面端在 Windows 移除标题栏与菜单栏（页面自绘可拖拽顶栏与窗口按钮，随主题换色）、
任务栏显示未读计数并启用回复通知、编辑区提供原生右键菜单（撤销/重做/剪切/复制/粘贴/全选）；Web 终端组合字符与基字符同格显示；
终端日志拖选对 CJK 使用显示列映射；回复中的围栏 Markdown 代码块可预览或查看源码；忽略文件在回合中更改 .gitignore 后撤销
与单文件还原不再被当成新文件；中断的 Anthropic 流会重试，意外的回合失败会持久化并可在重新加载后从已保存对话重试
（仅接受当前失败且不会排队）；完成及缓冲的回复立即完整显示，不再重放打字动画；新会话首条消息立即显示，慢服务时随后给出
“正在开始会话…”；模型列表、问题、重试框与长文本布局优化；终端与 Web 可逐题跳转并整组提交或跳过问题，引用待回答问题并保留
已起草分组，Responses 提供推理强度选择提示并允许省略 request ID；侧栏条数可配置（`web_sidebar_limits`）并新增用户设置
JSON Schema 与测试；外部文件链接可“显示所在文件夹”并“复制路径”；macOS 磁盘映像窗口显示标语并隐藏背景图标的隐藏文件；
项目可重命名（仅改侧栏显示名，不动文件夹）；模型列表在设置变更后忽略过期响应。
[上游变更](https://github.com/microsoft/FreeHand/compare/v0.1.6...5052c5e71852cfef2aa38a565363526aa48c5aad)

## Windows 本地更新 · 2026-12-24

- **插件体系（第三方扩展）**：新增 `~/.freehand/plugins/<id>/plugin.json` 的文件夹式插件。把 Windows 安装包发给别人后，
  任何人都能编写并安装插件来定制自己的 FreeHandWindows，无需重新构建，升级安装包也不会覆盖用户插件。
  插件可贡献状态栏组件、侧边面板标签、设置卡片、斜杠命令、技能、hooks、MCP 服务、外部动作 RPC
  （`freehand plugin call`）以及显式声明的模型工具；Web/桌面端新增 **设置 → 插件** 页面，可启用/停用、修改设置、
  复制插件路径、安装 `.zip`、移除插件和一键生成模板，CLI 提供 `freehand plugin new/list/validate/enable/disable/call/pack/install/remove`。
  只有用户自己安装的插件可以运行代码或向模型添加工具；项目目录 `.freehand/plugins` 仅在信任文件夹生效且只允许命令与技能。
  详见 [插件开发指南](port/docs/plugins.md)。
- **Windows 插件运行时**：插件动作和工具使用任意语言的独立进程（JS 自动复用 Node 或桌面端 Electron，Python/PowerShell/cmd/bash
  脚本按后缀识别），通过 stdin/stdout JSON 通信；插件数据保存在 `~/.freehand/plugin-data/<id>/`。
- **插件打包、安装与共享**：新增 `freehand plugin pack/install/remove` 以及设置页的 `.zip` 上传安装与两段确认移除；
  安装前校验清单与文件，拒绝越界路径、符号链接和加密压缩包，旧版本与已移除插件移入 `~/.freehand/plugin-trash/` 便于恢复。
- **插件共享状态与页面联动**：`ctx.storage` 与动作/工具共享 `~/.freehand/plugin-data/<id>/state.json`
  （`FREEHAND_PLUGIN_STATE`），设置保存后立即更新 `ctx.settings` 并触发 `settings` 事件，页面脚本错误直接显示在插件卡片上。

## Windows 本地更新 · 2026-12-15

- **Computer Use（自动电脑操作，原生后端）**：FreeHand 自带 Windows 原生 Computer Use 后端（`freehand cua serve`），
  不再依赖 DeepSeek Harness。内置 `computer-use` MCP 预设（`freehand_cua`）提供 `cua_get_api_reference`、
  `cua_run_code` 和 `cua_reset`：窗口枚举、UI Automation 辅助功能树与元素操作、窗口 PNG 截图、后台窗口消息输入以及
  前台 `SendInput` 键鼠输入；`cua_run_code` 运行 TypeScript/JavaScript 并跨调用保留变量与窗口对象。桌面端自动复用
  内置 Electron 运行时，独立 CLI 需要 Node.js 22+（或 `FREEHAND_NODE`）。
  [自动电脑操作说明](port/docs/computer-use.md)
- **命令行与检查**：`freehand mcp add --builtin computer-use` 或 Web **设置 → MCP 服务 → 内置推荐 → 自动电脑操作**
  一键添加；`freehand cua probe` 查看能力、JS 运行时和当前应用；`freehand doctor` 显示原生后端、JS 运行时及预设状态。
- **模型**：DeepSeek 服务预设默认模型更新为 `deepseek-flash`（DeepSeek-V4.1-Flash-1214）。
- **后台操作、实时预览与虚拟指针**：原生后端默认通过后台窗口消息操作，不抢占焦点；**设置 → 自动电脑操作** 新增
  「显示实时预览」「显示操作动画」「允许请求使用系统鼠标和键盘」三个开关。模型操作窗口时，会话右下方出现小窗实时
  预览（约 0.7 秒刷新、仅读取目标窗口、不抢焦点），并显示虚拟指针与点击/滚动/拖拽/输入动画；关闭动画后指针直接
  定位，关闭系统键鼠后 `systemInput` 为 false、全部输入走后台窗口消息。
- **查看截图**：新增 `freehand image PATH...`，把 MCP 返回的截图按当前提供方的原生格式写入会话
  `transcript.json`，模型在下一轮即可看到；另附内置 `computer-use` 技能记录 FreeHand 侧调用流程。
- **MCP 配置**：stdio 服务器可设置默认 `timeout`（秒）与持久守护进程的 `idle_s`，`freehand mcp tools` / `call`
  在未指定 `--timeout` 时使用服务器配置。

## Windows 本地更新 · 2026-12-11

- 在集成终端的 `+` 旁选择 Git Bash、PowerShell 7、Windows PowerShell 或命令提示符。行模式的“打开控制台”使用当前标签
  的 shell。Git Bash 从现有终端启动时使用当前 PATH，避免 MCP 和 ACP 命令误调用其他 Freehand 安装。
  [Windows 终端说明](port/docs/windows.md#web-terminal)
- 从资源管理器把文件夹拖到桌面端左侧“项目”即可打开。原会话的草稿会保留，新项目沿用现有的信任确认流程。
- 文件面板分批加载，筛选和排序覆盖当前目录的全部文件。活动和用量页面只读取所需的界面状态，避免载入草稿附件。
  [工作台说明](port/docs/workbench.md#files-and-context-boundaries)
- 回复中的链接使用本地图标，桌面原生操作仅由 Freehand 主页面发起。[安全说明](port/docs/security.md)

## Windows 本地更新 · 2026-12-10

- `mcp add --persistent` 在 Windows 上可用（`freehand mcp stop NAME` 可立即结束它）：守护进程只监听 `127.0.0.1`
  的随机端口，端口和随机 token 写入 `~/.freehand/mcp/`（由用户配置目录的 ACL 保护），空闲 5 分钟后自动退出并删除
  状态文件；启动失败时同一目录会留下日志。
- Git Bash / mintty 检测改为识别 MSYS 伪终端管道。此前 `isatty()` 会把 NUL 设备也当成终端，导致以 DEVNULL 启动的
  子进程被 winpty 重新拉起后立刻失败（持久 MCP 守护进程正是这样启动的）。
- 原子写入（会话 `meta.json`/`transcript.json`、设置、凭据、Web 状态）在 Windows 上会短暂重试：Windows 在文件被
  读取方打开时拒绝 `os.replace`（WinError 5/32），此前并发保存会在后台线程抛出 `PermissionError`。
- 真实浏览器测试套件现在能在 Windows 上跑：`FREEHAND_CHROME` 可指向 Chrome for Testing 或已安装的 Chrome
  （`_find_chrome` 也会查找常见安装目录），并修掉了三处 POSIX 假设：文本附件按平台换行写入、符号链接用例缺少
  权限跳过、快照用例把路径分隔符硬编码成 `/`。
- 快照不再收录项目目录中的 Freehand 自身文件：`FREEHAND_HOME` 位于项目内时，检查点会把快照仓库自己再存一遍、
  导致仓库指数增长（`git add -A` 从毫秒变成数秒）；测试夹具的假 home 也移到被测目录之外。
- 被拒绝的 POST 会读完请求体再关闭连接，避免 Windows 连接的 RST 抢在 403 响应之前；被停止的 `!command` 不再
  等待残留孙进程关闭输出管道（`taskkill /T` 偶尔漏掉刚启动的 `sleep`）。
- 平台审计修复：`npx` 等 `.cmd` 包装程序可直接作为 MCP 命令与编辑器启动；`freehand web --port`、登录回调和预览
  服务器在端口被占用时明确失败，不再让第二个进程“共用”端口；快照的跨进程锁改用 `msvcrt`，并发保存不再因
  `index.lock` 让 undo 失效；Git 输出按 UTF-8 解码（安装版 Python 3.12 默认 ANSI 代码页）；
  `shell_environment_policy` 的 `core` 保留 Windows 必需变量；`/undo` 能删除只读文件；TUI 复制使用系统剪贴板 API。
- 桌面与 Web UI 审计修复：“在文件夹中显示”不再误报失败（explorer.exe 成功时也返回 1）；集成终端支持 Ctrl+V 粘贴；
  Windows 预览版更新指向官方 NSIS 安装包下载；桌面“另存为”覆盖已存在文件可用；保存的窗口位置不在任何显示器上时
  由系统重新摆放；`install.ps1` 在 Freehand 正在运行时会先提示退出；便携版会清理一周前的旧 CLI 运行时。
- 更新体验与安装器健壮性：更新对话框选“稍后”会记住该版本，启动检查不再每次追问（手动检查或出现新版本时仍提示）；
  `install.ps1` 不再因 `uv tool dir --bin` 的多行/非零管线状态误判安装失败。
- 运行时与集成审计修复：Windows 上并发刷新登录令牌现在跨进程串行，不再互相作废；行模式终端 Ctrl-C 只停止正在运行的命令、
  终端继续可用（Windows 作业对象跟踪 Git Bash fork 出来的进程）；PowerShell/cmd 输出按控制台代码页解码，中文不再乱码；
  `freehand mcp` 关闭 stdio 服务器时结束整个进程树；ACP 停止服务器改为有界等待；过大的图片在读取前按文件大小拒绝。
- 无障碍审计修复：发送、错误与完成通过 live region 播报；对话框以标题命名并把焦点还给打开者；`/` 与 `@` 提示列表接入
  combobox 语义与点击激活；次要文字和占位符在明暗主题下都达到 WCAG AA 对比度；强制色彩模式下菜单保留焦点环；终端输出是
  命名 log 且焦点可见；抽屉打开时焦点移入；Activity 按钮播报数量与状态。
- 安全与健壮性：`freehand mcp` 错误文本会脱敏服务器 stderr 中的凭据（该文本会进入模型可见的工具输出）；会话标题与 ACP
  绑定对 `session.json` 的更新改为跨进程串行；`freehand doctor` 报告 Windows 长路径支持；失败的界面测试不再让 pytest 挂起。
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

## v0.1.4 移植验证

在 Windows 10 19045 / Python 3.15 上（2026-12-10，最新一次完整运行）：

- 完整非浏览器测试：**2130 passed, 72 skipped**（跳过的都是 POSIX PTY、符号链接、POSIX 文件名等 Windows 不适用项）；
  分 3 片并行执行，三片全部通过。
- 真实浏览器测试（Chrome for Testing 159，用 `FREEHAND_CHROME` 指定）：**456 passed, 5 skipped**，覆盖 Web UI 交互、
  工作台、文件预览、快照仓库、会话流和设置面板。
- Windows 专项测试（`tests/test_windows_port.py`）50 passed：shell 发现、路径转换、命令行拆分、锁、原子写入重试、
  Mintty 管道识别、持久 MCP 守护进程、ConPTY 启动参数、.cmd 包装程序、独占端口、core 环境变量、
  安装器语法与运行中占用检查、行模式终端 Ctrl-C、shell 输出编码、MCP 进程树清理、桌面配置和 `freehand doctor`。
- ConPTY 在重定向输出下也能工作：子进程现在带 `STARTF_USESTDHANDLES` 启动（此前它会拿到父进程的管道，集成终端
  始终为空、`freehand doctor` 报 ConPTY 不可用）。`freehand doctor` 现在显示 `✓ terminal  ConPTY output verified`，
  浏览器集成终端使用真正的 pty 模式（Ctrl-C、全屏程序可用）。
- 桌面端检查：`npm audit`、构建依赖契约、更新与签名契约全部通过。
- 桌面端从当前源码重新构建（Electron 45.3.4，本地 `electronDist` 缓存）：内置 CLI 与 `win-unpacked` 资源内的
  CLI 都是 `freehand 0.1.4`（`build-id` 一致，本轮 `cb3e7b85…`）；Electron smoke 显示页面与中文菜单正常。
- Windows x64 发行包验证通过：NSIS 安装（静默安装到临时目录，安装后的 CLI 为 `freehand 0.1.4`）、静默卸载后
  目录删除干净；便携版启动、服务退出和临时解包清理见上一轮验证。
- PowerShell 安装脚本已用独立 uv 工具目录验证，调用脚本时可以位于源码目录之外。
- `uv tool install` 装出的 CLI 用本机假模型服务器做过端到端验证：`freehand -p "say hi"` 完成了一个回合、
  写入会话目录并打印状态行（Python 3.12 运行时，不接触真实 API）。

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

默认输出目录为 `desktop/dist`，其中会生成 `Freehand-0.1.6-x64.exe` 和 `Freehand-0.1.6-x64-portable.exe`。

## 测试

```powershell
cd D:\FreeHandWindows\port
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
.venv\Scripts\python -m pytest -q -m "not browser"
```

CI（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）的 Core 矩阵包含 `windows-latest`
（Python 3.10/3.14，各 3 片并行），安装脚本作业也会在 Windows 上跑一遍 `install.ps1` 并验证装好的
`freehand.exe --version`；浏览器套件在 CI 中由 Linux、macOS 和 Windows 各 3 片覆盖（Windows 使用 runner 预装的 Chrome），
本地 Windows 也可用 `FREEHAND_CHROME` 指定 Chrome。

## 已知限制

功能、安全、性能和界面的后续事项记录在[Windows 对齐评估与跟进清单](port/docs/windows-parity.md)。

- 需要 POSIX 文件名（含反斜杠、引号、换行）的测试在 Windows 上无意义，已跳过。
- Git 无法创建文件夹名含双引号的工作树；Freehand 自己的工作树使用安全名称，不受影响。
- 没有可用 ConPTY 的受限/远程会话中，Web 终端回退为行模式（普通命令可用，`vim` 等全屏程序不可用）。
- 预览版安装包未签名，SmartScreen 可能提示未知发布者。

## 结构

```
port/                 Freehand 源码（Windows 移植）
  install.ps1         Windows 安装脚本
  docs/windows.md     Windows 平台说明、限制与排错
  docs/computer-use.md Computer Use（DSH CUA）配置、权限与排错
  src/freehand/
    runtime/host.py   跨平台 shell / 进程 / 锁 / 路径基础层
    winpty.py         ConPTY 实现
    terminals.py      Web 终端（ConPTY + 行模式回退）
  desktop/            桌面端（Windows 打包配置与 bundle-cli.js）
  tests/test_windows_port.py
```

---

## English summary

[Windows downloads](https://github.com/PinBoDHua/FreeHandWindows/releases) ·
[Code signing policy](CODE_SIGNING.md)

The first Windows preview is an **unsigned** community build. The desktop app includes Python. Terminal users on
Python 3.10 can send images that fit the model limit. For automatic resizing, use Python 3.11+, the web UI or desktop.

This workspace contains a native **Windows port of microsoft/FreeHand**, based on upstream v0.1.6 (`e4bfb39`). The
CLI, TUI, web UI, ACP integration and desktop app run natively (no WSL required). The single
`bash` tool uses Git for Windows' POSIX bash (never WSL) and falls back to PowerShell when Git is absent. The port
also adds `install.ps1`, Windows session locks,
ConPTY web terminals with a line-mode fallback, winpty re-exec for Git Bash/mintty, CRLF/LF and path fixes, ACP stdio
and TCP MCP transport (including `--persistent` daemons), a native Windows Computer Use backend (a built-in
`computer-use` MCP preset, TypeScript `cua_run_code` programs and `freehand image` for MCP screenshots), and Windows
desktop packaging (NSIS/portable + `icon.ico`).

Previous v0.1.4 verification on Windows 10: **2130 passed, 72 skipped** in the non-browser suite, **456 passed, 5 skipped**
in the real-browser suite (Chrome for Testing 159), plus 50 Windows-specific tests. The Windows desktop build produces
both the NSIS installer and a portable executable, each with a bundled CLI.

See [`port/docs/windows.md`](port/docs/windows.md) for details.
