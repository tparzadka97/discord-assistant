import pytest
from bot.db import DB

DEFAULTS = {"weight_unit": "lb", "calorie_goal": 2400, "protein_goal": 180,
            "split_rotation": ["push", "pull", "legs"], "rep_target": 8}


@pytest.fixture
def db():
    return DB(":memory:")


@pytest.fixture
def defaults():
    return dict(DEFAULTS)
