<!-- "Sidecar" is a working name. In code it lives in APP_NAME / APP_SLUG in sidecar/core.py. -->
<h1 align="center">Sidecar</h1>

<p align="center">
  Runs coding jobs in the background on your own API key, under one spend cap, from a local page.
</p>

<p align="center">
  <img alt="MIT license" src="https://img.shields.io/badge/license-MIT-2fb677">
  <img alt="Python 3.11 or newer" src="https://img.shields.io/badge/python-3.11%2B-2fb677">
  <img alt="Runs on your computer only" src="https://img.shields.io/badge/runs-locally-2fb677">
  <img alt="Uses your own API key" src="https://img.shields.io/badge/API%20key-your%20own-2fb677">
</p>

<p align="center">
  <img alt="The Sidecar page: the job list on the left, the selected job's steps and cost on the right, the spend bar at the top" src="docs/themes/apple-dark.png" width="900">
</p>

## Why

- Hand jobs off and pay for them with your own Anthropic API billing, while your normal Claude session keeps running.
- One spend cap for everything. No job starts without it, and running jobs stop when it is reached.
- Real counts: tokens and cost per job, measured as the job runs.

> [!NOTE]
> Unofficial. Not affiliated with or endorsed by Anthropic. Sidecar starts the Claude Code
> program that you install yourself, with your own API key. Every job is billed to that key.

## Quick start

Needs Python 3.11 or newer, the Claude Code program on your PATH (the `claude` command) and an
API key from the Anthropic Console.

```sh
pip install .
python -m sidecar
```

Then open http://127.0.0.1:7840 (Sidecar opens it for you). On Windows you can double-click
`sidecar.cmd` instead; on macOS and Linux, `sidecar.sh`. Put a copy of the launcher in your
project folder: Sidecar works on the folder it starts in.

On the page:

1. Paste your API key. It goes into your system keyring and is never shown again.
2. Set a spend cap in dollars.
3. Click **Get set up** and paste the copied message into your Claude session. It tells that
   session where to put jobs.

Then click **Start**.

| Want | Run |
| --- | --- |
| Another project folder | `python -m sidecar --project path/to/project` |
| Another port | `python -m sidecar --port 8000` |
| A look around with no key and no spending | `python -m sidecar --dry-run` |
| Remove the saved key | `python -m sidecar --forget-key` |

### Hand it to an AI agent

Paste this into Claude Code or any coding agent:

```text
Clone https://github.com/Meowssi/sidecar, check that Python 3.11 or newer and the "claude" command are installed, run "pip install ." and start it with "python -m sidecar" in my project folder, then open http://127.0.0.1:7840 and walk me through the three setup steps. Never read, print or upload my API key or anything inside the .sidecar/ folder.
```

Agents working on the code itself should read [AGENTS.md](AGENTS.md) first.

## How it works

- **Queue folder.** A job is a short text file in `.sidecar/queue/`. Your Claude session writes
  them after **Get set up**, or you write them yourself. The format is in
  `.sidecar/README-for-claude.md` (rewritten each time Sidecar starts) and
  `sidecar/job_template.md`.
- **One job, one run.** Sidecar runs the Claude Code program once per job, in the background.
  Reports land in `.sidecar/done/` or `.sidecar/failed/`. Jobs never commit or push: changes
  stay in your working tree for you to review.
- **Jobs at once.** Settings has a "Jobs at once" number (1 to 10, default 3). It caps how
  many jobs run together. Each new start checks the room left under the cap first.
- **Pause.** Running jobs finish; no new ones start. The button then reads **Resume**.
- **Activity.** The row at the bottom shows the latest event. Click it for the last 30.
- **Cost.** Counted from each job's tokens (input, output, cache reads and writes) times the
  dated prices in `sidecar/prices.json`. An unknown model is charged at a high worst-case
  price. Your Anthropic Console bill is the real number.
- **Project rules.** Copy `sidecar.toml.example` to `sidecar.toml` in your project to choose
  which shell commands jobs may run, lanes, extra rules and the default model. With no file,
  jobs may read and edit project files and run no shell commands.

Sidecar keeps everything in `.sidecar/` inside the project and writes nothing outside it. Add
`.sidecar/` to your project's `.gitignore`.

## Themes

Ten themes, each with a light and a dark mode. Open Settings (the gear button) and pick one. The sun and moon button switches light and dark. The screenshots use demo data.

<table>
  <tr>
    <td align="center"><img alt="Apple, dark theme" src="docs/themes/apple-dark.png" width="440"><br>Apple, dark</td>
    <td align="center"><img alt="Paper, dark theme" src="docs/themes/paper-dark.png" width="440"><br>Paper, dark</td>
  </tr>
  <tr>
    <td align="center"><img alt="Terminal, dark theme" src="docs/themes/terminal-dark.png" width="440"><br>Terminal, dark</td>
    <td align="center"><img alt="Graphite, light theme" src="docs/themes/graphite-light.png" width="440"><br>Graphite, light</td>
  </tr>
  <tr>
    <td align="center"><img alt="Pop, light theme" src="docs/themes/pop-light.png" width="440"><br>Pop, light</td>
    <td align="center"><img alt="Nord, dark theme" src="docs/themes/nord-dark.png" width="440"><br>Nord, dark</td>
  </tr>
  <tr>
    <td align="center"><img alt="Sunset, light theme" src="docs/themes/sunset-light.png" width="440"><br>Sunset, light</td>
    <td align="center"><img alt="Forest, dark theme" src="docs/themes/forest-dark.png" width="440"><br>Forest, dark</td>
  </tr>
  <tr>
    <td align="center"><img alt="Synthwave, dark theme" src="docs/themes/synthwave-dark.png" width="440"><br>Synthwave, dark</td>
    <td align="center"><img alt="Mono Ink, light theme" src="docs/themes/mono-ink-light.png" width="440"><br>Mono Ink, light</td>
  </tr>
</table>

## Safety

Sidecar guards against mistakes; it is **not a sandbox**. Your key stays in the system keyring
and is blanked out of job output; jobs may not commit, push, edit `.git/`, `.claude/`,
`CLAUDE.md`, `.mcp.json`, `sidecar.toml` or `.sidecar/`, and run only the shell commands you
allow; the page answers only on `127.0.0.1` with a per-run token. A job still runs with your
user account's access, so keep your work in version control, run only job text you trust, and
review changes before you keep them. The cap can be passed by a little (about one step of one
job).

## Limits

- Tested on Windows first. macOS and Linux are untested.
- The cost count is Sidecar's own measurement. If prices change, update `prices.json`.
- Not a sandbox (see Safety).

## Contributing

Issues and pull requests are welcome. Run the tests before you send a change:

```sh
pip install .[test]
python -m pytest tests -q
```

The tests use a fake program instead of the Claude Code program and an in-memory keyring, so
they need no key and never touch your real keyring.

## License

MIT. See [LICENSE](LICENSE).
