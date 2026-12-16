"""Curated MCP servers and Agent Skills that ship with this port.

Nothing here is enabled behind the person's back: an MCP preset is a command or URL saved to
``mcp_servers`` only when added, and a built-in skill is copied into ``$FREEHAND_HOME/skills`` only when installed.
The catalog itself is offline, so the settings pages and ``freehand mcp catalog`` / ``freehand skills builtin``
work without a network request.

Preset specs use ``{home}`` for the user's home folder and ``{freehand_home}`` for Freehand's data folder;
they are filled in when the preset is turned into a config entry. Secrets are never stored in the catalog: the
presets reference environment variables with ``${NAME}``, which the MCP client expands from the environment.
"""
from __future__ import annotations

import copy
import os
import secrets
import shutil
import tempfile
from pathlib import Path
from typing import Any

from freehand.runtime import auth

ROOT = Path(__file__).resolve().parent
SKILLS_DIR = ROOT / "builtin_skills"

# Each entry is a preset the person can add in one click. "requires" names what has to be installed or obtained
# outside Freehand; "env" lists the variables whose values the preset reads from the environment.
MCP_CATALOG: list[dict[str, Any]] = [
    {
        "id": "fetch", "name": "fetch", "title": "Fetch", "category": "core",
        "description": "Fetch a URL and convert the page to Markdown for reading.",
        "zh": "抓取网页并转换为 Markdown 文本。",
        "repo": "https://github.com/modelcontextprotocol/servers/tree/main/src/fetch",
        "requires": ["uv"], "env": [],
        "spec": {"command": "uvx", "args": ["mcp-server-fetch"]},
    },
    {
        "id": "time", "name": "time", "title": "Time", "category": "core",
        "description": "Current time in any timezone, and timezone conversion.",
        "zh": "查询任意时区的当前时间并进行时区转换。",
        "repo": "https://github.com/modelcontextprotocol/servers/tree/main/src/time",
        "requires": ["uv"], "env": [],
        "spec": {"command": "uvx", "args": ["mcp-server-time"]},
    },
    {
        "id": "memory", "name": "memory", "title": "Memory", "category": "core",
        "description": "Persistent knowledge-graph memory stored in Freehand's home folder.",
        "zh": "把知识图谱记忆保存在 Freehand 主目录中，跨会话复用。",
        "repo": "https://github.com/modelcontextprotocol/servers/tree/main/src/memory",
        "requires": ["Node.js"], "env": [],
        "spec": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"],
                 "env": {"MEMORY_FILE_PATH": "{freehand_home}/mcp-memory.json"}},
    },
    {
        "id": "sequential-thinking", "name": "sequential-thinking", "title": "Sequential Thinking", "category": "core",
        "description": "Structured step-by-step reasoning for complex problems.",
        "zh": "为复杂问题提供分步推演的结构化思考工具。",
        "repo": "https://github.com/modelcontextprotocol/servers/tree/main/src/sequentialthinking",
        "requires": ["Node.js"], "env": [],
        "spec": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-sequential-thinking"]},
    },
    {
        "id": "filesystem", "name": "filesystem", "title": "Filesystem", "category": "core",
        "description": "Read, search and edit files under your home folder through MCP.",
        "zh": "通过 MCP 读取、搜索和编辑用户主目录中的文件。",
        "repo": "https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem",
        "requires": ["Node.js"], "env": [],
        "spec": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "{home}"]},
    },
    {
        "id": "markitdown", "name": "markitdown", "title": "MarkItDown", "category": "docs",
        "description": "Convert PDF, Office documents, images and audio to Markdown.",
        "zh": "把 PDF、Office 文档、图片和音频转换为 Markdown。",
        "repo": "https://github.com/microsoft/markitdown",
        "requires": ["uv"], "env": [],
        "spec": {"command": "uvx", "args": ["markitdown-mcp"]},
    },
    {
        "id": "context7", "name": "context7", "title": "Context7", "category": "docs",
        "description": "Up-to-date library documentation and code examples, matched to the version in use.",
        "zh": "按库和版本检索最新的官方文档与代码示例。",
        "repo": "https://github.com/upstash/context7",
        "requires": [], "env": [],
        "spec": {"url": "https://mcp.context7.com/mcp"},
    },
    {
        "id": "microsoft-learn", "name": "microsoft-learn", "title": "Microsoft Learn", "category": "docs",
        "description": "Official Microsoft documentation for Azure, .NET, Windows, Power Platform and more.",
        "zh": "检索微软官方文档：Azure、.NET、Windows、Power Platform 等。",
        "repo": "https://github.com/MicrosoftDocs/mcp",
        "requires": [], "env": [],
        "spec": {"url": "https://learn.microsoft.com/api/mcp"},
    },
    {
        "id": "playwright", "name": "playwright", "title": "Playwright", "category": "browser",
        "description": "Drive a browser through accessibility snapshots: navigate, click, fill forms and screenshot.",
        "zh": "通过可访问性快照操作浏览器：导航、点击、填表、截图。",
        "repo": "https://github.com/microsoft/playwright-mcp",
        "requires": ["Node.js", "Chrome or Edge"], "env": [],
        "spec": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
    },
    {
        "id": "chrome-devtools", "name": "chrome-devtools", "title": "Chrome DevTools", "category": "browser",
        "description": "Inspect and debug web pages with Chrome DevTools: console, network and performance traces.",
        "zh": "使用 Chrome DevTools 检查与调试网页：控制台、网络请求、性能分析。",
        "repo": "https://github.com/ChromeDevTools/chrome-devtools-mcp",
        "requires": ["Node.js 22+", "Chrome"], "env": [],
        "spec": {"command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"]},
    },
    {
        "id": "computer-use", "name": "freehand_cua", "title": "Computer Use", "category": "computer",
        "description": "Observe and operate Windows desktop applications with FreeHand's native backend: "
                       "accessibility tree, screenshots, mouse, keyboard and UI Automation actions.",
        "zh": "使用 FreeHand 原生 Windows 后端自动电脑操作桌面应用：辅助功能树、截图、鼠标、键盘和 UI "
              "Automation 操作。",
        "repo": "https://github.com/PinBoDHua/FreeHandWindows",
        "requires": ["Windows 10/11 x64", "Node.js 22+ (bundled with the desktop app)",
                     "DeepSeek-V4.1-Flash-1214 (deepseek-flash)"], "env": [],
        # One persistent stdio connection keeps cua_run_code variables and App/Window objects alive between calls.
        "spec": {"command": "{freehand}", "args": ["cua", "serve"], "persistent": True, "timeout": 600,
                 "idle_s": 1800},
    },
    {
        "id": "github", "name": "github", "title": "GitHub", "category": "platform",
        "description": "GitHub repositories, issues, pull requests and code search.",
        "zh": "操作 GitHub 仓库、议题、拉取请求与代码搜索。",
        "repo": "https://github.com/github/github-mcp-server",
        "requires": ["GitHub personal access token"], "env": ["GITHUB_PERSONAL_ACCESS_TOKEN"],
        "spec": {"url": "https://api.githubcopilot.com/mcp/",
                 "headers": {"Authorization": "Bearer ${GITHUB_PERSONAL_ACCESS_TOKEN}"}},
    },
    {
        "id": "exa", "name": "exa", "title": "Exa", "category": "search",
        "description": "Neural web search, page fetching and multi-step research.",
        "zh": "语义网络搜索、网页抓取与多步研究。",
        "repo": "https://github.com/exa-labs/exa-mcp-server",
        "requires": ["Exa API key"], "env": ["EXA_API_KEY"],
        "spec": {"url": "https://mcp.exa.ai/mcp", "headers": {"Authorization": "Bearer ${EXA_API_KEY}"}},
    },
    {
        "id": "brave-search", "name": "brave-search", "title": "Brave Search", "category": "search",
        "description": "Privacy-focused web, image, video and news search.",
        "zh": "注重隐私的网页、图片、视频与新闻搜索。",
        "repo": "https://github.com/brave/brave-search-mcp-server",
        "requires": ["Brave Search API key"], "env": ["BRAVE_API_KEY"],
        "spec": {"command": "npx", "args": ["-y", "@brave/brave-search-mcp-server", "--transport", "stdio"],
                 "env": {"BRAVE_API_KEY": "${BRAVE_API_KEY}"}},
    },
    {
        "id": "tavily", "name": "tavily", "title": "Tavily", "category": "search",
        "description": "Web search and research built for AI agents.",
        "zh": "面向 AI 代理的网页搜索与内容研究。",
        "repo": "https://github.com/tavily-ai/tavily-mcp",
        "requires": ["Tavily API key"], "env": ["TAVILY_API_KEY"],
        "spec": {"command": "npx", "args": ["-y", "tavily-mcp@latest"],
                 "env": {"TAVILY_API_KEY": "${TAVILY_API_KEY}"}},
    },
    {
        "id": "firecrawl", "name": "firecrawl", "title": "Firecrawl", "category": "search",
        "description": "Scrape, crawl and search websites, returning clean Markdown.",
        "zh": "抓取、爬取和搜索网站，并返回干净的 Markdown。",
        "repo": "https://github.com/firecrawl/firecrawl-mcp-server",
        "requires": ["Firecrawl API key"], "env": ["FIRECRAWL_API_KEY"],
        "spec": {"command": "npx", "args": ["-y", "firecrawl-mcp@latest"],
                 "env": {"FIRECRAWL_API_KEY": "${FIRECRAWL_API_KEY}"}},
    },
    {
        "id": "supabase", "name": "supabase", "title": "Supabase", "category": "platform",
        "description": "Inspect and manage Supabase projects; this preset runs in read-only mode.",
        "zh": "查看和管理 Supabase 项目；此预设以只读模式运行。",
        "repo": "https://github.com/supabase-community/supabase-mcp",
        "requires": ["Supabase access token"], "env": ["SUPABASE_ACCESS_TOKEN"],
        "spec": {"command": "npx", "args": ["-y", "@supabase/mcp-server-supabase@latest", "--read-only"],
                 "env": {"SUPABASE_ACCESS_TOKEN": "${SUPABASE_ACCESS_TOKEN}"}},
    },
    {
        "id": "sentry", "name": "sentry", "title": "Sentry", "category": "platform",
        "description": "Sentry issues, traces and error details.",
        "zh": "查看 Sentry 议题、链路追踪与错误详情。",
        "repo": "https://github.com/getsentry/sentry-mcp",
        "requires": ["Sentry auth token"], "env": ["SENTRY_ACCESS_TOKEN"],
        "spec": {"url": "https://mcp.sentry.dev/mcp",
                 "headers": {"Authorization": "Sentry-Bearer ${SENTRY_ACCESS_TOKEN}"}},
    },
]

