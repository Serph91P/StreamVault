"""Keep persisted Twitch bios intact through repository and HTTP responses."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.dependencies import get_db, get_image_service, get_streamer_service
from app.models import Streamer
from app.routes.streamers import router
from app.services.streamers.streamer_repository import StreamerRepository


@pytest.fixture
def description_sessions():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize("description", ["Channel bio with games & chat 🎮", "", None])
@pytest.mark.parametrize("is_live", [False, True])
def test_channel_description_survives_list_and_detail_responses(
    description, is_live, description_sessions
):
    streamer = Streamer(
        id=42,
        twitch_id="4242",
        username="example-channel",
        description=description,
        is_live=is_live,
        title="Current stream title",
    )
    with description_sessions.begin() as db:
        db.add(streamer)
    with description_sessions() as db:
        responses = StreamerRepository(db).get_all_streamers()
    assert len(responses) == 1
    # Verify the schema does not silently discard the persisted description.
    assert responses[0].model_dump().get("description") == description

    app = FastAPI()
    app.include_router(router)

    def get_test_db():
        with description_sessions() as db:
            yield db

    app.dependency_overrides[get_db] = get_test_db
    app.dependency_overrides[get_streamer_service] = lambda: SimpleNamespace(
        get_streamers=AsyncMock(return_value=responses)
    )
    app.dependency_overrides[get_image_service] = lambda: SimpleNamespace(
        get_profile_image_url=lambda *_: None
    )

    with TestClient(app) as client:
        listing = client.get("/api/streamers")
        detail = client.get("/api/streamers/streamer/42")

    assert listing.status_code == detail.status_code == 200
    listed = listing.json()["streamers"][0]
    detailed = detail.json()
    assert "description" in listed
    assert listed["description"] == detailed["description"] == description
    expected_title = "Current stream title" if is_live else None
    assert listed["title"] == detailed["title"] == expected_title
