"""Rebuild saved movie palettes, optionally filling gaps from the filename archive.

Example: poetry run python -m app.commands.backfill_poster_colors --archive poster_colors_by_filename.json
"""

import argparse
import json
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Movie
from app.services.poster_colors import movie_colors
from config import config


def backfill(session: Session, archive: dict[str, dict[str, str]]) -> int:
    """Refresh stale profiles and match missing originals by exact poster filename.

    Example: backfill(session, {}) reuses only the database. The caller owns the
    transaction. Guard against concurrent poster changes and preserve edit times.
    """
    count = 0
    for movie_id, poster, stored in session.execute(sa.select(Movie.id, Movie.poster, Movie.poster_colors)):
        if not poster:
            continue
        original = stored["original"] if stored else archive.get(poster)
        if not original:
            continue
        colors = movie_colors.harmonize(original)
        if colors == stored:
            continue
        result = session.execute(
            sa.update(Movie.__table__)
            .where(Movie.id == movie_id, Movie.poster == poster)
            .values(poster_colors=colors, updated_at=Movie.updated_at)
        )
        count += result.rowcount
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="JSON keyed by exact poster filename")
    args = parser.parse_args()
    archive = json.loads(args.archive.read_text(encoding="utf-8")) if args.archive else {}
    with Session(sa.create_engine(config().ALCHEMICAL_DATABASE_URL)) as session, session.begin():
        updated = backfill(session, archive)
    print(f"Updated {updated} movie palettes")
