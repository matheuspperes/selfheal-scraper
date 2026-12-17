from collections.abc import Iterator

import pytest
from app import create_app
from fastapi.testclient import TestClient


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app("v1")) as c:
        yield c
