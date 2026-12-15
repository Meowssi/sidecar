# Notes for AI agents working on Sidecar

## Layout

- `sidecar/core.py`: job files, config (`sidecar.toml`), the scheduler, spend cap, cost count,
  keyring, the `Sidecar` class and `main()`. The product name lives in `APP_NAME` / `APP_SLUG`.
- `sidecar/server.py`: the local HTTP server (127.0.0.1 only, Host check, per-run token,
  same-origin POST with a JSON body, an `ACTIONS` whitelist).
- `sidecar/page.html`: the whole page (HTML, CSS and JS in one file). `__SIDECAR_TOKEN__` and
  `__NONCE__` are filled in when it is served.
- `sidecar/prices.json`: dated token prices. `sidecar/fake_claude.py`: the fake program tests use.
- `sidecar/job_template.md`: the job file format.
- `tests/`: pytest. `sidecar.toml.example`: the project rules file, documented.

## Rules

- Page: set text with `textContent` only; never `innerHTML` (the word must not appear). No
  inline handlers (`onclick=` and the like): use `addEventListener`. Every `<script>` carries
  `nonce="__NONCE__"`. No outside fonts, scripts or images (the CSP blocks them).
- Page layout: desktop only, fluid width. No phone breakpoints, no banners or disclaimers.
- Keep files ASCII and LF line endings.
- New POST actions go in `ACTIONS` in `server.py`; validate input and raise `ValueError` for a
  bad value (the page gets a 400 with the message).
- Never read, print, log or upload a real API key or anything inside a `.sidecar/` folder. Tests
  use fake keys and an in-memory keyring.
- Sidecar writes nothing outside the project's `.sidecar/` folder.

## Tests

```sh
pip install .[test]
python -m pytest tests -q
```

Run them once before you hand a change back.
