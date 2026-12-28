from collections import defaultdict
from collections.abc import Iterator
from typing import TypeVar

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import Session

import app.models as m
from api.controllers.super_search import get_duration_query_conditions, get_rating_query_conditions
from app.schema import Language, UserRole
from app.schema.galaxy_map import GalaxyMapEdge, GalaxyMapExploreIn, GalaxyMapIn, GalaxyMapOut
from app.services.galaxy_map import Film, candidates, connections, rank_films
from app.services.galaxy_map_config import CONFIG
from app.services.similarity_engine import FilterEntry, MovieFeatures

SCORED: dict[str, tuple[sa.Table, type[m.Genre | m.Subgenre | m.Specification | m.Keyword | m.ActionTime]]] = {
    "genre": (m.movie_genres, m.Genre),
    "subgenre": (m.movie_subgenres, m.Subgenre),
    "specification": (m.movie_specifications, m.Specification),
    "keyword": (m.movie_keywords, m.Keyword),
    "action_time": (m.movie_action_times, m.ActionTime),
}
T = TypeVar("T")
Values = dict[int, dict[str, float]]


def batches(values: list[T]) -> Iterator[list[T]]:
    """Keep SQL bind lists bounded without truncating the dataset.

    Example: for keys in batches(movie_ids): ...
    """
    for offset in range(0, len(values), CONFIG.batch_size):
        yield values[offset : offset + CONFIG.batch_size]


def selected_values(db: Session, request: GalaxyMapIn) -> tuple[Values, Values, set[int]]:
    """Separate matches from out-of-range percentages used only for display.

    Example: selected_values(db, request) returns matches, misses and exclusions.
    """
    filters = {f.column: f for f in request.filters}
    queries = []
    for kind, (links, model) in SCORED.items():
        keys = [item.key for item in request.filters if item.kind == kind]
        if keys:
            queries.append(
                sa.select(links.c.movie_id, sa.literal(kind), model.key, links.c.percentage_match)
                .join_from(links, model, links.c[f"{kind}_id"] == model.id)
                .where(model.key.in_(keys))
            )
    profiles = [item.key for item in request.filters if item.kind == "visual_profile"]
    if profiles:
        vp, category = m.VisualProfile, m.VisualProfileCategory
        queries.append(
            sa.select(vp.movie_id, sa.literal("visual_profile"), category.key, sa.literal(100.0))
            .join_from(vp, category, vp.category_id == category.id)
            .where(category.key.in_(profiles))
        )
    matches: Values = defaultdict(dict)
    outside: Values = defaultdict(dict)
    excluded: set[int] = set()
    if queries:
        for mid, kind, key, value in db.execute(sa.union_all(*queries)):
            item = filters[f"{kind}:{key}"]
            if item.excluded:
                excluded.add(mid)
            elif item.minimum <= value <= item.maximum:
                matches[mid][item.column] = value
            else:
                outside[mid][item.column] = value
    return matches, outside, excluded


def matching_films(db: Session, request: GalaxyMapIn, lang: Language | None) -> dict[int, Film]:
    """OR positive characteristics and require all numeric constraints and exclusions.

    Example: matching_films(db, request, None) omits display fields during exploration.
    """
    if not (request.filters or request.rating or request.duration):
        return {}
    matches, outside, excluded = selected_values(db, request)
    positive = any(not f.excluded for f in request.filters)
    movie = m.Movie
    query = sa.select(movie.id, movie.key).where(movie.is_deleted.is_(False))
    if request.rating:
        query = query.where(*get_rating_query_conditions(",".join(map(str, request.rating)), None, None, None, None))
    if request.duration:
        query = query.where(*get_duration_query_conditions(",".join(map(str, request.duration))))
    if lang:
        query = query.add_columns(
            movie.release_date, movie.duration, movie.poster, movie.average_rating, movie.ratings_count
        )
    films = {}
    queries = (
        (query.where(movie.id.in_(ids)) for ids in batches(list(matches.keys() - excluded)))
        if positive
        else iter([query])
    )
    for stmt in queries:
        for mid, key, *data in db.execute(stmt):
            if mid in excluded:
                continue
            film = Film(key, matches.get(mid, {}), outside_range=outside.get(mid, {}), title=key)
            if lang:
                date, film.duration, film.poster, avg, count = data
                film.year = date.year if date else None
                film.general = avg if count or avg else None
            films[mid] = film
    return films


