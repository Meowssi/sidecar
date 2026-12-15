---
# Save as .sidecar/queue/<id>.md (id: lowercase words and dashes). Write the file whole in one step.
# The very first line of the file must be --- (nothing before it, not even a blank line).
# provider: claude | codex (optional, defaults to project selection if model is omitted)
# model: sonnet | opus | haiku | fable for Claude, gpt-5.4-mini | gpt-5.3-codex for Codex
# effort: low | medium | high | xhigh (Claude also accepts max)
# lane: a lane name from sidecar.toml [lanes] (optional: the first lane)
# timeout_min: optional, default 60; above 0, at most 240 (else the file is rejected)
# outputs: optional, comma-separated project paths the job must change; any left unchanged marks it "Not done"
# There is no per-job budget: one overall spend cap covers every job.
title: write the changelog entry for the new export button
timeout_min: 30
outputs: CHANGELOG.md
---
Task: <one job, one paragraph>.

Files: <paths the job reads and may change>. Keep edits separate from other running jobs.

Done when: <the one check that proves it, and what the report must list>.
