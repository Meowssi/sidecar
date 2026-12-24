<!-- "Sidecar" is a working name. In code it lives in APP_NAME / APP_SLUG in sidecar/core.py. -->
<h1 align="center">Sidecar</h1>

<p align="center">
  Delegate work to Claude Code, Codex CLI or the OpenAI Responses API from one local page.
</p>

<p align="center">
  <img alt="MIT license" src="https://img.shields.io/badge/license-MIT-2fb677">
  <img alt="Python 3.11 or newer" src="https://img.shields.io/badge/python-3.11%2B-2fb677">
  <img alt="Runs on your computer only" src="https://img.shields.io/badge/runs-locally-2fb677">
  <img alt="Uses your own API key" src="https://img.shields.io/badge/API%20key-your%20own-2fb677">
</p>

<p align="center">
  <img alt="The Sidecar page: the job list on the left, the selected job's steps and cost on the right, the spend bar at the top" src="docs/themes/apple-dark.webp" width="900">
</p>

## Why

- Assign independent jobs to different runners in the same project.
- See progress, reports and token costs together. Continue a conversation or retry from scratch.
- Set a spend cap for each key. Codex reports at the end of a turn, so a turn can exceed its cap.

## Quick start

Install Python 3.11 or newer and get the API key for your chosen runner.
For CLI jobs, put the corresponding program on PATH.