# Shorter display text than the upstream descriptions, which are written to trigger the model and can run long.
# Each skill directory is copied whole, including its LICENSE.txt and scripts, from the upstream repositories.
SKILL_INFO: dict[str, dict[str, str]] = {
    "pdf": {
        "summary": "Read, extract, merge, split, fill and create PDF files, including scanned OCR.",
        "zh": "读取、提取、合并、拆分、填写表单和创建 PDF，支持扫描件 OCR。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/pdf",
    },
    "docx": {
        "summary": "Create, read, edit and comment on Word documents and templates.",
        "zh": "创建、读取、编辑和批注 Word 文档与模板。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/docx",
    },
    "xlsx": {
        "summary": "Create, edit and analyze Excel spreadsheets, formulas and charts.",
        "zh": "创建、编辑和分析 Excel 表格、公式与图表。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/xlsx",
    },
    "pptx": {
        "summary": "Create, edit and inspect PowerPoint slide decks and templates.",
        "zh": "创建、编辑和检查 PowerPoint 演示文稿与模板。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/pptx",
    },
    "frontend-design": {
        "summary": "Design guidance for distinctive, intentional UI instead of templated defaults.",
        "zh": "前端界面设计指南：做出有辨识度的排版、配色与布局，避免模板感。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/frontend-design",
    },
    "webapp-testing": {
        "summary": "Test local web apps with Playwright: click through UI, capture screenshots and browser logs.",
        "zh": "使用 Playwright 测试本地 Web 应用：操作界面、截图并查看浏览器日志。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/webapp-testing",
    },
    "computer-use": {
        "summary": "Operate desktop apps with DeepSeek Harness Computer Use: call cua_run_code and view screenshots.",
        "zh": "通过 DeepSeek Harness 自动电脑操作桌面应用：调用 cua_run_code 并查看截图。",
        "source": "FreeHand Windows", "license": "MIT",
        "repo": "https://github.com/PinBoDHua/FreeHandWindows/tree/main/port/src/freehand/builtin_skills/computer-use",
    },
    "mcp-builder": {
        "summary": "Guide and templates for building high-quality MCP servers in Python or TypeScript.",
        "zh": "用 Python 或 TypeScript 构建高质量 MCP 服务的指南与模板。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/mcp-builder",
    },
    "skill-creator": {
        "summary": "Create, improve, evaluate and package new Agent Skills.",
        "zh": "创建、改进、评测并打包新的 Agent Skills。",
        "source": "anthropics/skills", "license": "Apache-2.0",
        "repo": "https://github.com/anthropics/skills/tree/main/skills/skill-creator",
    },
    "systematic-debugging": {
        "summary": "Find the root cause before trying fixes: reproduce, gather evidence, test hypotheses.",
        "zh": "先定位根因再修复：复现问题、收集证据、验证假设。",
        "source": "obra/superpowers", "license": "MIT",
        "repo": "https://github.com/obra/superpowers/tree/main/skills/systematic-debugging",
    },
    "test-driven-development": {
        "summary": "Write a failing test first, then the smallest change that makes it pass.",
        "zh": "先写失败测试，再做最小实现让测试通过。",
        "source": "obra/superpowers", "license": "MIT",
        "repo": "https://github.com/obra/superpowers/tree/main/skills/test-driven-development",
    },
    "verification-before-completion": {
        "summary": "Run and read verification output before claiming work is complete.",
        "zh": "在宣称任务完成前实际运行检查并核对输出。",
        "source": "obra/superpowers", "license": "MIT",
        "repo": "https://github.com/obra/superpowers/tree/main/skills/verification-before-completion",
    },
    "receiving-code-review": {
        "summary": "Evaluate review feedback rigorously instead of agreeing blindly.",
        "zh": "严谨评估代码评审意见，而不是盲目接受。",
        "source": "obra/superpowers", "license": "MIT",
        "repo": "https://github.com/obra/superpowers/tree/main/skills/receiving-code-review",
    },
}


