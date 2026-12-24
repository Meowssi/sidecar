# Choosing between Claude Code, Codex CLI and direct OpenAI requests

## Direct API jobs

Use `provider: openai` for a single stateless [Responses request](https://developers.openai.com/api/reference/resources/responses/methods/create).
It sends the brief, project rules and explicitly listed UTF-8 files to OpenAI
with `store: false`. Select only files you can share. Sidecar blocks hidden
paths, credentials it recognizes, protected project files, links and locked
paths. Never include secrets. The API key goes in the authorization header.

Use up to 32 distinct paths and 160 KB of file content. Inputs must exist.
Outputs are writable and included in the snapshot when present. Direct jobs
cannot browse unlisted files, run shell commands, delete files or resume a
CLI session. Ask for focused changes using one replacement per output.
The runner validates exact matches, checks for stale snapshots and parses
Python, TOML and JSON outputs locally before writing. Each file is replaced
individually. Inspect partial changes after interruption or disk errors.
Outputs must be on the same drive as the project's `.sidecar/` folder.
For tasks needing a test suite, run it separately or use a CLI runner.

Retry takes fresh snapshots of the same paths. A cancelled request can still
incur costs. Missing usage prevents edits. A sent request with unknown
usage retains its reservation across restarts until you start fresh.
Sidecar serializes declared reads and writes that overlap a direct job's
outputs and waits for other declared writers to its inputs. CLI jobs may
edit undeclared files, so keep their work separate. Estimates use
standard model rates including cached input. Allowances apply per project
and are shared with Codex. No subscription login or automatic fallback.

## User flow

1. Save an Anthropic key, an OpenAI key, or both. Pick a default runner
   for this project in Settings. New projects start with Claude unless
   configured otherwise. Each key you use needs a dollar cap.
2. Queue work using the existing Markdown format. For example, save these
   as two separate jobs with different IDs.

   ```md
   ---
   provider: claude
   title: Add export tests
   ---
   Cover the CSV edge cases in tests/test_export.py.
   ```

   ```md
   ---
   provider: codex
   title: Document exports
   ---
   Describe CSV export in docs/export.md.
   ```

3. With two free slots in the lane and overall, both jobs start on the same
   scheduler tick. Inspect their individual steps, session IDs, reports and
   costs. Stopping one leaves the other running.

## Routing and compatibility

- An explicit provider wins. Reject incompatible model or effort choices
  before launching. A named model implies its provider when omitted, so old
  `model: sonnet` jobs stay on Claude. Jobs without either field follow the
  project default at dispatch. A default change never moves running jobs.
- Each CLI job starts a fresh session. A continuation preserves the provider
  and uses its exact session ID. Retry starts fresh on that provider. Treat
  reports predating this change as Claude. Switching providers mid-conversation
  requires a new job with a hand-over.
- Processes share the project working tree by default. When jobs might edit
  the same files, [assign separate Git worktrees](../README.md#separate-git-worktrees)
  or use a one-slot lane. Sidecar leaves changes in each job's checkout.

## Credentials, limits and failures

- Each key has its own system keyring entry. Sidecar passes only the selected
  key to each CLI and never returns a key to the page. All runners use API
  billing. There is no fallback to a subscription.
- Jobs for a missing or refused key stay queued with a visible reason while
  other runners carry on. Sidecar never moves a job to another account.
- Jobs at once, lanes, timeouts and output checks apply to every runner. A key at
  its cap stops only the jobs using that key. Codex reports usage at turn
  completion, so a turn can exceed the cap and an interrupted turn can lack
  usage. Codex compacts before 272,000 input tokens, where rates double.
- Codex jobs run with a permission profile and a private configuration that
  makes Sidecar's state read-only. Windows restricted tokens still permit
  reads. Claude tool patterns and Codex sandbox rules work differently. See
  [Safety](../README.md#safety).
