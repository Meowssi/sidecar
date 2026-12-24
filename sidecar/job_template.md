---
# Save as .sidecar/queue/<id>.md (id: lowercase words and dashes). Write the file whole in one step.
# The very first line of the file must be --- (nothing before it, not even a blank line).
# provider: claude | codex | openai (omit provider and model for the Settings default)
# model: Claude sonnet | opus | haiku | fable, Codex CLI gpt-6.2-sol | gpt-6.3-astra | gpt-6.1-terra | gpt-6-luna
# Direct Responses API: use provider: openai with the same gpt models. No shell or resume.
# inputs: direct API only, exact comma-separated UTF-8 paths to read. Omit outputs for reviews.
# effort: low | medium | high | xhigh (Claude also accepts max)
# lane: a lane name from sidecar.toml [lanes] (optional: the first lane)
# timeout_min: optional, default 60; above 0, at most 240 (else the file is rejected)
# outputs: optional, comma-separated project paths the job must change; any left unchanged marks it "Not done"
# Each key has its own spend cap. Codex and direct API share the OpenAI cap.
title: write the changelog entry for the new export button
timeout_min: 30
outputs: CHANGELOG.md
---
Task: <one job, one paragraph>.

Files: <paths the job reads and may change>. Keep edits separate from other running jobs.

Done when: <the one check that proves it, and what the report must list>.
