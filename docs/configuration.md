# Configuration

Environment variables (all optional):

| Variable             | Default       | Description                                       |
| -------------------- | ------------- | ------------------------------------------------- |
| `MANGARR_HOST`       | `0.0.0.0`     | Address to listen on                              |
| `MANGARR_PORT`       | `6996`        | HTTP port                                         |
| `MANGARR_DATA_DIR`   | `data`        | SQLite DB, API key, cached settings               |
| `MANGARR_SQLITE_WAL` | `true`        | Use SQLite WAL mode (see below)                   |
| `MANGARR_LOG_LEVEL`  | `INFO`        | Log level (uppercase: `DEBUG`, `INFO`, `WARNING`) |
| `MANGARR_API_KEY`    | *(generated)* | Fixed web UI API key instead of a generated one   |
| `MANGARR_AUTH_USERNAME` | *(empty)* | Deployment-managed browser login username |
| `MANGARR_AUTH_PASSWORD` | *(empty)* | Browser login password; set together with username |
| `MANGARR_ALLOW_UNAUTHENTICATED_BROWSER` | `false` | Allow browser access without built-in login on an explicitly trusted deployment |
| `MANGARR_ALLOWED_HOSTS` | `[]` | Additional exact DNS names as a JSON array (no scheme, port or wildcard) |

`MANGARR_HOST` and `MANGARR_PORT` apply when Mangarr is started with
`python -m mangarr.main`; a `uvicorn` command line like the one in [Development](development.md)
uses its own `--host`/`--port` flags instead.

**Database storage.** Mangarr runs SQLite in WAL mode, so next to
`mangarr.db` you will also see `mangarr.db-wal` and `mangarr.db-shm`. To back
up, stop the app and copy all three files, or use `sqlite3 mangarr.db ".backup
copy.db"`. WAL needs the config directory on local storage (a bind mount or
Docker volume on a local disk). If `/config` is on NFS or SMB, set
`MANGARR_SQLITE_WAL=false`; the database is then switched back to the
rollback journal on the next start.

Everything else (sources, credentials, naming templates, qBittorrent,
monitor interval) lives in the UI under Settings and is stored in the DB.

The web UI's API key is generated on first start at `<data dir>/api_key` (or
taken from `MANGARR_API_KEY` when set, in which case no file is written) and
handed to the UI via `GET /initialize.json`. To give external clients (e.g.
NextPanel or scripts) their own keys, create named keys under **Settings → API
Keys**; any of them authenticates `/api/v1` calls via `X-Api-Key` and can be
revoked independently.

### Browser access and upgrading

If Mangarr has no browser login, the first visit after installing or upgrading
opens a setup screen. Choose a username and password to create the login and
start using Mangarr immediately.
Complete this step on a trusted local network before exposing Mangarr through
a public reverse proxy or port forward. The first person who submits the form
creates the login. The library UI and browser API key stay behind the login
boundary during setup. Existing API-key integrations continue to work.

Use **Settings → Browser Security** to sign out or change an app-managed
password. A password change requires the current password and signs out all
browser sessions. API keys continue to work. Browser sessions expire after
seven days. After upgrading from an older release, sign in again to create a
session scoped to the instance's address and port.

Mangarr stores the password hash in `browser_login.json` in the data directory.
If you forget the password, run the local reset command from an interactive
terminal. With Docker Compose, run this while the container is running:

```bash
docker compose exec mangarr mangarr-entrypoint python -m mangarr.reset_password
```

On Unraid, open the Mangarr container console and run
`mangarr-entrypoint python -m mangarr.reset_password`.

For a direct Python install, run `python -m mangarr.reset_password` as the
service user with the same working directory, Python environment and
`MANGARR_DATA_DIR` as the server. Enter and confirm your new password at the
hidden prompts. The reset keeps your username, signs out all browser sessions,
and leaves API keys available throughout. Mangarr applies the change immediately.
The sign-in screen includes recovery instructions, and the reset command shows
your username before prompting.

After five failed sign-ins from the same client
in a one-minute window, the next attempt in that window returns HTTP 429 with
a `Retry-After` header. A successful sign-in clears the client's count. The
limit is per server process and groups IPv6 clients by their /64 prefix.
Clients behind a reverse proxy share its limit by default. To use the original
client addresses, set `FORWARDED_ALLOW_IPS` to the addresses of trusted proxies
that sanitize forwarding headers. If you launch Uvicorn directly, configure
`--forwarded-allow-ips` explicitly (`''` to trust no proxies).

When both `MANGARR_AUTH_USERNAME` and `MANGARR_AUTH_PASSWORD` are set, use
those credentials on the Mangarr sign-in page. They take precedence over an
app-managed login. Update the deployment credentials and restart Mangarr to
reset this login and sign out existing sessions. Setting only one fails startup.
Scripts can use the `/api/v1` endpoints with `X-Api-Key`.
Use HTTPS on a trusted reverse proxy when credentials travel across the network.

Custom deployments can explicitly set `MANGARR_ALLOW_UNAUTHENTICATED_BROWSER=true`
before creating a login and with both credential variables unset, for example when an authenticated reverse proxy
is the only route to Mangarr. In this mode any client with direct access to
Mangarr can obtain full API access. If an existing instance was accessible to
untrusted clients before upgrading, rotate its bootstrap and named API keys.

Host validation is always enabled, including for API clients. IP addresses
(IPv4 or bracketed IPv6) and `localhost` work by default. **Before upgrading**,
add every DNS name used by browsers, reverse proxies and integration clients to
`MANGARR_ALLOWED_HOSTS`, for example `'["mangarr", "manga.example.com"]'`.
Names match exactly, ignoring case, without a trailing dot; paths, schemes,
ports and wildcards are not allowed in the list. An unknown Host gets HTTP 400
with configuration instructions; direct IP access remains available for recovery.
Reverse proxies must preserve the browser's Host header for browser traffic.
For API-key clients, proxies can preserve an allowed Host or set it explicitly.
Forwarded headers never establish trust. Host validation limits DNS rebinding.

Existing named API keys and `X-Api-Key` clients continue to work independently
of browser sessions. When Mangarr manages the login, the browser uses a
session cookie for UI and API requests. API keys alone do not unlock browser
bootstrap when login is enabled. `/ping` remains public and contains no secrets.

Saved integration secrets are bound to the exact saved URL (including scheme,
port and path), and qBittorrent passwords also to the username. After changing
one of those fields, re-enter the secret before **Test** or **Save**. A masked
or omitted secret cannot be carried to a new destination; even cosmetic URL
edits require re-entry. Explicitly clearing a secret on Save removes it rather
than reusing it. Kavita's saved-library lookup can still omit the key at the
unchanged saved URL. HTTP client request/debug logs are suppressed even at
`DEBUG`, and connection errors omit remote URLs and response bodies to avoid
exposing integration credentials. ComicInfo metadata larger than 1 MiB is
ignored during matching/scanning, as is metadata compressed with methods other
than ZIP STORED or DEFLATE. The archive's normal filename/page matching continues.

## Related settings in the UI

Everything else (sources, credentials, naming templates, Kavita, qBittorrent,
monitor interval, backups) is set under **Settings** and stored in the database:

- Sources, Suwayomi and MangaDex: [Sources](sources.md)
- Root folders, naming and volumes: [Library Management](library-management.md)
- The catalog, its extras setting and the MangaBaka snapshot: [Catalog](catalog.md)
- Kavita, webhooks and the API: [Integrations](integrations.md)
- qBittorrent and indexers: [Torrent Integration](torrent-integration.md)
- Proxies and image optimization: [Advanced Configuration](advanced.md)

