"""Deterministic scoring and sparse candidate selection for Galaxy Map."""

from collections import defaultdict
from dataclasses import dataclass, field
from statistics import fmean

from app.schema.galaxy_map import GalaxyMapEdge, GalaxyMapNode
from app.services.galaxy_map_config import CONFIG
from app.services.similarity_engine import MovieFeatures, compute_similarity


@dataclass
class Film:
    key: str
    matches: dict[str, float] = field(default_factory=dict)
    outside_range: dict[str, float] = field(default_factory=dict)
    title: str = ""
    year: int | None = None
    duration: int = 0
    poster: str | None = None
    general: float | None = None
    personal: float | None = None
    owner: float | None = None
    aspects: dict[int, int] = field(default_factory=dict)


def relevance(film: Film) -> GalaxyMapNode:
    """Score only matched percentages. Binary profile categories contribute to coverage.

    Example: relevance(Film("heat", {"genre:crime": 80})).filter_match == 80.
    """
    ratings = [r for r in (film.general, film.personal) if r is not None]
    rating = fmean(ratings) if ratings else film.owner
    aspects = film.aspects.values()
    average = None
    visual = None
    if len(aspects) == CONFIG.aspects and all(CONFIG.aspect_min <= a <= CONFIG.aspect_max for a in aspects):
        average = fmean(aspects)
        visual = 100 * (average - CONFIG.aspect_min) / (CONFIG.aspect_max - CONFIG.aspect_min)

    percentages = [v for k, v in film.matches.items() if not k.startswith("visual_profile:")]
    match = fmean(percentages) if percentages else None
    components = (
        (match, CONFIG.filter_weight),
        (100 * rating / CONFIG.rating_max if rating is not None else None, CONFIG.rating_weight),
        (visual, CONFIG.visual_weight),
    )
    total = sum(weight for score, weight in components if score is not None)
    score = sum(weight * max(0, min(100, value)) for value, weight in components if value is not None)
    return GalaxyMapNode(
        key=film.key,
        title=film.title,
        year=film.year,
        duration=film.duration,
        poster=film.poster,
        average_rating=film.general,
        visual_average=average,
        matches=film.matches,
        outside_range=film.outside_range,
        coverage=len(film.matches),
        filter_match=match,
        score=score / total if total else 0,
    )


def rank_films(films: dict[int, Film]) -> list[GalaxyMapNode]:
    """Order by coverage before score. Reserve the core for every best actual match.

    Example: rank_films(films) includes all tied 100% leaders even with different ratings.
    With no percentage evidence the best available bonus score identifies the core.
    """
    nodes = [relevance(film) for film in films.values()]
    if not nodes:
        return []
    coverage = max(n.coverage for n in nodes)
    leaders = [n for n in nodes if n.coverage == coverage]
    best = max((n.filter_match for n in leaders if n.filter_match is not None), default=None)
    bonus = max(n.score for n in leaders)
    for n in leaders:
        n.core = n.filter_match == best if best is not None else n.score == bonus
    return sorted(nodes, key=lambda n: (-n.coverage, -n.score, n.key))


def candidates(films: dict[int, Film], focus: int | None) -> set[tuple[int, int]]:
    """Sample neighbors within each shared characteristic, or compare one anchor to all.

    Example: candidates(films, 42) returns exactly len(films) - 1 pairs for an existing anchor.
    """
    if focus is not None:
        return {(min(i, focus), max(i, focus)) for i in films if i != focus}
    groups: dict[str, list[int]] = defaultdict(list)
    for mid, film in films.items():
        for column in film.matches:
            groups[column].append(mid)
    pairs: set[tuple[int, int]] = set()
    signatures = {mid: sorted(film.matches) for mid, film in films.items()}
    for column, ids in groups.items():
        ids.sort(key=lambda i: (signatures[i], films[i].matches[column], i))
        for index, i in enumerate(ids):
            for j in ids[index + 1 : index + 1 + CONFIG.overview_neighbors]:
                pairs.add((min(i, j), max(i, j)))
    return pairs


def weighted_jaccard(a: tuple[float, ...], b: tuple[float, ...]) -> float | None:
    """Compare aligned, zero-filled selections. No positive evidence means unavailable.

    Example: weighted_jaccard((100, 80, 60), (80, 80, 60)) returns approximately 91.67.
    """
    union = sum(map(max, a, b))
    return 100 * sum(map(min, a, b)) / union if union else None


def combine(selected: float | None, general: float | None, count: int) -> float | None:
    """Blend independent similarities, using the sole available source at full strength.

    Example: combine(90, 70, 2) returns 80.
    """
    if not count or selected is None:
        return general
    if general is None:
        return selected
    weight = CONFIG.selected_weights[min(count, len(CONFIG.selected_weights)) - 1]
    return selected * weight + general * (1 - weight)


def informative(f: MovieFeatures) -> bool:
    """Recognize a usable global profile after the engine's noise exclusions.

    Example: informative(features) is false for an administrative 'rewatch' tag alone.
    """
    cfg = CONFIG.global_config
    return (
        any(v.percentage_match > cfg.min_genre_percentage for v in f.genres)
        or any(v.percentage_match > cfg.min_subgenre_percentage for v in f.subgenres)
        or any(v.key not in cfg.excluded_specification_keys for v in f.specifications)
        or any(v.key not in cfg.excluded_keyword_keys for v in f.keywords)
    )


def connections(
    films: dict[int, Film],
    columns: list[str],
    pairs: set[tuple[int, int]],
    cache: dict[tuple[int, int], float],
    features: dict[int, MovieFeatures],
    explore: bool,
) -> list[GalaxyMapEdge]:
    """Use cached raw similarities first, scoring missing pairs without database access.

    Example: connections(films, columns, pairs, cache, features, True) retains weak focus scores.
    """
    vectors = {i: tuple(film.matches.get(key, 0.0) for key in columns) for i, film in films.items()}
    varied = len(set(vectors.values())) > 1
    available = {i for i, profile in features.items() if informative(profile)}
    edges = []
    for i, j in pairs:
        local = weighted_jaccard(vectors[i], vectors[j]) if varied else None
        raw = cache.get((i, j))
        if raw is None and i in available and j in available:
            raw = compute_similarity(features[i], features[j], CONFIG.global_config)
        general = 100 * max(0, min(raw, 1)) if raw is not None else None
        score = combine(local, general, len(columns))
        if score is None or (not explore and score < CONFIG.overview_threshold):
            continue
        edges.append(GalaxyMapEdge(source=films[i].key, target=films[j].key, similarity=score))
    return sorted(edges, key=lambda e: (-e.similarity, e.source, e.target))