def load_details(db: Session, films: dict[int, Film], lang: Language, user: m.User | None) -> None:
    """Batch only titles, caller/owner ratings and six owner aspects.

    Example: load_details(db, films, Language.EN, None) never reads other personal ratings.
    """
    owner = (
        sa.select(m.User.id)
        .where(m.User.role == UserRole.OWNER.value, m.User.is_deleted.is_(False))
        .order_by(m.User.id)
        .limit(1)
        .scalar_subquery()
    )
    rating = m.Rating
    profile, aspect = m.VisualProfile, m.VisualProfileRating
    translation = m.MovieTranslation
    for ids in batches(list(films)):
        for mid, title in db.execute(
            sa.select(translation.movie_id, translation.title)
            .where(translation.movie_id.in_(ids))
            .order_by((translation.language == lang.value).asc(), translation.id.desc())
        ):
            films[mid].title = title
        for mid, value, uid in db.execute(
            sa.select(rating.movie_id, rating.rating, rating.user_id).where(
                rating.movie_id.in_(ids),
                sa.or_(rating.user_id == owner, rating.user_id == user.id if user else sa.false()),
            )
        ):
            if user and uid == user.id:
                films[mid].personal = value
            else:
                films[mid].owner = value
        for mid, criterion, value in db.execute(
            sa.select(profile.movie_id, aspect.criterion_id, aspect.rating)
            .join(aspect, aspect.title_visual_profile_id == profile.id)
            .where(profile.movie_id.in_(ids), profile.user_id == owner)
        ):
            films[mid].aspects[criterion] = value


def load_features(db: Session, missing: set[int]) -> dict[int, MovieFeatures]:
    """Load only the global dimensions needed for uncached pairs.

    Example: load_features(db, set()) skips the association query on a cache hit.
    """
    features = {mid: MovieFeatures(mid, set(), [], [], [], []) for mid in missing}
    for ids in batches(list(missing)):
        queries = [
            sa.select(links.c.movie_id, sa.literal(kind), model.key, links.c.percentage_match, model.movie_count)
            .join_from(links, model, links.c[f"{kind}_id"] == model.id)
            .where(links.c.movie_id.in_(ids))
            for kind, (links, model) in SCORED.items()
            if kind != "action_time"
        ]
        for mid, kind, key, pct, count in db.execute(sa.union_all(*queries)):
            getattr(features[mid], kind + "s").append(FilterEntry(key, pct, count))
    return features


def related(db: Session, films: dict[int, Film], request: GalaxyMapIn, focus: int | None = None) -> list[GalaxyMapEdge]:
    """Retrieve only candidate cache rows. No overview links for fewer than two positives.

    Example: related(db, films, request, focus=42) compares 42 to every matching peer.
    """
    columns = sorted(f.column for f in request.filters if not f.excluded)
    if focus is None and len(columns) < 2:
        return []
    pairs = candidates(films, focus)
    pair = m.MovieSimilarity
    cache = {}
    for batch in batches(list(pairs)):
        for a, b, score in db.execute(
            sa.select(pair.movie_a_id, pair.movie_b_id, pair.score).where(
                sa.tuple_(pair.movie_a_id, pair.movie_b_id).in_(batch)
            )
        ):
            cache[a, b] = score
    missing = {mid for key in pairs - cache.keys() for mid in key}
    return connections(films, columns, pairs, cache, load_features(db, missing), focus is not None)


def galaxy_map(db: Session, request: GalaxyMapIn, lang: Language, user: m.User | None) -> GalaxyMapOut:
    """Return every visible match and a sparse overview. Example: galaxy_map(db, filters, Language.EN, None)."""
    films = matching_films(db, request, lang)
    load_details(db, films, lang, user)
    return GalaxyMapOut(nodes=rank_films(films), edges=related(db, films, request))


def explore_similar(db: Session, request: GalaxyMapExploreIn) -> list[GalaxyMapEdge]:
    """Validate the anchor against the same filters. Example: explore_similar(db, request)."""
    films = matching_films(db, request, None)
    mid = next((i for i, film in films.items() if film.key == request.focus_key), None)
    if mid is None:
        raise HTTPException(status_code=404, detail="Movie not found")
    return related(db, films, request, mid)
