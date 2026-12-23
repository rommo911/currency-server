# Currency Server — CLAUDE.md

Central data server for the currency dashboards (`dashboard/` submodule = rpi_dash_currency).
Admin edits currencies/prices/layout; screens pull `GET /api/payload`. Flask, single process,
no DB, no build step. Runs in Docker (`docker compose up -d --build`, port 8089) or `./run.sh`.

Persona: senior embedded-Linux engineer. Only make things work, no extra complexity, keep it
reliable. Ask the user's opinion first (under 5 lines) when a choice matters. Print a short
phrase at each stage saying what you are doing. If something fails, say so and ask for help.

## Layout
| Path | What |
|---|---|
| `app.py` | Everything: data load/save/normalize, payload, admin routes, clients, backup/restore. |
| `i18n.py` | Admin UI text, `EN` and `AR` (RTL). Keep keys identical (asserted at import). Admin chrome only; titles/currency names are never translated. |
| `templates/admin.html`, `templates/clients.html` | Jinja pages. Text via `{{ t.key }}`. |
| `static/style.css`, `static/admin.js` | Plain files. Dockerfile COPYs each one explicitly: add new static files there. |
| `data/` (gitignored) | Bind-mounted to `/data`: `data.json`, `.bak`, `.pre-restore`, `token_exceptions.json`, `flags/`. |
| `.env` (gitignored) | `ADMIN_PASSWORD`, `PORT`, `API_TOKEN`. Never print or commit secrets. |
| `VERSION` | Bump by hand per release (shown in admin + payload `server_version`). |
| `data.backup-*/` | Local manual backups, untracked, leave them. |

## Rules that bite
- **CSP is `default-src 'self'`**: no inline `<script>`, `onclick`, or `style=`. Use `data-confirm="..."` (handled in `admin.js`) and CSS classes.
- Every admin POST: `auth_ok()` + hidden `csrf` + `hmac.compare_digest` check. Language is a `lang` cookie, never in `data.json` (settings are published to dashboards).
- Payload compat: `rows` stays <= 2 (old dashboards reject more); the 3rd matrix row goes in `more_rows`. Dashboards only accept an increasing `version`: anything that rewrites data must keep `version` >= current (restore does `max()` then `save()` adds 1).
- Layouts: `cards` (<=2 independent rows, `rows`) and `matrix` (2-3 rows, one shared currency list, `matrix`). Each keeps its own data.
- Flag upload only on the blank "new currency" row; existing rows have no file input. (UI-only: the server still accepts a hand-crafted upload.)
- Remove is a submit button `name=remove value=<p><i>`, not a checkbox.
- **Token exceptions**: if `API_TOKEN` is set, a pull without a valid Bearer is 401 and recorded in a small separate `rejected` store (never mixed with `clients`); the admin can allow that `X-Client-Id` (uuid4 format only, stored in `data/token_exceptions.json`). The ID is self-reported, so anyone who knows it can pull: it is a convenience exception, not strong auth.
- **Backup/restore** (`/admin/backup`, `/admin/restore`): zip with `data.json`, `token_exceptions.json`, `flags/*.png`. Restore validates everything in memory first (entry names whitelist, PNG magic, size caps, bounded reads, strict field limits; the validator must take the same rows/currencies branch as `_normalize`) and changes nothing on failure; it keeps the old file as `data.json.pre-restore`.
- Clients list is in memory only (cleared on restart); a screen in "manual" mode never pulls so never appears. Details page: `/admin/clients`.
- Container is read-only, cap_drop ALL; only `/data` is writable. `/healthz` drives Docker health and the app's own watchdog.

## Workflow
Edit -> test in a scratch copy (`DATA_DIR=<tmp> PORT=<other> python app.py`, never the live `data/`) -> bump `VERSION` -> commit -> `docker compose up -d --build` -> check `/healthz` and `/api/payload`. Back up `data/` before deploys that touch data handling.
Commits end with the `Co-Authored-By` trailer from the session's attribution rule.

## State (2026-12-23, v0.6.1, deployed)
- Done: cards/matrix layouts (3rd row), upload only on new currency, Remove buttons, EN/AR admin, backup/restore, `/admin/clients`, per-screen token exception.
- `dashboard/` submodule tracks `main`. Dashboard code changes belong in that repo, not here.
- The real screen is in manual mode, so it does not show on the server until set to URL mode.

## Open items (ask before doing)
- Tie token exceptions to the IP seen at approval? Stronger, but a DHCP address change locks the screen out. User has not answered.
- Reject flag uploads for existing currencies server-side too (today only the UI hides the input). Offered, not confirmed.
- Old `three-rows` branches are fully merged; deleting them is optional.
- See `CLAUDE.local.md` (untracked, this machine only) for private notes. Both GitHub repos are public: never put unfixed security issues, secrets or personal data in tracked files.

## Not yet verified
- Arabic RTL layout and the clients/backup pages by eye; matrix layout on a real dashboard screen.
- Token exception through a real device and the dashboard UI (verified only with the dashboard's own fetch functions against a scratch server).

## Testing
No test suite here (the dashboard repo has one: run `env -u ADMIN_PASSWORD pytest`). Scratch run:
`cp -r data <tmp>/d && ADMIN_PASSWORD=x API_TOKEN=y PORT=5096 DATA_DIR=<tmp>/d venv-with-flask/bin/python app.py`,
then drive it with curl (CSRF token is in the admin page). Round-trip a real backup after touching restore: matrix currencies have no `price`. Stop only the server you started.
