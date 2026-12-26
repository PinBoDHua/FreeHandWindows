# Security model

Freehand is a local tool. By default it acts with your permissions. Windows users can opt into
[isolated model commands](windows.md#isolated-model-commands).

- **Host commands run as you.** A model command run directly on the host can read and write files your account can, use the
  network, and use your credentials (SSH keys, git, cloud CLIs). Nothing asks first, in the terminal, the browser or a
  headless run or an ACP client. A `pre_bash` hook in `~/.freehand/config.json` sees each command first and can
  refuse it.
- **For code you do not trust, use a container or a VM.** [container.md](container.md) has a Dockerfile
  and the commands to run Freehand in it on your project, signed in, without the rest of your home directory.
- **Repository content is untrusted input.** The first time you start Freehand in a folder it asks whether you trust
  it. `AGENTS.md` (or `CLAUDE.md`) and project skills are loaded into the first message of a session **only** in a
  folder you have trusted. The model still reads whatever files and command output it asks for, and a hostile file
  or web page can try to steer it (prompt injection); without a sandbox, a steered model can do anything a command
  can.
- **Opening a folder runs nothing from it.** Freehand reads a folder (git's file list for `@` mentions, the snapshots
  `/undo` uses, the Git panel and header as they open and refresh) without running hooks, content filters, signature
  checks or other commands a repository's own `.git/config` names. A file a filter would have to convert is shown
  as "not checked" instead. Freehand's own helper processes start from its installation and do not import code from
  the folder they run in. Only Git actions you confirm (commit, push, pull, merge) run your hooks and signing.
- **A push goes where you confirmed.** The header and the Git panel show the remote branch before you push, and the
  push updates only that branch; if the repository's configuration changed in between, nothing is pushed. A
  repository cannot choose the program run on the other side of a push.
- **Cleanup and undo stay inside their folders.** `freehand gc`, deleting a session and undo/rewind never follow a
  symbolic link out of Freehand's home or the working folder. An undo that would have to write through a link is
  refused as a whole, with nothing changed.
- **Command environment.** By default the model's shell drops names matching `*KEY*`, `*SECRET*`, `*TOKEN*`,
  `*PASSWORD*` or `*CREDENTIAL*`. `shell_environment_policy` can restrict what is inherited further or explicitly
  opt into passing those variables.
- **Undo is a convenience, not a backup.** `/undo` restores files in the working directory from per-turn snapshots.
  Files your `.gitignore` excludes, files over 1 MB, dependency and cache folders (`node_modules`, `.venv`, ...),
  anything outside the working directory and anything sent over the network are not covered.
- **Local files.** On macOS and Linux, Freehand uses mode 0700 for `~/.freehand` and mode 0600 for
  `~/.freehand/auth.json`, which holds sign-in credentials and saved API keys. Windows encrypts that store with
  current-user DPAPI and migrates older stores on access. A process running as that Windows user can decrypt it.
  `freehand doctor` checks the ACL of the state directory and local credential files. Session histories remain
  readable as files and can include secrets that entered the conversation.
- **The browser interface is local.** `freehand web` listens on 127.0.0.1 and answers only requests that carry the
  token in the address it prints. Whoever has that address while it runs can run commands as you.
- **Desktop native actions are scoped to the main Freehand page.** Its frame and local origin are checked for
  every native bridge request.
- **MCP servers are yours.** They come from your own `config.json` or, in ACP sessions, from the connected client,
  never automatically from a repository. A call runs with your permissions like any other command. Client-supplied
  MCP connection details remain session-local; tool results can still contain secrets and become part of history.
- **ACP clients are trusted local applications.** `freehand acp` accepts commands and session MCP servers from the
  client that started it. It adds no sandbox and does not use ACP permission prompts or a client's filesystem and
  terminal tools. Client-injected stdio MCP servers execute as you; an editor's approval UI is not a boundary around
  Freehand commands. See [acp.md](acp.md) for the supported capabilities and connection lifetime.
- **No telemetry.** Freehand sends no analytics or usage reports. Beyond the model service you configure and the MCP
  servers you add, the only external requests are:
  - in the web and desktop interfaces, public web links in replies load site favicons from Google's favicon service
    (`https://www.google.com/s2/favicons`, sent with `no-referrer`; private/internal hosts, IP addresses and major code
    hosts are never sent, and model brand icons are bundled locally);
  - at most once a day when it starts, and when you run `freehand models --sync`, Freehand reads `model_catalog_url`
    (default `https://models.dev/api.json`) for model prices and limits: a plain GET that carries nothing about you
    or your sessions beyond the `freehand/<version>` user agent (set it to `null` in `config.json` to disable);
  - an interactive terminal session asks PyPI (`https://pypi.org/pypi/freehand-ai/json`) for the latest release, at most
    once a day (`"update_check": false` or `FREEHAND_NO_UPDATE_CHECK=1` turns it off; headless runs and source checkouts
    never ask);
  - installed desktop releases check GitHub Releases for updates (disabled in development builds).
  Links in replies use bundled icons. Opening a link visits that site in your browser.
- **Safety refusals stop the turn.** When a provider's safety classifier stops a response, nothing from that response
  is kept or run, and the request is not retried on another model.

To report a vulnerability, see [SECURITY.md](../SECURITY.md).
