"""Isolated product factory/routers, synthetic SQLite, no background lifespan."""

import importlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends
from pydantic import SecretStr
from sqlalchemy import select

from app.config.settings import settings
from app.database import Base, SessionLocal, database_lifecycle
from app.dependencies import require_interactive_identity
from app.models import (
    GlobalSettings,
    Recording,
    RecordingSettings,
    Stream,
    Streamer,
    StreamerRecordingSettings,
    SystemState,
    User,
)
from app.services.core.auth_service import AuthService
from app.models.background_task import BackgroundTask


def forbid_outbound_network(event, _args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise RuntimeError("Outbound network disabled in cleanup acceptance")


sys.addaudithook(forbid_outbound_network)
media = (
    Path(os.environ["RECORDING_DIRECTORY"]) / "synthetic-policy" / "Season synthetic"
)
media.mkdir(parents=True)

settings.auth_jwt_secret = SecretStr(os.environ["ACCEPTANCE_JWT"])
settings.USE_SECURE_COOKIES = False
Base.metadata.create_all(database_lifecycle.sync_engine)
with SessionLocal() as db:
    db.add(
        User(
            username="policy-admin",
            is_admin=True,
            is_active=True,
            password=AuthService(db).hash_password(os.environ["ACCEPTANCE_PASSWORD"]),
        )
    )
    db.add(SystemState(id=1, welcome_completed=True))
    db.add(GlobalSettings(supported_codecs="h264,h265"))
    db.add(
        RecordingSettings(
            enabled=False,
            output_directory=os.environ["RECORDING_DIRECTORY"],
            filename_template="{streamer}",
            default_quality="best",
            use_chapters=True,
        )
    )
    db.add(
        Streamer(
            id=947,
            twitch_id="synthetic-947",
            username="synthetic-policy",
            is_live=False,
            auto_record=False,
        )
    )
    db.add(
        StreamerRecordingSettings(
            streamer_id=947, enabled=False, use_global_cleanup_policy=True
        )
    )
    db.flush()
    now = datetime.now(timezone.utc)
    for identifier, age in [(1, 60), (2, 20)]:
        path = media / f"episode-{identifier}.mp4"
        path.write_text(f"synthetic recording {identifier}")
        started = now - timedelta(days=age)
        db.add(
            Stream(
                id=identifier,
                streamer_id=947,
                started_at=started,
                ended_at=started + timedelta(hours=1),
                recording_path=str(path),
            )
        )
        db.flush()
        db.add(
            Recording(
                stream_id=identifier,
                path=str(path),
                start_time=started,
                status="completed",
            )
        )
    db.commit()

# Settings also reads version information before revealing its panels. Seed the
# existing update cache so an unrelated external GitHub lookup cannot stall this
# isolated persistence acceptance (all auth/settings/DB routes remain real).
version_routes = importlib.import_module("app.routes.version")
version_routes._update_check_cache.update(
    data={
        "update_available": False,
        "latest_version": None,
        "latest_version_url": None,
        "update_check_error": None,
        "release_channel": "prerelease",
    },
    expires_at=datetime.utcnow() + timedelta(minutes=5),
)

app = importlib.import_module("app.main").create_app(settings=settings)


@app.get("/_acceptance/state", dependencies=[Depends(require_interactive_identity)])
def state():
    # Separate DB session; never echo a browser request or frontend state.
    with SessionLocal() as db:
        global_settings = db.query(RecordingSettings).one()
        channel = db.query(StreamerRecordingSettings).filter_by(streamer_id=947).one()
        return {
            "global": json.loads(global_settings.cleanup_policy)
            if global_settings.cleanup_policy
            else None,
            "channel": json.loads(channel.cleanup_policy)
            if channel.cleanup_policy
            else None,
            "inherits": channel.use_global_cleanup_policy,
        }


@app.get(
    "/_acceptance/retention-state", dependencies=[Depends(require_interactive_identity)]
)
async def retention_state():
    with SessionLocal() as db:
        streams = [
            list(row)
            for row in db.execute(
                select(Stream.id, Stream.recording_path).order_by(Stream.id)
            )
        ]
        recordings = [
            list(row)
            for row in db.execute(
                select(
                    Recording.id, Recording.stream_id, Recording.status, Recording.path
                ).order_by(Recording.id)
            )
        ]
        tasks = db.scalars(select(BackgroundTask.id).order_by(BackgroundTask.id)).all()
    queue = app.state.background_queue_service
    replay = await app.state.websocket_manager.get_replay_state()
    return {
        "policies": state(),
        "streams": streams,
        "recordings": recordings,
        "files": {path.name: path.read_text() for path in sorted(media.glob("*.mp4"))},
        "tasks": tasks,
        "queued": queue.task_queue.qsize(),
        "messages": replay["latest_event_id"],
    }


# Test-only readbacks must precede the production SPA catch-all.
app.router.routes[0:0] = app.router.routes[-2:]
del app.router.routes[-2:]
