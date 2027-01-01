#!/usr/bin/env bash
set -euo pipefail

runtime_image="${1:?expected runtime image ID}"
final_image="${2:?expected final image ID}"
if [[ ! "$runtime_image" =~ ^sha256:[a-f0-9]{64}$ || ! "$final_image" =~ ^sha256:[a-f0-9]{64}$ || "$runtime_image" == "$final_image" ]]; then
    printf '%s\n' 'Expected two distinct local Docker image IDs' >&2
    exit 1
fi

postgres_image=${POSTGRES_IMAGE:-}
if [[ ! "$postgres_image" =~ ^postgres:[0-9]{1,3}\.[0-9]{1,3}-alpine[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
    printf '%s\n' 'Expected a versioned PostgreSQL Alpine image from the test job' >&2
    exit 1
fi

read -r uuid </proc/sys/kernel/random/uuid
prefix="streamvault-smoke-${uuid}"
recordings_gid=23456
base_url=http://localhost:7000
network=''
containers=()
volumes=()

cleanup() {
    local status=$? i volume failed=0
    for ((i = ${#containers[@]} - 1; i >= 0; i--)); do
        timeout 10s docker rm -fv "${containers[i]}" >/dev/null || failed=1
    done
    for volume in "${volumes[@]}"; do
        timeout 10s docker volume rm "$volume" >/dev/null || failed=1
    done
    if [[ -n "$network" ]]; then
        timeout 10s docker network rm "$network" >/dev/null || failed=1
    fi
    if (( failed )); then
        printf '%s\n' 'Failed to remove a PR smoke resource' >&2
        if (( status == 0 )); then status=1; fi
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

network=$(docker network create --internal "$prefix")
db=$(docker create --name "${prefix}-db" --network "$network" --network-alias db \
    -e POSTGRES_USER=streamvault_ci -e POSTGRES_PASSWORD=ci-placeholder "$postgres_image")
containers+=("$db")
docker start "$db" >/dev/null
# TCP excludes the temporary Unix-socket-only server used during initialization.
deadline=$((SECONDS + 60))
until timeout 5s docker exec "$db" pg_isready -h 127.0.0.1 -t 2 -U streamvault_ci -d postgres >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
        printf '%s\n' 'Synthetic PostgreSQL did not become ready' >&2
        exit 1
    fi
    sleep 1
done

smoke() {
    local target=$1 image=$2 user volume mount init app state deadline endpoint code
    printf '%s: testing image %s\n' "$target" "$image"
    user=$(docker image inspect --format '{{.Config.User}}' "$image")
    if [[ "$user" != 1000:1000 ]]; then
        printf '%s: expected Config.User=1000:1000\n' "$target" >&2
        return 1
    fi

    timeout 10s docker exec "$db" createdb -U streamvault_ci "$target"
    volume=$(docker volume create "${prefix}-${target}")
    volumes+=("$volume")
    mount="type=volume,source=${volume},target=/recordings,volume-nocopy"
    # Only the disposable initializer runs as root, with no network.
    init=$(docker create --name "${prefix}-${target}-init" --network none --user 0:0 \
        --mount "$mount" --entrypoint sh "$postgres_image" \
        -ec 'chown "0:$1" /recordings; chmod 2770 /recordings' init "$recordings_gid")
    containers+=("$init")
    timeout 15s docker start --attach "$init"

    app=$(docker create --name "${prefix}-${target}" --pull never --network "$network" \
        --group-add "$recordings_gid" --mount "$mount" \
        -e "DATABASE_URL=postgresql://streamvault_ci:ci-placeholder@db:5432/${target}" \
        -e TWITCH_APP_ID=ci-placeholder -e TWITCH_APP_SECRET=ci-placeholder \
        -e EVENTSUB_SECRET=ci-placeholder -e "BASE_URL=$base_url" \
        -e ENVIRONMENT=production -e LOG_LEVEL=INFO "$image")
    containers+=("$app")
    timeout 15s docker start "$app" >/dev/null

    deadline=$((SECONDS + 120))
    while :; do
        state=$(timeout 5s docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' "$app")
        if [[ "$state" == 'running healthy' ]]; then break; fi
        if [[ "$state" != 'running starting' ]] || (( SECONDS >= deadline )); then
            printf '%s: Docker HEALTHCHECK did not become healthy (%s)\n' "$target" "$state" >&2
            return 1
        fi
        sleep 2
    done
    printf '%s: Config.User=%s; Docker HEALTHCHECK healthy\n' "$target" "$user"

    timeout 10s docker exec -i "$app" python - "$recordings_gid" <<'PY'
import os
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

gid = int(sys.argv[1])
# Verify the app process, not just the separately exec'd probe's identity.
pid1 = dict(line.split(':', 1) for line in Path('/proc/1/status').read_text().splitlines())
if (pid1['Uid'].split() != ['1000'] * 4 or pid1['Gid'].split() != ['1000'] * 4
        or str(gid) not in pid1['Groups'].split()):
    raise SystemExit('PID 1 did not run as 1000:1000 with the recordings supplementary group')
if (os.geteuid(), os.getegid()) != (1000, 1000) or gid not in os.getgroups():
    raise SystemExit('Volume probe did not run as 1000:1000 with the recordings supplementary group')
volume = Path('/recordings').stat()
if (volume.st_uid, volume.st_gid, stat.S_IMODE(volume.st_mode)) != (0, gid, 0o2770):
    raise SystemExit('Recordings volume is not root-owned with exclusive group access (2770)')
with NamedTemporaryFile(dir='/recordings') as probe:
    probe.write(b'pr-smoke')
    probe.flush()
    if Path(probe.name).read_bytes() != b'pr-smoke':
        raise SystemExit('Recordings volume read-back failed')
print(f'PID 1 UID:GID=1000:1000; supplementary GID={gid}; group volume write/read verified')
PY

    timeout 10s docker exec "$app" python -m app.healthcheck
    for endpoint in /api/health/live /api/health/ready; do
        code=$(timeout 10s docker exec "$app" curl --max-time 5 -sS -o /dev/null -w '%{http_code}' "${base_url}${endpoint}")
        if [[ "$code" != 200 ]]; then
            printf '%s: %s expected HTTP 200, got %s\n' "$target" "$endpoint" "$code" >&2
            return 1
        fi
    done
    printf '%s: smoke passed (packaged probe, HTTP live and ready: 200)\n' "$target"
}

smoke runtime "$runtime_image"
smoke final "$final_image"
