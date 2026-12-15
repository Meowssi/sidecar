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
For tasks needing a test suite, run it separately or use a CLI runner.

Retry takes fresh snapshots of the same paths. A cancelled request can still
incur costs. Missing usage prevents edits. A sent request with unknown
usage retains its reservation across restarts until you reset all counts.
Sidecar serializes declared reads and writes that overlap a direct job's
outputs and waits for other declared writers to its inputs. CLI jobs may
edit undeclared files, so keep their work separate. Estimates use
standard model rates including cached input. Allowances apply per project
and are shared with Codex. No subscription login or automatic fallback.

## User flow

1. Save an Anthropic key, an OpenAI key, or both. Pick a default runner
   for this project in Settings. New projects start with Claude unless
   configured otherwise. Start still requires a dollar cap.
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

- Store keys in distinct system keyring entries, preserving Claude's existing
  entry. Pass only the selected credential to each CLI. Never return keys to
  the page. Use API billing for all runners, without a subscription fallback.
- Leave jobs for missing or refused keys queued with a visible reason.
  Other providers can keep running. Never reroute a job to another account.
- Reuse global concurrency, lane limits, timeout, output checks and the project
  spend cap. Optional key caps apply to each provider within the project. A key
  at its cap stops only that runner. Price Codex input, cached input and output
  separately. Codex reports usage at turn completion. In-flight turns can
  exceed either cap and interrupted turns can lack usage. Show those limits
  to the operator.
- Use Codex's local permissions and an isolated configuration. Protect Sidecar
  state against writes. Windows restricted tokens still permit reads. Claude tool patterns and Codex sandbox
  rules have different semantics. Document those differences.

## Verification

Use fake CLIs and an in-memory keyring. Cover mixed concurrent runs, limits,
stop, missing and rejected keys, redaction, billing, replay, retry, continuation,
default changes, and old Claude job files. Run the existing test suite as well.
