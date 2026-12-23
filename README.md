# currency-server

Prototype data server for the Currency Dashboard (rpi_dash_currency).
Admin edits title/subtitle/palette/effects/currencies; dashboards pull `GET /api/payload`.

    docker compose up -d --build   # or: ./run.sh (no Docker)
    ./run.sh          # first run: creates venv + .env (edit ADMIN_PASSWORD)
    http://HOST:8089/admin        (Basic auth, any username)
    http://HOST:8089/api/payload  (public, or Bearer token if API_TOKEN is set in .env)

Admin also lists the dashboards that pulled in the last hour (by client ID, in memory).
`/admin/clients` shows every connected screen in detail (full ID, IPs, version, first/last pull, access).

**Token exception.** With `API_TOKEN` set, a screen without a valid token gets 401 but shows up on `/admin/clients` as *Rejected*; press *Allow without token* to let that screen ID pull anyway (stored in `data/token_exceptions.json`, revocable). The ID is self-reported: treat it as a convenience, not strong auth.

**Backup / restore.** Admin page -> *Download backup* gives a zip (data.json, token exceptions, flags). *Restore* validates the zip fully before touching anything (names, PNG flags, size and field limits); on success the previous data is kept as `data/data.json.pre-restore` and the payload version still goes up so dashboards accept it.

**Language.** The admin has an English / Arabic (RTL) switch (cookie).

Payload: `{schema:1, server_version, version:int, updated_at, settings:{...}, currencies:[...], rows:[{enabled,title,subtitle,currencies:[{code,name,symbol,price,enabled,flag(url|null)}]} x2]}`. `settings.title/subtitle` + flat `currencies` mirror the first enabled row so dashboards from before two-row support keep working; each row holds 2-4 currencies. `settings.layout` is `cards` (up to 2 independent rows) or `matrix` (2-3 rows sharing one currency list, each with its own prices); in matrix layout the rows are still sent as `rows` (first two) plus `more_rows` (third), all carrying the same currencies, so older dashboards just show the first two as cards. Each layout keeps its own data on the server (`rows` / `matrix` in data.json), so switching never loses anything.
`version` increments on every save. `data.json` is created on first save.

## Connecting a screen

In the dashboard admin choose **URL** mode, set `http://HOST:8089/api/payload` and the `API_TOKEN` (or leave it blank and use the token exception above). A screen in *manual* mode never contacts the server, so it is not listed.

## Notes and limits

- The clients list is in memory: it resets when the server restarts and shows the last hour only.
- Dashboard names and local IPs are self-reported by the screen.
- Restore replaces all data, including token exceptions (a backup without any clears them).

## Workspace

`dashboard/` is a git submodule (rpi_dash_currency, branch `main`).

    git clone --recurse-submodules https://github.com/rommo911/currency-server.git
    git submodule update --init      # in an existing clone
    git submodule update --remote    # pull the latest dashboard

## Docker

    mkdir -p data                    # once (must be owned by uid 1000, i.e. normally you)
    docker compose up -d --build     # after every git pull
    docker compose logs -f
    docker compose down              # safe: data is in ./data, not in the container

Settings live in the plain local folder `./data/` (`data.json`, its `.bak`, `flags/`); it is
gitignored, so `git pull` never touches it. Back it up with `cp -a data data.backup`.
If the log says `NOTICE: no /data/data.json yet`, the server started with defaults.

Import existing data:

    cp data.json data/                                       # from a previous ./run.sh
    mkdir -p data/flags && cp static/flags/*.png data/flags/ 2>/dev/null
    # from the old Docker volume (versions before 0.3.0):
    docker run --rm -v currency-server_currency-data:/from -v "$PWD/data":/to alpine cp -a /from/. /to/

Health: `/healthz`. The app also self-checks it and exits after 3 failures, so Docker restarts it.
Admin login uses HTTP Basic auth: put it behind HTTPS (reverse proxy) if it is not on a trusted LAN.
Version: see `VERSION` (shown in the admin page and as `server_version` in the payload).
