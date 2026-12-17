import json
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image

from app.commands import poster_colors as posters


def test_poster_resume_and_collisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    sleep = MagicMock()
    monkeypatch.setattr(posters, "time", MagicMock(sleep=sleep))
    s3 = MagicMock()
    first = "10_The Avengers.webp"
    second = "10_Other's Poster.webp"
    monkeypatch.setattr(posters, "movie_keys", lambda: {first: "the-avengers", second: "other-poster"})
    s3.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "posters/" + first, "LastModified": 1}]},
        {"Contents": [{"Key": "posters/" + second, "LastModified": 2}]},
    ]
    monkeypatch.setattr(posters, "get_s3_connect", lambda: s3)
    client = MagicMock()
    monkeypatch.setattr(posters.httpx, "Client", client)
    get = client.return_value.__enter__.return_value.get
    buffer = BytesIO()
    Image.new("RGB", (10, 10), "red").save(buffer, "PNG")
    get.side_effect = [
        MagicMock(status_code=200, content=buffer.getvalue()),
        MagicMock(status_code=429, headers={"Retry-After": "90"}),
    ]
    with pytest.raises(SystemExit, match="throttled"):
        posters.main()
    sleep.assert_called_with(90)
    assert list(json.loads(posters.ARCHIVE.read_text())) == [first]
    buffer = BytesIO()
    Image.new("RGB", (10, 10), "blue").save(buffer, "PNG")
    get.reset_mock()
    get.side_effect = None
    get.return_value = MagicMock(status_code=200, content=buffer.getvalue())
    posters.main()
    get.assert_called_once()
    assert get.call_args.args[0].endswith("/posters/10_Other%27s%20Poster.webp")
    archive = json.loads(posters.ARCHIVE.read_text())
    assert archive[second]["primary"] == "#0000FF"
    assert json.loads(posters.OUTPUT.read_text()) == {"the-avengers": archive[first], "other-poster": archive[second]}
