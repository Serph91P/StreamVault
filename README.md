<div align="center">

# StreamVault

### Self-hosted Twitch recorder, live player, and media library

StreamVault records Twitch streams automatically, keeps the recordings organized with metadata and artwork, and provides a modern web app for watching, managing, and sharing your archive.

[![Python](https://img.shields.io/badge/Python-3.14+-3776ab?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Vue](https://img.shields.io/badge/Vue-3.5-4FC08D?style=flat-square&logo=vue.js&logoColor=white)](https://vuejs.org)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](https://docker.com)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](LICENSE)

[Features](#features) | [Quick start](#quick-start) | [Configuration](#configuration) | [Documentation](#documentation) | [Development](#development)

</div>

---

## Features

### Twitch recording

- EventSub based live detection for automatic recording.
- Manual recording controls from the web interface.
- Streamlink based downloads with configurable quality, codec, and proxy settings.
- H.265, AV1, and 1440p recording support when a Twitch browser token is configured.
- Safe handling for long streams, recording state recovery, and orphan cleanup.

### Native live playback

- Watch live Twitch streams inside StreamVault through `/live/:streamer`.
- Streamlink and FFmpeg create HLS output that is played by bundled `hls.js`.
- Authenticated playlist and segment requests use playback tokens.
- Live playback uses browser compatible H.264 where needed while recordings can keep higher quality codec preferences.
- Temporary live segments are stored in `/tmp/streamvault-live` and cleaned up automatically.

### Media library

- PWA frontend for streamers, recordings, live playback, settings, and admin tools.
- Metadata, NFO files, thumbnails, banners, posters, fanart, and chapter files.
- Bulk video selection and deletion with confirmation.
- Media server friendly output for Plex, Emby, Jellyfin, Kodi, and similar libraries.

### Operations

- Docker Compose deployment with PostgreSQL and persistent volumes.
- HttpOnly JWT cookie authentication, legacy-session migration support, and API
  key support for automation.
- Notifications through Apprise plus web push notifications.
- Cleanup policies by age, size, count, and per streamer overrides.
- GitHub Actions for tests, security scanning, and Docker image builds.

## Quick start

### Requirements

- Docker and Docker Compose.
- A public HTTPS URL for Twitch EventSub webhooks.
- A Twitch developer application with client ID and client secret.
- Enough storage for recordings. A 4 hour 1080p stream can easily use 8 to 15 GB.

### 1. Clone the repository

```bash
git clone https://github.com/Serph91P/StreamVault.git
cd StreamVault
```

### 2. Configure your environment

Edit the repository `.env` file and set at least these values:

```env
TWITCH_APP_ID=your_twitch_client_id
TWITCH_APP_SECRET=your_twitch_client_secret
BASE_URL=https://streamvault.example.com
EVENTSUB_SECRET=replace_with_a_random_secret
POSTGRES_USER=streamvault
POSTGRES_PASSWORD=replace_with_a_strong_password
POSTGRES_DB=streamvault
TZ=Europe/Berlin
```

Generate the EventSub secret with a random value:

```bash
openssl rand -hex 32
```

When `AUTH_JWT_SECRET` is omitted, StreamVault automatically generates a unique,
cryptographically random JWT signing identity after database migrations and
persists it in `SystemConfig`. Restarts and concurrent instances reuse that same
identity. A valid explicit `AUTH_JWT_SECRET` of at least 32 characters takes
precedence when an operator deliberately supplies one; an explicitly empty or
shorter value is invalid and startup fails closed rather than falling back.

Database unavailability, corrupt persisted material, or evidenced loss of an
established signing identity also fails closed; StreamVault never silently
rotates it. Treat the persisted JWT rows and every database backup as credential
material: restrict database and backup access, preserve them during restores,
and never export or log the signing value. Never put generated or explicit
secrets in Git, screenshots, shared shell history, or support logs.

### 3. Start StreamVault

If your existing Compose deployment uses PostgreSQL 18, follow the
[major upgrade procedure](#upgrade-postgresql-18-to-19) before running `up`.

```bash
docker compose -f docker/docker-compose.yml up -d
```

Open your `BASE_URL` in the browser. The container exposes port `7000` internally and through the compose file.

### Upgrade PostgreSQL 18 to 19

Plan downtime for a [logical PostgreSQL major upgrade](https://www.postgresql.org/docs/19/upgrading.html).
The PostgreSQL 19 image does not migrate an existing PostgreSQL 18 `db_data`
volume. With the shipped parent mount and the standard PostgreSQL 18 layout
(`/var/lib/postgresql/18/docker`), the image rejects the old cluster rather
than initializing a new database alongside it. Verify the actual mount and
data directory before changing the image, especially with a custom layout. If you
already changed the image and `db` will not start, stop `app` and restore the old
Compose configuration and PostgreSQL 18 image on the original volume first.
Do not delete the volume (including with `down -v`), change the mount or
override `PGDATA` to get past the error.

1. **Freeze writes and keep the old deployment.** Stop or disable unattended
   deployment and all writers (including external clients and jobs) for the
   entire migration. Record the current Compose project name, the original
   database mount and the exact database and app images; keep the images and
   your old Compose files, environment, settings and persistent keys. Preserve
   `app_data`, logs, recordings and config mounts. Keep copies of the old Compose
   files in the same directory as the originals so relative paths resolve the
   same way. Pin the saved configuration to the original images, not moving
   tags (or keep the original build/source revision for development), and
   ensure it selects the original storage for rollback.

   Use Bash from the deployment directory. Replace the example project and
   env-file path with your existing values. With development, use
   `docker/docker-compose.dev.yml` instead of `docker/docker-compose.yml` and
   save that file as `docker/docker-compose.dev.pg18.yml`. The service names are
   `app` and `db` in both cases. If you already use overrides, keep the same
   file ordering and settings in both commands below, with the migration
   override last on PostgreSQL 19. Do not select a different project to get an
   empty volume: it would also change the other project resources.

   ```bash
   set -euo pipefail
   project=your_existing_project
   env_file=./.env
   before=docker/docker-compose.pg18.yml
   after=docker/docker-compose.yml
   old=(docker compose --env-file "$env_file" -p "$project" -f "$before")
   "${old[@]}" stop app
   "${old[@]}" exec -T db sh -ec \
     'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW server_version"'
   ```

2. **Back up the running PostgreSQL 18 database while writes are frozen.**
   Check that the server above reports 18 and that this is the expected database
   with your existing data. The commands assume the standard Compose setup with
   one application database and the same `POSTGRES_DB`, `POSTGRES_USER` and
   password on both sides. A single-database dump does not include global roles
   or tablespaces; if you use custom roles, extensions, tablespaces or cluster
   settings, prepare and rehearse their migration separately before proceeding.

   ```bash
   umask 077
   backup_dir=$(mktemp -d "$HOME/streamvault-pg18.XXXXXXXX")
   dump="$backup_dir/streamvault.dump"
   "${old[@]}" exec -T db sh -ec \
     'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$dump"
   test -s "$dump"
   "${old[@]}" exec -T db pg_restore --list < "$dump" > "$backup_dir/archive.list"
   "${old[@]}" exec -T db pg_restore --file=/dev/null < "$dump"
   ```

   Check the archive list for the expected database objects and table data. The
   last command reads the full archive without connecting to a database; it
   checks readability, not that restoration will succeed. Retain the protected
   dump off the database volume. Before stopping `db`, record a read-only
   baseline: row counts and representative history/relationships, sequence
   values, the migration ledger and index definitions. Stop if any check fails.

3. **Select separate, new storage without changing projects.** Stop PostgreSQL
   18 with `"${old[@]}" stop db`, leave its volume untouched, then update the base
   Compose file (`$after`). Create `docker/postgres19-volume.yml` with only this
   volume override:

   ```yaml
   volumes:
     db_data:
       external: true
       name: ${STREAMVAULT_PG19_VOLUME:?set the dedicated PostgreSQL 19 volume}
   ```

   Choose a dedicated name not used by any existing volume. If the check below
   finds that name, stop and choose another; `docker volume create` by itself
   would silently reuse an existing volume. Record the new volume name for later
   use. The external declaration makes Compose fail if the volume is missing.

   ```bash
   export STREAMVAULT_PG19_VOLUME="${project}_db_data_pg19"
   existing=$(docker volume ls --format '{{.Name}}')
   if grep -Fxq -- "$STREAMVAULT_PG19_VOLUME" <<< "$existing"; then
     printf 'Volume already exists; choose a fresh name.\n' >&2
     exit 1
   fi
   docker volume create "$STREAMVAULT_PG19_VOLUME"
   new=(docker compose --env-file "$env_file" -p "$project" -f "$after" -f docker/postgres19-volume.yml)
   "${new[@]}" config --quiet
   # Remove only the stopped database container, without -v. Keep its volumes.
   "${old[@]}" rm -f db
   "${new[@]}" create db
   db_id=$("${new[@]}" ps -aq db)
   test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Name}}{{end}}{{end}}' "$db_id")" \
     = "$STREAMVAULT_PG19_VOLUME"
   "${new[@]}" up -d --no-recreate --wait --no-deps db
   ```

   A change to the volume name alone may leave the stopped container using its
   old mount. The commands above verify the actual mount before starting it.

4. **Restore and verify before starting the app.** Confirm the mount check
   passed, the database reports PostgreSQL 19 and has no application objects, and
   `app` is still stopped. The TCP connection checks the final server, not the
   temporary socket-only initialization server.

   ```bash
   "${new[@]}" exec -T db sh -ec \
     'PGPASSWORD="$POSTGRES_PASSWORD" psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW server_version" -c "\dt"'
   ```

   Proceed only after checking the version and empty target:

   ```bash
   "${new[@]}" exec -T db sh -ec \
     'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore --exit-on-error --single-transaction -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$dump"
   ```

   A failed restore must not be used: the transaction rolls back on error. Keep `app`
   stopped, investigate and repeat with a verified archive and an empty target.
   Compare the restored database with the baseline from step 2. Run
   `"${new[@]}" restart db`, wait for the TCP probe to succeed again and recheck
   representative data before cutover.

5. **Validate in maintenance mode, then reopen writes.** Keep normal traffic,
   jobs and external clients blocked. Only after the database checks pass, run
   `"${new[@]}" up -d app`. Check application readiness, sign-in, settings,
   recording history and a controlled test write that persists after
   `"${new[@]}" restart app`. Startup itself may already write to PostgreSQL 19.
   Reopen writes only after you accept the rollback limit below. Use the same
   `new` configuration (including the existing
   project, volume name and override) for every future Compose operation or
   deployment. Protect the old volume and backup until recovery is no longer needed.

   To roll back, keep external writers blocked. Run `"${new[@]}" stop app db`
   and `"${new[@]}" rm -f db` (again, no `-v`), then `"${old[@]}" create db`.
   Use the same `ps -aq db` and `docker inspect` mount check with `old` and the
   recorded original volume before `"${old[@]}" up -d --no-recreate --wait --no-deps db`.
   Verify PostgreSQL 18 and the original data before `"${old[@]}" up -d app`. Never run
   PostgreSQL 18 on the PostgreSQL 19 volume. This is a return to the frozen
   PostgreSQL 18 state, not a reverse migration: after PostgreSQL 19 receives any
   writes (including startup migrations or background jobs), reverting does not
   preserve those writes. Keep both stores and plan reconciliation before reverting.

## Configuration

### Twitch application

Create an application in the [Twitch developer console](https://dev.twitch.tv/console/apps):

- OAuth redirect URL: `https://your-domain.example/api/twitch/callback`
- Category: Application Integration

### Browser token for higher quality recordings

StreamVault can store a Twitch browser token through **Settings > Twitch Connection**. The token is encrypted in the database and the `TWITCH_OAUTH_TOKEN` environment variable remains available as a fallback.

Use a browser token when you want:

- 1440p60 recording when available.
- H.265 or AV1 recording when available.
- Better compression for archived files.

Live browser playback intentionally selects compatible codecs so playback works reliably in hls.js and browser Media Source Extensions.

### Volumes

The compose file stores data in these locations:

| Path or volume | Purpose |
| --- | --- |
| `./recordings` | Recorded video files and generated media files |
| `app_data` | Application data |
| `app_logs` | Application logs |
| `db_data` | PostgreSQL database data |
| `./config/streamlink` | Streamlink configuration files |
| `/tmp/streamvault-live` | Temporary HLS files for native live playback |

## Documentation

Repository docs:

- [User guide](docs/USER_GUIDE.md)
- [Browser token setup](docs/BROWSER_TOKEN_SETUP.md)
- [Development guide](docs/DEVELOPMENT.md)
- [Backend modernization operations guide](docs/BACKEND_MODERNIZATION.md)
- [Wiki source](docs/wiki/Home.md)

Wiki pages prepared in this repository:

- [Home](docs/wiki/Home.md)
- [Installation](docs/wiki/Installation.md)
- [Configuration](docs/wiki/Configuration.md)
- [Usage](docs/wiki/Usage.md)
- [Live Streaming](docs/wiki/Live-Streaming.md)
- [Development](docs/wiki/Development.md)
- [Troubleshooting](docs/wiki/Troubleshooting.md)

## API

Interactive API documentation is available from a running instance:

- Swagger UI: `/api/docs`
- OpenAPI schema: `/api/openapi.json`

Common API groups include:

| Area | Example paths |
| --- | --- |
| Streamers | `/api/streamers` |
| Recordings | `/api/recording/start/{id}`, `/api/recording/stop/{id}` |
| Videos | `/api/videos` |
| Live playback | `/api/live/start/{streamer}`, `/api/live/{session_id}/playlist.m3u8` |
| Settings | `/api/settings` |
| Twitch auth | `/api/twitch-auth` |
| Admin and health | `/api/health`, `/api/health/live`, `/api/health/ready` |

## Development

Backend:

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 7000
```

Frontend:

```bash
cd app/frontend
npm install
npm run dev
```

Checks used by CI:

```bash
ruff format --check app tests
ruff check app tests
pytest tests/ -q
cd app/frontend
npm run lint:tokens
npm run type-check
npm run build
```

## Tech stack

- FastAPI, SQLAlchemy, PostgreSQL, Alembic style migrations.
- Vue 3, TypeScript, Vite, Pinia, SCSS, hls.js.
- Streamlink and FFmpeg for recording and live HLS playback.
- Docker Compose for production style deployment.
- GitHub Actions, Bandit, pip-audit, npm audit, Gitleaks, Trivy, Hadolint, and CodeQL for automation and scanning.

## Support

Use [GitHub Issues](https://github.com/Serph91P/StreamVault/issues) for bugs and feature requests. Include the StreamVault version, deployment method, relevant logs, and clear reproduction steps.

## License

StreamVault is licensed under the MIT License. See [LICENSE](LICENSE).