def mcp_preset(preset_id: str) -> dict[str, Any] | None:
    """The catalog entry with this ID, or None."""
    return next((entry for entry in MCP_CATALOG if entry["id"] == preset_id), None)


def _fill(value: Any, home: Path, freehand_home: Path) -> Any:
    if isinstance(value, str):
        return value.replace("{home}", str(home)).replace("{freehand_home}", str(freehand_home))
    if isinstance(value, list):
        return [_fill(item, home, freehand_home) for item in value]
    if isinstance(value, dict):
        return {key: _fill(item, home, freehand_home) for key, item in value.items()}
    return value


def mcp_spec(preset_id: str) -> dict[str, Any]:
    """The config.json spec for a preset, with home placeholders filled in and no catalog metadata."""
    entry = mcp_preset(preset_id)
    if entry is None:
        raise KeyError(preset_id)
    spec = _fill(copy.deepcopy(entry["spec"]), Path.home(), auth.home())
    if spec.get("command") == "{freehand}":
        import sys
        frozen = bool(getattr(sys, "frozen", False))
        spec["command"] = sys.executable
        spec["args"] = [*([] if frozen else ["-m", "freehand"]), *map(str, spec.get("args") or [])]
    return spec


def _target(spec: dict[str, Any]) -> dict[str, Any]:
    return {key: spec[key] for key in ("command", "args", "env", "url", "headers", "cwd") if key in spec}


