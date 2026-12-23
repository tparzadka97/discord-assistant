import pytest
from bot import youtube
from bot.db import DB

DEFAULTS = {"weight_unit": "lb", "calorie_goal": 2400, "protein_goal": 180,
            "split_rotation": ["push", "pull", "legs"], "rep_target": 8}


@pytest.fixture(autouse=True)
def no_thumbnail_lookups(monkeypatch):
    monkeypatch.setattr(youtube, "thumbnail_url", lambda video_id: f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg")


@pytest.fixture
def db():
    return DB(":memory:")


@pytest.fixture
def defaults():
    return dict(DEFAULTS)