| Runner | Command | Billing |
| --- | --- | --- |
| Claude Code | `claude` | Anthropic API key |
| [OpenAI API](https://developers.openai.com/api/reference/resources/responses/methods/create) | Built into Sidecar | OpenAI API key |
| [Codex CLI](https://developers.openai.com/codex/noninteractive/) | `codex` | OpenAI API key |

Sidecar is independent of Anthropic and OpenAI. Jobs use API billing. A ChatGPT or Claude
subscription alone does not cover them. The Codex integration targets CLI
0.177.4 with JSON output and permission profiles.

```sh
pip install .
python -m sidecar
```

You can also double-click `sidecar.cmd` on Windows or run `sidecar.sh` on
macOS and Linux. Sidecar opens http://127.0.0.1:7840. **Browse** or paste
the full path to your coding session's folder, then click **Use project**.
The launcher and the project can be on different drives. Check the folder
beside **Start** before copying setup or running jobs.

1. Open **Settings**, choose the default runner and save the corresponding
   key. OpenAI API and Codex CLI use the same OpenAI key. Keys are saved in
   the system keyring and shared across projects on this account.
2. Under **Spend caps**, save a cap in dollars for each key you use. The
   dashboard adds them up and shows what is left.
3. Click **Get set up** and check that the copied project path matches your
   active coding session. Paste the message there. The session can decide
   what to delegate, which jobs to run in parallel and when to use defaults.
   You can also write job files yourself.
4. Click **Start**. A missing or refused key holds jobs for that runner until
   you save a working key. Other jobs can proceed.

### Change projects

**Change project** beside **Start** switches folders on the same port.
If jobs are running, click **Pause** and let them finish first. Waiting
jobs, reports, project rules and spend caps stay with their original
folder. Check the new project's caps, copy **Get set up** into the matching
coding session and click **Start** when ready. Other tabs must reload.

Launching Sidecar again on the same port opens the current dashboard and
shows its project. You can keep it or switch. Passing `--project` selects a
folder directly on a fresh launch. It never redirects a running dashboard.
Pasting setup into a chat cannot switch the dashboard's project.

### Spend caps

Each key has its own cap. The total on the page is both caps added up, so
$200 for Anthropic and $200 for OpenAI shows $400. Money left on one key is
never used for the other. Usage is valued at list prices, regardless of
credits. Sidecar does not query an account balance.
A key needs a cap before its jobs can start, with at least $1 left for a CLI
job or $0.01 for a direct API job. When a key hits its cap, Sidecar stops
jobs using that key and holds its queued jobs. Raise the cap or start fresh
to resume. Jobs keep their assigned runner.

Each project tracks its own usage for the Anthropic and OpenAI key slots.
Replacing a key or changing a cap keeps the count. **Start fresh** in
Settings and under **All jobs** sets every count to $0 and moves finished jobs
from the list to `.sidecar/history/`. Caps, queued jobs, the ledger and the
usage history stay. Moved jobs can no longer be continued or retried. Finish
or stop running jobs first.

Projects from versions with a separate project total keep their key caps,
each at most that total. Without key caps, the total becomes the cap of the
default runner's key.

Direct requests reserve room for input and maximum output before sending.
If a sent request loses its usage report, its reservation remains across
restarts. Settings shows this separately from measured costs. Check billing
before you start fresh. Codex reports only
at turn end, so it takes an exclusive turn on the OpenAI key. Claude can
run alongside OpenAI, and several Claude jobs can share the Anthropic cap.
Concurrent CLI costs can pass a cap by a step before usage arrives.

### Direct OpenAI API

Choose **OpenAI API (Responses)** in Settings or request it explicitly.
An example read-only job for a project with a README follows.

```md
---
title: Review setup instructions
provider: openai
inputs: README.md
---
Identify any missing prerequisites. Cite the relevant lines in your report.
```

List exact comma-separated project paths in `inputs` for context. Declare
`outputs: docs/review.md` to request an edit or a new file in an existing
directory. Existing outputs are included automatically. Omit outputs for
a read-only review. [File scope and checks](docs/providers.md#direct-api-jobs)
describe which tasks fit this runner.

### Run Claude and OpenAI at once

Use [these two example jobs](docs/providers.md) with different filenames
under `.sidecar/queue/`. Put `provider: claude` in one job's front matter
and either `provider: openai` with scoped files or `provider: codex` in the
other. Keep at least two slots free in **Jobs at
once** and in the lane. By default both processes edit the same working tree.
Assign different files, serialize overlapping jobs in a one-slot lane, or
[use separate Git worktrees](#separate-git-worktrees).

| Provider | Models | Effort |
| --- | --- | --- |
| `claude` | `sonnet` (default), `opus`, `haiku`, `fable` | low, medium, high, xhigh, max |
| `openai` | `gpt-6.2-sol` (default), `gpt-6.3-astra`, `gpt-6.1-terra`, `gpt-6-luna`, `gpt-5.4`, `gpt-5.4-mini` | low, medium, high, xhigh |
| `codex` | `gpt-6.2-sol` (default), `gpt-6.3-astra`, `gpt-6.1-terra`, `gpt-6-luna`, `gpt-5.4-mini`, `gpt-5.3-codex` | low, medium, high, xhigh |

All default to medium effort. Jobs without a provider or model follow
Settings at dispatch. A job that names only an OpenAI model runs in Codex
CLI, except `gpt-5.4`, which only the direct API offers. Use `provider: openai` to select the direct route explicitly.
Claude names follow the newest version your Claude Code knows, so update
Claude Code to get new ones. OpenAI models are a fixed list, added with their
prices in a Sidecar update. OpenAI shuts down `gpt-5.3-codex` on April 1, 2027.
Older jobs using `claude-sonnet-5-5` route to Claude's
`sonnet` alias. This does not pin a model version. Select a
finished CLI job and send a follow-up with **Continue** to reuse its session.
**Retry** starts the original brief again on the same runner. To change
providers, copy a hand-over into a new job.

| Want | Run |
| --- | --- |
| Another project folder | `python -m sidecar --project path/to/project` |
| Another port | `python -m sidecar --port 8000` |
| A look around with no key and no spending | `python -m sidecar --dry-run` |
| Remove the Anthropic key | `python -m sidecar --forget-key` |
| Remove the OpenAI key | `python -m sidecar --forget-key codex` |

### Investigate a failed job

Select the job to see its reason and report. A rejected job never started.
Correct its front matter before submitting it again. For reviews, ask for
findings in the final message unless you need a file. Use `outputs` to list
required files so Sidecar can check that their contents changed.

Sidecar treats an opening `Not done:` as incomplete work. A later heading
about excluded checks does not determine the result. Refused edits and
unchanged required files still fail the job even if the runner reports success.

If OpenAI reports `codex_byok_restricted_by_api_credit_promo`, the
[ChatGPT API credit benefit](https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions)
excludes Codex use through API keys. For eligible requests, submit a separate
direct API job with explicit file scope. Retry preserves the original route.
Sidecar never changes your billing settings or automatically switches runners.

### Separate Git worktrees

When both runners need to edit the same files, give them separate checkouts.
Keep one Sidecar instance in the original project. It owns the queue, rules,
keys, reports and spend cap.

For example, from the project root, create two sibling worktrees from the
current commit. Uncommitted changes and ignored files stay in the original
folder. Prepare dependencies separately in each checkout.

```sh
git worktree add -b sidecar-claude ../sidecar-claude HEAD
git worktree add -b sidecar-codex ../sidecar-codex HEAD
```

Add this section to the original project's `sidecar.toml` and restart
Sidecar. Existing worktrees and absolute paths also work.

```toml
[worktrees]
claude = "../sidecar-claude"
codex = "../sidecar-codex"
```

- A runner without an entry stays in the original folder. Each explicitly
  assigned checkout runs one job at a time. Global and lane limits still apply.
- Use separate, non-nested worktrees of the same repository. Sidecar checks
  paths at startup and before dispatch. If a checkout disappears after startup,
  new jobs for that runner wait.
- Check the folder in Settings or the job report. Continue and Retry from the
  page require the original folder. Keep its branch checked out until you
  finish the session.
- Review and integrate changes yourself. Sidecar never creates or removes
  worktrees, commits changes, or merges branches. Git metadata, local services
  and ports remain shared.

### Hand it to an AI agent

Paste this into Claude Code or any coding agent:

```text
Clone https://github.com/Meowssi/sidecar, check that Python 3.11 or newer and my chosen CLI (claude or codex) are installed, run "pip install ." and start it with "python -m sidecar" in my project folder, then open http://127.0.0.1:7840 and walk me through the setup steps. Never read, print or upload my API key or anything inside the .sidecar/ folder.
```

Agents working on the code itself should read [AGENTS.md](AGENTS.md) first.

## How it works

- **Queue folder.** A job is a short text file in `.sidecar/queue/`. Your coding session writes
  them after **Get set up**, or you write them yourself. The format is in
  `.sidecar/README-for-claude.md` (rewritten each time Sidecar starts) and
  `sidecar/job_template.md`.
- **One job, one run.** Sidecar starts the chosen CLI, or sends one OpenAI API request, once per job in the background.
  Reports land in `.sidecar/done/` or `.sidecar/failed/`. Jobs never commit or push: changes
  stay in the job's working tree for you to review.
- **Jobs at once.** Settings has a "Jobs at once" number (1 to 10, default 3). It caps how
  many jobs run together. Each new start checks the room left under its key's cap first.
- **Pause.** Running jobs finish; no new ones start. The button then reads **Resume**.
- **Activity.** The row at the bottom shows the latest event. Click it for the last 30.
- **Cost.** Counted from each job's tokens (input, output, cache reads and writes) times the
  dated prices in `sidecar/prices.json`. An unknown model is charged at a high worst-case
  price. Check your provider's bill for actual charges.
- **Project rules.** Copy `sidecar.toml.example` to `sidecar.toml` in your project to choose
  allowed commands, locked paths, lanes, extra rules and defaults. Restart
  Sidecar after changing the file. The saved Settings selection overrides
  `default_provider`.

Sidecar keeps its own files in `.sidecar/` inside the project. Outside it, only jobs change files:
the CLIs edit their checkout, and direct API jobs write the outputs they declare. Add
`.sidecar/` to your project's `.gitignore`.

## Themes

Ten themes, each with a light and a dark mode. Open Settings (the gear button) and pick one. The sun and moon button switches light and dark. The screenshots use demo data.

<table>
  <tr>
    <td align="center"><img alt="Apple, dark theme" src="docs/themes/apple-dark.webp" width="440"><br>Apple, dark</td>
    <td align="center"><img alt="Paper, dark theme" src="docs/themes/paper-dark.webp" width="440"><br>Paper, dark</td>
  </tr>
  <tr>
    <td align="center"><img alt="Terminal, dark theme" src="docs/themes/terminal-dark.webp" width="440"><br>Terminal, dark</td>
    <td align="center"><img alt="Graphite, light theme" src="docs/themes/graphite-light.webp" width="440"><br>Graphite, light</td>
  </tr>
  <tr>
    <td align="center"><img alt="Pop, light theme" src="docs/themes/pop-light.webp" width="440"><br>Pop, light</td>
    <td align="center"><img alt="Nord, dark theme" src="docs/themes/nord-dark.webp" width="440"><br>Nord, dark</td>
  </tr>
  <tr>
    <td align="center"><img alt="Sunset, light theme" src="docs/themes/sunset-light.webp" width="440"><br>Sunset, light</td>
    <td align="center"><img alt="Forest, dark theme" src="docs/themes/forest-dark.webp" width="440"><br>Forest, dark</td>
  </tr>
  <tr>
    <td align="center"><img alt="Synthwave, dark theme" src="docs/themes/synthwave-dark.webp" width="440"><br>Synthwave, dark</td>
    <td align="center"><img alt="Mono Ink, light theme" src="docs/themes/mono-ink-light.webp" width="440"><br>Mono Ink, light</td>
  </tr>
</table>

## Safety

Keep your work in version control, run trusted briefs in trusted projects
and review edits before committing. Sidecar serves the page on loopback with
a per-run token. It passes only the selected API key to each CLI and redacts
both keys from captured output. Treat `.sidecar/` as private. It contains
briefs, logs and job-specific Codex homes with session history.

- Claude Code uses tool allow and deny rules. Sidecar disables hooks and
  project MCP servers for Claude jobs.
- Codex uses a [permission profile](https://developers.openai.com/codex/permissions/)
  with workspace edits, no approvals, and restricted command networking.
  The CLI receives the project's command list and no-commit instructions in
  the brief. Claude command allowlists are **not enforced** by Codex. On
  Windows the default restricted-token sandbox makes `.sidecar/` read-only.
  On other systems the profile denies reads too. Use anchored paths like
  `/secrets/**` for read-only directories. Unanchored paths and wildcard
  rules require deny-read support and can prevent Codex startup on Windows.
- The cap uses reported tokens. Claude also receives a CLI budget limit.
  Codex can overshoot by whole in-flight turns. A stopped or interrupted
  turn may have no usage report. Check provider billing before restarting.

## Limits

- Tested on Windows first. macOS and Linux are untested.
- The cost count is Sidecar's own measurement. If prices change, update `prices.json`.
- Not a sandbox (see Safety).
- On Windows, jobs stop with Sidecar even if it crashes, unless `sidecar.log` says
  `no job object`. In that case, and on macOS and Linux, a crash can leave a CLI
  running and spending. Check for it before you restart.

## Contributing

Issues and pull requests are welcome. Run the tests before you send a change:

```sh
pip install .[test]
python -m pytest tests -q
```

The tests use fake Claude and Codex programs and an in-memory keyring, so
they need no key and never touch your real keyring.

## License

MIT. See [LICENSE](LICENSE).
