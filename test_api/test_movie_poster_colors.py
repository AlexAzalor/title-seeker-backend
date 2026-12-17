from io import BytesIO
from pathlib import Path
import re

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app import models as m
from app.commands.backfill_poster_colors import backfill
from app.services.poster_colors import PosterColorService, movie_colors


def test_poster_harmonization():
    balanced = {"primary": "#ECB162", "secondary": "#330604", "accent": "#F9CD84"}
    assert movie_colors.harmonize(balanced)["harmonized"] == balanced
    teal = {"primary": "#074856", "secondary": "#358B99", "accent": "#D6C3A5"}
    saved = movie_colors.harmonize(teal)
    assert saved["original"] == teal
    assert saved["base_color"] == "#009DFF"
    assert saved["harmonized"]["primary"] != teal["primary"]
    assert all(re.fullmatch("#[0-9A-F]{6}", value) for value in saved["harmonized"].values())

    gray = dict.fromkeys(teal, "#888888")
    red = PosterColorService("#FF0000")
    assert red.harmonize(gray)["harmonized"]["primary"] != movie_colors.harmonize(gray)["harmonized"]["primary"]


def test_upload_rewinds_even_when_the_image_cannot_be_decoded():
    data = BytesIO(b"broken image")
    assert movie_colors.from_upload(data) is None
    assert data.read() == b"broken image"


def test_replace_poster_colors(
    client: TestClient, db: Session, auth_user_owner: m.User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    movie = db.scalar(sa.select(m.Movie).order_by(m.Movie.id))
    assert movie
    monkeypatch.setattr("api.controllers.create_movie.CFG.TEST_DATA_PATH", str(tmp_path) + "/")
    assert movie.poster_colors is None
    key = movie.key
    url = f"/api/movies/poster/{key}"
    image = BytesIO()
    Image.new("RGB", (32, 32), "#074856").save(image, format="PNG")
    response = client.put(
        url, params={"user_uuid": auth_user_owner.uuid}, files={"file": ("test.png", image.getvalue(), "image/png")}
    )
    assert response.status_code == 200
    assert (tmp_path / response.json()["poster"]).read_bytes() == image.getvalue()
    db.refresh(movie)
    assert movie.poster_colors and movie.poster_colors["original"]["primary"] == "#074856"
    palette = movie.poster_colors["harmonized"]
    assert client.get(f"/api/movies/{key}").json()["poster_colors"] == palette
    for path in ("", "super-search/"):
        items = client.get(f"/api/movies/{path}", params={"sort_by": "id", "sort_order": "asc"}).json()["items"]
        assert next(item for item in items if item["key"] == key)["poster_colors"] == palette

    invalid = client.put(
        url, params={"user_uuid": auth_user_owner.uuid}, files={"file": ("bad.png", b"bad", "image/png")}
    )
    assert invalid.status_code == 400
    db.refresh(movie)
    assert movie.poster_colors["harmonized"] == palette


def test_backfill_uses_exact_filename_and_reuses_original(db: Session):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.poster.is_not(None)))
    assert movie
    try:
        original = dict.fromkeys(("primary", "secondary", "accent"), "#888888")
        assert backfill(db, {"different.webp": original}) == 0
        assert backfill(db, {movie.poster: original}) == 1
        db.refresh(movie)
        assert movie.poster_colors == movie_colors.harmonize(original)
        movie.poster_colors = PosterColorService("#FF0000").harmonize(original)
        db.flush()
        assert backfill(db, {}) == 1
        assert backfill(db, {}) == 0
    finally:
        db.rollback()
