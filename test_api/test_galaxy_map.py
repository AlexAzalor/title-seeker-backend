from statistics import median
from time import perf_counter

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from api.controllers.galaxy_map import explore_similar, galaxy_map
from app import models as m
from app.schema import Language
from app.schema.galaxy_map import GalaxyMapExploreIn, GalaxyMapFilter, GalaxyMapIn
from app.services.galaxy_map import Film, candidates, combine, connections, rank_films, relevance, weighted_jaccard

URL = "/api/movies/galaxy-map/"


def test_coverage_before_bonuses_and_all_best_matches_in_core():
    films = {i: Film(str(i), {"genre:a": 100, "genre:b": 100}, general=i % 10) for i in range(100)}
    films[100] = Film("two", {"genre:a": 10, "genre:b": 30}, general=1)
    films[101] = Film("one", {"genre:a": 100}, general=10)
    nodes = rank_films(films)
    assert sum(n.core for n in nodes) == 100
    assert [n.key for n in nodes[-2:]] == ["two", "one"]
    assert nodes[-1].filter_match == 100 and nodes[-2].filter_match == 20
    assert rank_films({1: films[101]})[0].core
    assert not rank_films({})


def test_relevance():
    a = Film("a", general=8.4, personal=9.2, owner=6, aspects=dict.fromkeys(range(6), 3))
    assert relevance(a).score == pytest.approx(88 * 0.7 + 50 * 0.3)
    a.matches = {"genre:a": 80, "visual_profile:v": 100}
    node = relevance(a)
    assert node.coverage == 2 and node.filter_match == 80
    assert node.score == pytest.approx(80 * 0.9 + 88 * 0.07 + 50 * 0.03)
    a.matches.clear()
    a.aspects.pop(0)
    for general, personal, expected in [(8, None, 80), (None, 7, 70), (None, None, 60)]:
        a.general, a.personal = general, personal
        node = relevance(a)
        assert node.visual_average is None and node.score == pytest.approx(expected)


def test_similarity_sources():
    assert weighted_jaccard((100, 80, 60), (80, 80, 60)) == pytest.approx(91.6666666)
    assert weighted_jaccard((0,), (0,)) is None
    assert [combine(100, 0, n) for n in range(6)] == [0, 30, 50, 65, 75, 75]
    films = {i: Film(str(i), {"genre:a": 100}) for i in range(512)}
    assert len(candidates(films, None)) < 3 * len(films)
    assert len(candidates(films, 1)) == 511
    assert connections(films, ["genre:a"], {(1, 2)}, {}, {}, True) == []
    cache = {(1, 2): 0.6}
    assert connections(films, ["genre:a"], {(1, 2)}, cache, {}, True)[0].similarity == 60


def test_galaxy_map_endpoint(client: TestClient, db: Session, auth_simple_user: m.User):
    assert client.post(URL, json={}).json() == {"nodes": [], "edges": []}
    assert client.post(URL, json={"duration": [150, 90]}).status_code == 422
    assert client.post(URL, json={"filters": [{"kind": "actor", "key": "a"}]}).status_code == 422
    assert client.post(URL, json={"filters": [{"kind": "genre", "key": "missing"}]}).json()["nodes"] == []
    movies = [
        m.Movie(key=f"sample-{i}", budget=1, duration=90 + i, average_rating=8, ratings_count=1) for i in range(5)
    ]
    a, b, c = [m.Genre(key=f"sample-{i}") for i in range(3)]
    db.add_all([*movies, a, b, c])
    db.flush()
    for i, genre, match in [(0, a, 90), (1, b, 80), (1, a, 40), (2, a, 90), (2, c, 100), (3, a, 60), (4, a, 80)]:
        db.execute(sa.insert(m.movie_genres).values(movie_id=movies[i].id, genre_id=genre.id, percentage_match=match))
    db.add(
        m.Rating(
            movie_id=movies[0].id,
            user_id=auth_simple_user.id,
            rating=3,
            acting=1,
            plot_storyline=1,
            script_dialogue=1,
            music=1,
            enjoyment=1,
            production_design=1,
        )
    )
    db.commit()
    first = {"kind": "genre", "key": a.key, "minimum": 70}
    payload = {
        "duration": [90, 93],
        "filters": [first, first, {"kind": "genre", "key": b.key}, {"kind": "genre", "key": c.key, "excluded": True}],
    }
    response = client.post(URL, json=payload)
    assert response.status_code == 200
    nodes = response.json()["nodes"]
    assert [n["key"] for n in nodes] == ["sample-0", "sample-1"]
    assert nodes[1]["outside_range"] == {"genre:sample-0": 40} and nodes[1]["filter_match"] == 80
    assert nodes[0]["coverage"] == 1 and nodes[0]["core"]
    personal = client.post(URL, json=payload, params={"user_uuid": auth_simple_user.uuid}).json()["nodes"]
    assert personal[0]["score"] < nodes[0]["score"]
    assert len(client.post(URL, json={**payload, "rating": [2, 4]}).json()["nodes"]) == 1
    assert client.post(URL, json=payload, params={"user_uuid": "invalid"}).status_code == 404
    assert client.post(URL + "similar/", json={**payload, "focus_key": "sample-2"}).status_code == 404
    single = client.post(URL, json={"filters": [first]}).json()
    assert len(single["nodes"]) == 3 and not single["edges"]
    assert sum(n["core"] for n in single["nodes"]) == 2


def test_galaxy_query_budget(db: Session):
    """Benchmark uncached, multi-genre maps and full anchor comparisons with pytest -s -k galaxy_query_budget."""
    a, b = m.Genre(key="bench-a"), m.Genre(key="bench-b")
    db.add_all([a, b])
    db.flush()
    filters = [GalaxyMapFilter(kind="genre", key=g.key) for g in (a, b)]
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    connection = db.connection()
    sa.event.listen(connection, "before_cursor_execute", count)
    previous = 0
    try:
        galaxy_map(db, GalaxyMapIn(), Language.EN, None)
        assert not statements
        for size in (12, 100, 250, 512):
            movies = [
                m.Movie(key=f"bench-{i}", budget=1, duration=100, average_rating=7, ratings_count=1)
                for i in range(previous, size)
            ]
            db.add_all(movies)
            db.flush()
            db.execute(
                sa.insert(m.movie_genres),
                [
                    {"movie_id": movie.id, "genre_id": genre.id, "percentage_match": 100 - (i % 4) * 20}
                    for i, movie in enumerate(movies)
                    for genre in ([a, b] if i % 3 else [a])
                ],
            )
            previous = size
            timings = []
            for _ in range(6):
                statements.clear()
                start = perf_counter()
                data = galaxy_map(db, GalaxyMapIn(filters=filters), Language.EN, None)
                timings.append((perf_counter() - start) * 1000)
                assert len(data.nodes) == size and len(data.edges) < size * 4
                assert len({frozenset((e.source, e.target)) for e in data.edges}) == len(data.edges)
                assert len(statements) <= 8 and all(s.startswith("SELECT") for s in statements)
            reads = len(statements)
            statements.clear()
            start = perf_counter()
            scores = explore_similar(db, GalaxyMapExploreIn(filters=filters, focus_key="bench-0"))
            elapsed = (perf_counter() - start) * 1000
            assert len(scores) == size - 1 and len(statements) == 4
            print(f"Galaxy {size}: {reads} queries, median {median(timings[1:]):.2f} ms, explore {elapsed:.2f} ms")
    finally:
        sa.event.remove(connection, "before_cursor_execute", count)
        db.rollback()
