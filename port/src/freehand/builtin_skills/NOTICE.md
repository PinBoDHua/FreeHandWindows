# Built-in skills: sources and licenses

These skills are bundled from two open-source repositories. Only lint-only fixes were applied (removing
placeholder-less f-strings and unused variables/imports) so the repository lint passes; behaviour is unchanged.
Each skill folder keeps its own `LICENSE.txt`; installs copy the whole folder, including that file.

## anthropics/skills

- Repository: https://github.com/anthropics/skills
- Revision: `c82f95bc9d46711013adb11f692bcd915f559ce0`
- License: Apache License 2.0 (see each skill's `LICENSE.txt`)
- Skills: `pdf`, `docx`, `xlsx`, `pptx`, `frontend-design`, `webapp-testing`, `mcp-builder`, `skill-creator`

## obra/superpowers

- Repository: https://github.com/obra/superpowers
- Revision: `522986dabe61efd8bee711a6ffe30df679cf6195`
- License: MIT License, Copyright (c) 2025 Jesse Vincent (see each skill's `LICENSE.txt`)
- Skills: `systematic-debugging`, `test-driven-development`, `verification-before-completion`,
  `receiving-code-review`

## FreeHand Windows

- Skill: `computer-use`, written for this Windows port and bundled under the project's MIT License
  (see its `LICENSE.txt`). It documents the FreeHand side of the DeepSeek Harness Computer Use MCP server.
