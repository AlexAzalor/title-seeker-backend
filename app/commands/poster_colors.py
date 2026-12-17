"""Run from the repository root with poetry run python -m app.commands.poster_colors."""

import json
import logging
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

import httpx
import sqlalchemy as sa
from app.models import Movie
from app.services.poster_colors import extract_palette
from PIL import Image

from api.dependency.s3_client import get_s3_connect
from config import config


OUTPUT = Path("poster_colors.json")
ARCHIVE = Path("poster_colors_by_filename.json")
REQUEST_INTERVAL = 0.5


def save(path: Path, data: dict[str, dict[str, str]]) -> None:
    """Replace a checkpoint atomically, e.g. save(ARCHIVE, palettes), so interrupted runs can resume."""
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def movie_keys() -> dict[str, str]:
    """Index catalog keys by exact filename, e.g. 1_The Shawshank Redemption.webp maps to the-shawshank-redemption.

    Numeric filename prefixes can belong to multiple unrelated movies.
    """
    with sa.create_engine(config().ALCHEMICAL_DATABASE_URL).connect() as conn:
        return {poster: key for poster, key in conn.execute(sa.select(Movie.poster, Movie.key)) if poster}


def export_palettes(results: dict[str, dict[str, str]]) -> None:
    """Write movie-key palettes from cached filenames, e.g. export_palettes(json.loads(ARCHIVE.read_text())).

    Keep unmatched variants in the archive. Use a provisional key for the uncatalogued Odyssey poster.
    """
    keys = movie_keys()
    if "the-odyssey" not in keys.values():
        keys.setdefault("616_The Odyssey.webp", "the-odyssey")
    by_key = {keys[name]: palette for name, palette in results.items() if name in keys}
    if not by_key:
        raise SystemExit("No matching movie keys")
    save(OUTPUT, by_key)
    logging.info("%d posters, %d movie keys", len(results), len(by_key))


# Do I need this script?
def main() -> None:
    """Run python -m app.commands.poster_colors to resume the complete poster inventory.

    Delete the filename archive to refresh all files.
    """
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = config()
    base = cfg.AWS_S3_BUCKET_URL.rstrip("/")
    if "." in cfg.AWS_S3_BUCKET_NAME and base.endswith(".s3.amazonaws.com"):
        base = f"https://{cfg.AWS_S3_BUCKET_NAME}"
    inventory = {}
    pages = get_s3_connect().get_paginator("list_objects_v2")
    for page in pages.paginate(Bucket=cfg.AWS_S3_BUCKET_NAME, Prefix="posters/"):
        for obj in page.get("Contents", []):
            name = obj["Key"].removeprefix("posters/")
            if name and not name.endswith("/"):
                inventory[name] = obj["LastModified"]
        time.sleep(REQUEST_INTERVAL)
    if not inventory:
        raise SystemExit("No posters found")
    cached = json.loads(ARCHIVE.read_text()) if ARCHIVE.exists() else {}
    results = {name: cached[name] for name in inventory if name in cached}
    with httpx.Client(timeout=20) as client:
        for i, filename in enumerate(inventory, 1):
            if filename in results:
                continue
            logging.info("[%d/%d] %s", i, len(inventory), filename)
            time.sleep(REQUEST_INTERVAL)
            try:
                response = client.get(f"{base}/posters/{quote(filename,safe='/')}")
                if response.status_code in (429, 503):
                    retry = response.headers.get("Retry-After", "")
                    time.sleep(max(60, int(retry) if retry.isdigit() else 60))
                    raise SystemExit("CDN throttled requests. Resume later.")
                response.raise_for_status()
                with Image.open(BytesIO(response.content)) as image:
                    results[filename] = extract_palette(image)
            except Exception as exc:
                logging.error("Failed %s (%s)", filename, exc)
                continue
            save(ARCHIVE, results)
    export_palettes(results)
    if len(results) != len(inventory):
        raise SystemExit("Incomplete archive. Rerun to retry failed posters.")


if __name__ == "__main__":
    main()