def mcp_installed_name(configured: dict[str, dict[str, Any]], preset_id: str) -> str | None:
    """The server name already configured for this preset, matched by default name or by the same target."""
    entry = mcp_preset(preset_id)
    if entry is None:
        return None
    if entry["name"] in configured:
        return entry["name"]
    wanted = _target(mcp_spec(preset_id))
    return next((name for name, spec in configured.items() if _target(spec) == wanted), None)


def mcp_catalog_view(configured: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Catalog entries for the settings page and the command line, without exposing the raw spec."""
    from freehand import mcp
    configured = configured or {}
    rows: list[dict[str, Any]] = []
    for entry in MCP_CATALOG:
        installed = mcp_installed_name(configured, entry["id"])
        rows.append({
            **{key: copy.deepcopy(entry[key]) for key in
               ("id", "name", "title", "category", "description", "zh", "repo", "requires", "env")},
            "target": mcp.describe(mcp_spec(entry["id"])),
            "installed": bool(installed), "installed_as": installed,
        })
    return rows


def skill_catalog() -> list[dict[str, Any]]:
    """The bundled skills as the settings page shows them, with their install state."""
    from freehand import session
    installed_root = auth.home() / "skills"
    rows: list[dict[str, Any]] = []
    for name in sorted(SKILL_INFO):
        path = SKILLS_DIR / name / "SKILL.md"
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        metadata = session.front_matter(text[:8000])
        info = SKILL_INFO[name]
        rows.append({
            "name": name,
            "description": " ".join((metadata.get("description") or "").split())[:500],
            "summary": info["summary"], "zh": info["zh"],
            "source": info["source"], "repo": info["repo"], "license": info["license"],
            "installed": (installed_root / name / "SKILL.md").is_file(),
        })
    return rows


def install_skill(name: str, *, replace: bool = False) -> Path:
    """Copy a bundled skill into ``$FREEHAND_HOME/skills/NAME``. Returns where it was installed."""
    if name not in SKILL_INFO or not (SKILLS_DIR / name / "SKILL.md").is_file():
        raise KeyError(name)
    root = auth.home() / "skills"
    root.mkdir(parents=True, exist_ok=True)
    target = root / name
    if target.is_symlink():
        raise OSError(f"{target} is a link; refusing to replace it")
    if target.exists() and not replace:
        raise FileExistsError(str(target))
    stage = Path(tempfile.mkdtemp(prefix=f".{name}-", dir=root))
    try:
        content = stage / "content"
        shutil.copytree(SKILLS_DIR / name, content)
        backup = None
        if target.exists():
            backup = root / f".{name}.old-{secrets.token_hex(4)}"
            os.replace(target, backup)
        try:
            os.replace(content, target)
        except OSError:
            if backup is not None and not target.exists():
                os.replace(backup, target)
            raise
        finally:
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return target
