import datetime
from typing import Any

import sqlalchemy as sa
from fastapi import status
from fastapi.testclient import TestClient
from fastapi_pagination import Page
from sqlalchemy.orm import Session
from api.controllers.create_movie import get_movies_data_from_file, remove_quick_movie
from app import models as m
from app import schema as s
from config import config

CFG = config()

PAGE_SIZE = 30
PAGE = 1


def _general_audit_events(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [event for day in payload["groups"] for group in day["items"] for event in group["items"]]


def test_get_movies(client: TestClient, db: Session, auth_user_owner: m.User):
    movies = db.scalars(sa.select(m.Movie)).all()
    assert movies

    # /api/movies/?lang=uk&page=1&size=30&sort_order=desc&sort_by=id
    response = client.get("/api/movies", params={"page": PAGE, "size": PAGE_SIZE})
    assert response.status_code == status.HTTP_200_OK
    data = s.PaginationDataOut.model_validate(response.json())
    assert data
    assert len(data.items) == PAGE_SIZE
    assert data.total
    assert data.page == PAGE
    assert data.size == PAGE_SIZE
    assert data.pages

    # Test with auth user
    response = client.get("/api/movies", params={"page": PAGE, "size": PAGE_SIZE, "user_uuid": auth_user_owner.uuid})
    assert response.status_code == status.HTTP_200_OK
    data = s.PaginationDataOut.model_validate(response.json())
    assert data
    assert data.items


def test_get_movie(client: TestClient, db: Session, auth_simple_user: m.User, auth_user_owner: m.User):
    movie = db.scalar(sa.select(m.Movie))
    assert movie

    # Test anonymous user
    response = client.get(f"/api/movies/{movie.key}")
    assert response.status_code == status.HTTP_200_OK
    data = s.MovieOut.model_validate(response.json())
    assert data
    assert data.key == movie.key

    # Test authorized user
    response = client.get(f"/api/movies/{movie.key}", params={"user_uuid": auth_simple_user.uuid})
    assert response.status_code == status.HTTP_200_OK
    simple_user_data = s.MovieOut.model_validate(response.json())
    assert simple_user_data
    assert simple_user_data.key == movie.key

    # Test owner user
    response = client.get(f"/api/movies/{movie.key}", params={"user_uuid": auth_user_owner.uuid})
    assert response.status_code == status.HTTP_200_OK
    owner_data = s.MovieOut.model_validate(response.json())
    assert owner_data
    assert owner_data.key == movie.key


def test_focus_preview_is_localized_and_does_not_record_visits(client: TestClient, db: Session):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.characters.any(), m.Movie.visual_profiles.any()))
    assert movie
    visits = (
        sa.select(sa.func.count())
        .select_from(m.AuditLog)
        .where(m.AuditLog.event_type == "movie.visited", m.AuditLog.entity_id == movie.id)
    )
    assert db.scalar(visits) == 0
    for lang in (s.Language.EN, s.Language.UK):
        response = client.get(f"/api/movies/preview/{movie.key}", params={"lang": lang.value})
        assert response.status_code == status.HTTP_200_OK
        preview = s.MovieFocusPreviewOut.model_validate(response.json())
        assert preview.description == movie.get_description(lang)
        assert set(preview.genres) == {genre.get_name(lang) for genre in movie.genres}
        assert preview.directors == [director.full_name(lang) for director in movie.directors]
        actors = dict.fromkeys(
            role.actor for role in sorted(movie.characters, key=lambda role: (role.order, role.actor_id))
        )
        assert preview.actors == [actor.full_name(lang) for actor in list(actors)[:4]]
        owner_profile = next(
            profile for profile in movie.visual_profiles if profile.user.role == s.UserRole.OWNER.value
        )
        assert [(item.name, item.rating) for item in preview.criteria] == [
            (rating.criterion.get_name(lang), rating.rating)
            for rating in sorted(owner_profile.ratings, key=lambda rating: rating.order)
        ]

    assert client.get("/api/movies/preview/unknown-movie").status_code == status.HTTP_404_NOT_FOUND
    assert db.scalar(visits) == 0
    assert client.get(f"/api/movies/{movie.key}").status_code == status.HTTP_200_OK
    assert db.scalar(visits) == 1


def test_super_search_comparison(client: TestClient, db: Session):
    url = "/api/movies/super-search/"
    params: dict[str, Any] = {"comparison": True, "lang": "en", "size": 100}
    expected: dict[int, dict[str, float]] = {}
    columns = set()
    for kind, key, links, model in (
        ("genre", "action", m.movie_genres, m.Genre),
        ("genre", "drama", m.movie_genres, m.Genre),
        ("subgenre", "superhero", m.movie_subgenres, m.Subgenre),
        ("specification", "prison", m.movie_specifications, m.Specification),
        ("keyword", "friendship-character-chemistry", m.movie_keywords, m.Keyword),
        (
            "action_time",
            db.scalars(sa.select(m.ActionTime.key).join(m.movie_action_times)).first(),
            m.movie_action_times,
            m.ActionTime,
        ),
    ):
        columns.add(f"{kind}:{key}")
        params.setdefault(kind, []).append(f"{key}(0,100)")
        for movie_id, score in db.execute(
            sa.select(links.c.movie_id, links.c.percentage_match).join(model).where(model.key == key)
        ):
            expected.setdefault(movie_id, {})[f"{kind}:{key}"] = score

    movies = {movie.id: movie for movie in db.scalars(sa.select(m.Movie).where(m.Movie.id.in_(expected)))}
    for direction in ("asc", "desc"):
        sort = {"sort_by": "percentage_match", "sort_filter": "genre:action", "sort_order": direction}
        ordered = sorted(
            movies, key=lambda mid: ((1 if direction == "asc" else -1) * expected[mid].get("genre:action", 0), mid)
        )
        for page in (1, 2):
            response = client.get(url, params={**params, **sort, "size": 3, "page": page})
            assert response.status_code == 200
            data = response.json()
            assert data["total"] == len(movies)
            for item, mid in zip(data["items"], ordered[(page - 1) * 3 : page * 3], strict=True):
                assert item["key"] == movies[mid].key
                assert item["percentage_match"] == {column: expected[mid].get(column, 0) for column in columns}

    durations = {movie.key: movie.duration for movie in movies.values()}
    for field in ("title", "duration", "rating", "release_date"):
        items = client.get(url, params={**params, "sort_by": field, "sort_order": "asc"}).json()["items"]
        if field == "title":
            values = [item["title"].lower() for item in items]
        elif field == "rating":
            values = [item["average_rating"] for item in items]
        elif field == "duration":
            values = [durations[item["key"]] for item in items]
        else:
            values = [item[field] for item in items]
        assert values == sorted(values)

    memberships = {
        movie.key: {
            "actor": {actor.key for actor in movie.actors},
            "director": {director.key for director in movie.directors},
            "character": {credit.character.key for credit in movie.characters},
            "shared_universe": {movie.shared_universe.key} if movie.shared_universe else set(),
            "visual_profile": {profile.category.key for profile in movie.visual_profiles},
        }
        for movie in db.scalars(sa.select(m.Movie))
    }
    selected = {
        kind: sorted({key for row in memberships.values() for key in row[kind]})[:2]
        for kind in next(iter(memberships.values()))
    }
    response = client.get(
        url,
        params={
            **params,
            **selected,
            "sort_by": "percentage_match",
            "sort_filter": f"actor:{selected['actor'][0]}",
            "sort_order": "desc",
        },
    )
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(selected["actor"]) == 2
    scores = [item["percentage_match"][f"actor:{selected['actor'][0]}"] for item in items]
    assert scores[0] == 100 and scores[-1] is None
    for item in items:
        for kind, keys in selected.items():
            for key in keys:
                expected_score = 100 if key in memberships[item["key"]][kind] else None
                assert item["percentage_match"][f"{kind}:{key}"] == expected_score
        assert all(isinstance(item["percentage_match"][column], (int, float)) for column in columns)

    invalid = client.get(url, params={**params, "sort_by": "percentage_match", "sort_filter": "genre:unselected"})
    assert invalid.status_code == 422


def test_super_search_ratings(client: TestClient, db: Session):
    url = "/api/movies/super-search/"
    rating = db.scalars(sa.select(m.Rating).order_by(m.Rating.rating.desc())).first()
    assert rating is not None
    for comparison in (True, False):
        params: dict[str, Any] = {"comparison": comparison, "sort_by": "my_rating", "user_uuid": rating.user.uuid}
        item = client.get(url, params=params).json()["items"][0]
        movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == item["key"]))
        assert movie is not None
        assert item["average_rating"] == movie.average_rating
        assert item["my_rating"] == rating.rating
        assert "rating" not in item
        guest = client.get(url, params={"comparison": comparison}).json()["items"]
        assert all(row["my_rating"] is None for row in guest)


def test_super_search_page_size(client: TestClient):
    url = "/api/movies/super-search/"
    first = client.get(url).json()
    expanded = client.get(url, params={"page": 1, "size": 24}).json()
    assert first["size"] == len(first["items"]) == 12
    assert expanded["size"] == len(expanded["items"]) == 24
    assert expanded["items"][:12] == first["items"]
    assert expanded["total"] == first["total"]
    assert expanded["pages"] == (first["total"] + 23) // 24 < first["pages"]
    assert client.get(url, params={"size": 0}).status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert client.get(url, params={"size": 101}).status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_super_search(client: TestClient, db: Session):
    # Check filter membership across the entire fixture catalog.
    client.params = client.params.set("size", "100")
    movies = db.scalars(sa.select(m.Movie)).all()
    assert movies

    SEARCH_GENRE = "action(10,100)"

    response = client.get("/api/movies/super-search/", params={"genre": SEARCH_GENRE})
    assert response.status_code == status.HTTP_200_OK
    data = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert data
    assert len(data.items)

    # Test super search to find a specific movie (The Shawshank Redemption)
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie
    director = db.scalar(sa.select(m.Director).where(m.Director.key == "frank-darabont"))
    assert director
    actor = db.scalar(sa.select(m.Actor).where(m.Actor.key == "morgan-freeman"))
    assert actor

    SEARCH_PARAMS = {
        "genre": "drama(10,100)",
        "specification": "prison(10,100)",
        "actor": "morgan-freeman",
        "director": "frank-darabont",
    }

    response = client.get("/api/movies/super-search/", params=SEARCH_PARAMS)
    assert response.status_code == status.HTTP_200_OK
    data = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert data
    assert [m for m in data.items if m.key == movie.key]

    # Test shared universe search
    shared_universe = db.scalar(sa.select(m.SharedUniverse))
    assert shared_universe

    response = client.get("/api/movies/super-search/", params={"shared_universe": shared_universe.key})
    assert response.status_code == status.HTTP_200_OK
    data = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert data

    # Test visual profile search
    # For now only owner has visual profile
    visual_profile = db.scalar(sa.select(m.VisualProfile).where(m.VisualProfile.movie_id == movie.id))
    assert visual_profile

    response = client.get("/api/movies/super-search/", params={"visual_profile": movie.visual_profiles[0].category.key})
    assert response.status_code == status.HTTP_200_OK
    data = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert data
    assert [m for m in data.items if m.key == movie.key]

    ### Duration search

    SEARCH_DURATION = "90,102"
    # American Psycho - 1h 42m (102)
    # The Mask - 1h 41m (101)
    # Shrek - 1h 30m (90)
    # Groundhog Day - 1h 41m (101)
    MOVIES_COUNT = 4

    response = client.get("/api/movies/super-search/", params={"duration": SEARCH_DURATION})
    assert response.status_code == status.HTTP_200_OK
    data = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert data
    assert len(data.items) == MOVIES_COUNT

    ### Rating search

    SEARCH_RATING = "7.5,10"
    VISUAL_EFFECTS = "1.5"
    # The Avengers
    # The Lord of the Rings: The Two Towers
    # The Lord of the Rings: The Return of the King
    # Terminator 2: Judgment Day
    # The Matrix
    MOVIES_COUNT = 5

    response = client.get(
        "/api/movies/super-search/", params={"rating": SEARCH_RATING, "visual_effects": VISUAL_EFFECTS}
    )
    assert response.status_code == status.HTTP_200_OK
    data = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert data
    assert len(data.items) == MOVIES_COUNT

    ### Exclude specification search

    # The Shawshank Redemption has "prison" specification
    # Excluding it should remove the movie from the results
    response = client.get("/api/movies/super-search/", params={"genre": "drama(10,100)"})
    assert response.status_code == status.HTTP_200_OK
    all_drama = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert all_drama

    response = client.get(
        "/api/movies/super-search/", params={"genre": "drama(10,100)", "exclude_specification": "prison"}
    )
    assert response.status_code == status.HTTP_200_OK
    drama_no_prison = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert drama_no_prison

    # Excluding a specification must reduce (or equal) the result count
    assert drama_no_prison.total is not None and all_drama.total is not None
    assert drama_no_prison.total <= all_drama.total
    # The Shawshank Redemption (has "prison" spec) must not appear in the excluded results
    assert not any(item.key == "the-shawshank-redemption" for item in drama_no_prison.items)

    ### Exclude genre search

    # The Shawshank Redemption has "crime" genre
    # Excluding it should remove the movie from the drama results
    response = client.get("/api/movies/super-search/", params={"genre": "drama(10,100)"})
    assert response.status_code == status.HTTP_200_OK
    all_drama_for_genre = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert all_drama_for_genre
    assert any(item.key == "the-shawshank-redemption" for item in all_drama_for_genre.items)

    response = client.get("/api/movies/super-search/", params={"genre": "drama(10,100)", "exclude_genre": "crime"})
    assert response.status_code == status.HTTP_200_OK
    drama_no_crime = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert drama_no_crime

    assert drama_no_crime.total is not None and all_drama_for_genre.total is not None
    assert drama_no_crime.total <= all_drama_for_genre.total
    assert not any(item.key == "the-shawshank-redemption" for item in drama_no_crime.items)

    ### Exclude subgenre search

    # Batman Begins has "superhero" subgenre
    # Excluding it should remove the movie from the action results
    response = client.get("/api/movies/super-search/", params={"genre": "action(10,100)"})
    assert response.status_code == status.HTTP_200_OK
    all_action = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert all_action
    assert any(item.key == "batman-begins" for item in all_action.items)

    response = client.get(
        "/api/movies/super-search/", params={"genre": "action(10,100)", "exclude_subgenre": "superhero"}
    )
    assert response.status_code == status.HTTP_200_OK
    action_no_superhero = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert action_no_superhero

    assert action_no_superhero.total is not None and all_action.total is not None
    assert action_no_superhero.total <= all_action.total
    assert not any(item.key == "batman-begins" for item in action_no_superhero.items)

    ### Exclude keyword search

    # The Shawshank Redemption has "friendship-character-chemistry" keyword
    # Excluding it should remove the movie from the drama results
    response = client.get(
        "/api/movies/super-search/",
        params={"genre": "drama(10,100)", "exclude_keyword": "friendship-character-chemistry"},
    )
    assert response.status_code == status.HTTP_200_OK
    drama_no_friendship = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert drama_no_friendship

    assert drama_no_friendship.total is not None and all_drama.total is not None
    assert drama_no_friendship.total <= all_drama.total
    assert not any(item.key == "the-shawshank-redemption" for item in drama_no_friendship.items)

    ### Exclude action_time search

    # The Shawshank Redemption has "20th-century" action time
    # Excluding it should remove the movie from the drama results
    response = client.get(
        "/api/movies/super-search/", params={"genre": "drama(10,100)", "exclude_action_time": "20th-century"}
    )
    assert response.status_code == status.HTTP_200_OK
    drama_no_20th = Page[s.SuperSearchMovieOut].model_validate(response.json())
    assert drama_no_20th

    assert drama_no_20th.total is not None and all_drama.total is not None
    assert drama_no_20th.total <= all_drama.total
    assert not any(item.key == "the-shawshank-redemption" for item in drama_no_20th.items)


def test_super_search_exclusions(client: TestClient, db: Session):
    movies = db.scalars(sa.select(m.Movie)).all()
    keys = {movie.key for movie in movies}
    filters = {
        "actor": {actor.key for movie in movies for actor in movie.actors},
        "director": {director.key for movie in movies for director in movie.directors},
        "character": {credit.character.key for movie in movies for credit in movie.characters},
        "shared_universe": {movie.shared_universe.key for movie in movies if movie.shared_universe},
        "visual_profile": {profile.category.key for movie in movies for profile in movie.visual_profiles},
    }
    url = "/api/movies/super-search/"
    for field, values in filters.items():
        selected = sorted(values)[:2]
        assert selected
        included = client.get(url, params={field: selected, "size": 100})
        assert included.status_code == status.HTTP_200_OK
        matches = {item["key"] for item in included.json()["items"]}
        assert matches
        excluded = client.get(url, params={f"exclude_{field}": selected, "inner_exact_match": True, "size": 100})
        assert excluded.status_code == status.HTTP_200_OK
        assert {item["key"] for item in excluded.json()["items"]} == keys - matches

    response = client.get(
        url,
        params={
            "actor": "morgan-freeman",
            "director": "frank-darabont",
            "exclude_actor": "morgan-freeman",
            "exclude_director": "frank-darabont",
        },
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["total"] == 0


def test_search(client: TestClient, db: Session):
    movie = db.scalar(sa.select(m.Movie))
    assert movie

    SEARCH_QUERY = movie.get_title(s.Language.EN)

    response = client.get("/api/movies/search/", params={"query": SEARCH_QUERY})
    assert response.status_code == status.HTTP_200_OK
    data = s.SearchResults.model_validate(response.json())
    assert data
    assert [m for m in data.results if m.key == movie.key]


def test_get_movie_filters(client: TestClient, db: Session):
    movies = list(db.scalars(sa.select(m.Movie).limit(5)))
    actor, other_actor = db.scalars(sa.select(m.Actor).limit(2))
    director, other_director = db.scalars(sa.select(m.Director).limit(2))
    actor.movies, other_actor.movies = movies, movies[:4]
    director.movies, other_director.movies = movies[:2], movies[:1]
    actor.avatar = "actor.jpg"
    other_actor.avatar = "other-actor.jpg"
    director.avatar = "director.jpg"
    other_director.avatar = "other-director.jpg"
    db.commit()

    response = client.get("/api/movies/filters/")
    assert response.status_code == status.HTTP_200_OK
    data = s.MovieFiltersListOut.model_validate(response.json())
    assert data.genres
    assert data.subgenres
    assert data.specifications
    assert data.keywords
    assert data.action_times
    actors = {item.id: item for item in data.actors}
    directors = {item.id: item for item in data.directors}
    assert actors[actor.id].avatar == "actor.jpg"
    assert actors[other_actor.id].avatar is None
    assert directors[director.id].avatar == "director.jpg"
    assert directors[other_director.id].avatar is None
    assert data.characters
    assert data.shared_universes
    assert data.visual_profile_categories


def test_pre_create_movie_data(client: TestClient, auth_user_owner: m.User, auth_simple_user: m.User):
    """Should return all data needed for movie creation"""

    response = client.get(
        "/api/movies/pre-create/",
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK
    data = s.MoviePreCreateData.model_validate(response.json())
    assert data
    assert data.actors
    assert data.directors
    assert data.genres
    assert data.specifications
    assert data.keywords
    assert data.action_times
    assert data.shared_universes
    assert data.base_movies
    assert data.characters

    # Test pre-create movie data with simple user - should fail
    response = client.get(
        "/api/movies/pre-create/",
        params={"user_uuid": auth_simple_user.uuid},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_create_movie(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    actor = db.scalar(sa.select(m.Actor))
    assert actor
    director = db.scalar(sa.select(m.Director))
    assert director

    character = db.scalar(sa.select(m.Character))
    assert character

    genre = db.scalar(sa.select(m.Genre).where(m.Genre.subgenres.any()))
    assert genre
    assert genre.subgenres

    specification = db.scalar(sa.select(m.Specification))
    assert specification
    keyword = db.scalar(sa.select(m.Keyword))
    assert keyword
    action_time = db.scalar(sa.select(m.ActionTime))
    assert action_time

    category = db.scalar(sa.select(m.VisualProfileCategory))
    assert category

    form_data = s.MovieFormData(
        key="test-create-key",
        title_uk="Test create UK",
        title_en="Test create EN",
        description_uk="Text UK",
        description_en="Text EN",
        release_date="2025-01-03T09:56:44.611Z",
        duration=100,
        budget=1000000,
        domestic_gross=3000000,
        worldwide_gross=5000000,
        location_uk="Location UK",
        location_en="Location EN",
        actors_keys=[
            s.ActorCharacterKey(
                key=actor.key,
                character_key=character.key,
                # character_name_uk="Char uk name",
                # character_name_en="Char en name",
            )
        ],
        directors_keys=[director.key],
        genres=[
            s.MovieFilterField(
                name="Test name",
                key=genre.key,
                percentage_match=100,
                subgenre_parent_key="",
            )
        ],
        subgenres=[
            s.MovieFilterField(
                name="Test name",
                key=genre.subgenres[0].key,
                percentage_match=80,
                subgenre_parent_key=genre.key,
            )
        ],
        specifications=[
            s.MovieFilterField(key=specification.key, percentage_match=70, name="Test name", subgenre_parent_key="")
        ],
        keywords=[s.MovieFilterField(key=keyword.key, percentage_match=50, name="Test name", subgenre_parent_key="")],
        action_times=[
            s.MovieFilterField(key=action_time.key, percentage_match=100, name="Test name", subgenre_parent_key="")
        ],
        rating_criterion_type=s.RatingCriterion.BASIC,
        rating=5,
        rating_criteria=s.BaseRatingCriteria(
            acting=5,
            plot_storyline=5,
            script_dialogue=5,
            music=5,
            enjoyment=5,
            production_design=5,
            visual_effects=5,
            scare_factor=5,
            humor=5,
            animation_cartoon=5,
        ),
        category_key=category.key,
        category_criteria=[
            s.VisualProfileCriterionData(
                key=criterion.key,
                rating=5,
                name=criterion.get_name(s.Language.EN),
                description=criterion.get_description(s.Language.EN),
            )
            for criterion in category.criteria
        ],
    )

    poster_name = "1_The Shawshank Redemption.png"
    poster_path = f"{CFG.TEST_DATA_PATH}{poster_name}"

    with open(poster_path, "rb") as image:
        response = client.post(
            "/api/movies",
            data={"form_data": form_data.model_dump_json()},
            files={"file": (poster_name, image, "image/png")},
            params={"lang": s.Language.EN.value, "user_uuid": auth_user_owner.uuid},
        )

    assert response.status_code == status.HTTP_201_CREATED
    new_movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.key))
    assert new_movie
    assert new_movie.poster_colors and new_movie.poster_colors["harmonized"]
    assert new_movie.ratings
    assert new_movie.visual_profiles

    # Test create with existing key - should fail
    with open(poster_path, "rb") as image:
        response = client.post(
            "/api/movies",
            data={"form_data": form_data.model_dump_json()},
            files={"file": (poster_name, image, "image/png")},
            params={"lang": s.Language.EN.value, "user_uuid": auth_user_owner.uuid},
        )
    assert response.status_code == status.HTTP_409_CONFLICT

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.key))
    assert movie

    # Test create movie with simple user - should fail
    with open(poster_path, "rb") as image:
        response = client.post(
            "/api/movies",
            data={"form_data": form_data.model_dump_json()},
            files={"file": (poster_name, image, "image/png")},
            params={"lang": s.Language.EN.value, "user_uuid": auth_simple_user.uuid},
        )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_quick_movies(client: TestClient, auth_user_owner: m.User, auth_simple_user: m.User):
    form_data = s.QuickMovieFormData(
        key="test-quick-add-key",
        title_en="Test quick EN",
        rating=5,
        rating_criterion_type=s.RatingCriterion.BASIC,
        rating_criteria=s.BaseRatingCriteria(
            acting=5,
            plot_storyline=5,
            script_dialogue=5,
            music=5,
            enjoyment=5,
            production_design=5,
            visual_effects=5,
            scare_factor=5,
            humor=5,
            animation_cartoon=5,
        ),
    )

    initial_movie_data = get_movies_data_from_file()

    response = client.post(
        "/api/movies/quick-add/", json=form_data.model_dump(), params={"user_uuid": auth_user_owner.uuid}
    )
    assert response.status_code == status.HTTP_201_CREATED

    updated_movie_data = get_movies_data_from_file()
    assert len(initial_movie_data) + 1 == len(updated_movie_data)

    # Test quick add with existing (in file) key
    response = client.post(
        "/api/movies/quick-add/", json=form_data.model_dump(), params={"user_uuid": auth_user_owner.uuid}
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST

    remove_quick_movie(form_data.key)

    current_movies = get_movies_data_from_file()
    assert len(initial_movie_data) == len(current_movies)

    # Test quick add with simple user - should fail
    response = client.post(
        "/api/movies/quick-add/", json=form_data.model_dump(), params={"user_uuid": auth_simple_user.uuid}
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_get_random_movies(client: TestClient):
    """Test 10 random movies"""
    response = client.get("/api/movies/random/")
    assert response.status_code == status.HTTP_200_OK
    data = s.MovieCarouselList.model_validate(response.json())
    assert data
    assert len(data.movies) == 10


# TODO: Update test
# def test_get_similar_movies(client: TestClient, db: Session):
#     movie = db.scalar(sa.select(m.Movie))
#     assert movie

#     response = client.get("/api/movies/similar/", params={"movie_key": movie.key})
#     assert response.status_code == status.HTTP_200_OK
#     data = s.SimilarMovieOutList.model_validate(response.json())
#     assert data
#     assert data.similar_movies


def test_similar_movies_audit(client: TestClient, db: Session, auth_user_owner: m.User):
    from api.controllers.audit_log import (
        record_similar_movies_change,
        snapshot_movie_reference,
        snapshot_similar_movies,
    )

    movies = db.scalars(sa.select(m.Movie).where(m.Movie.collection_base_movie_id.is_(None))).all()
    assert len(movies) >= 7
    base, others = movies[0], movies[1:7]
    source_movie = snapshot_movie_reference(base)

    db.execute(sa.delete(m.MovieSimilarity))
    for idx, other in enumerate(others):
        a_id, b_id = sorted((base.id, other.id))
        db.add(m.MovieSimilarity(movie_a_id=a_id, movie_b_id=b_id, score=0.9 - idx * 0.1))
    db.commit()

    snapshot = snapshot_similar_movies(db, base.id)
    assert len(snapshot) == 5  # top 5 only
    assert [e["rank"] for e in snapshot] == [1, 2, 3, 4, 5]
    assert snapshot[0]["similarity_score"] >= snapshot[-1]["similarity_score"]
    assert {"en", "uk"} <= set(snapshot[0]["title"])
    assert "poster" in snapshot[0]

    # first generation: old list is empty
    assert record_similar_movies_change(db, base.id, auth_user_owner, old=[], source_movie=source_movie)
    # same list again: nothing to record
    assert (
        record_similar_movies_change(
            db,
            base.id,
            auth_user_owner,
            old=snapshot,
            source_movie=source_movie,
        )
        is None
    )
    db.commit()

    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == base.id, m.AuditLog.event_type == "movie.similar_movies.updated")
        .order_by(m.AuditLog.id.desc())
    )
    assert audit
    assert audit.changes["similar_movies"]["old"] == []
    assert audit.changes["similar_movies"]["new"] == snapshot
    assert audit.changes["source_movie"] == source_movie
    assert isinstance(audit.changes["source_movie"]["title"], str)

    history_response = client.get(
        f"/api/audit-logs/movie/{base.key}",
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert history_response.status_code == status.HTTP_200_OK
    history_item = next(item for item in history_response.json()["items"] if item["id"] == audit.id)
    assert history_item["changes"]["source_movie"] == source_movie

    response = client.get("/api/movies/similar/", params={"movie_key": base.key})
    assert response.status_code == status.HTTP_200_OK
    assert [x["key"] for x in response.json()["similar_movies"]][:5] == [e["key"] for e in snapshot]


def test_recalculate_similarities_audit(client: TestClient, db: Session, auth_user_owner: m.User):
    source_movie = db.scalar(sa.select(m.Movie).where(m.Movie.is_deleted.is_(False)).order_by(m.Movie.id))
    assert source_movie
    db.execute(sa.delete(m.MovieSimilarity))
    db.execute(sa.delete(m.AuditLog))
    db.commit()

    response = client.post(
        "/api/movies/recalculate-similarities/",
        params={"user_uuid": auth_user_owner.uuid, "source_movie_key": source_movie.key},
    )
    assert response.status_code == status.HTTP_200_OK

    db.expire_all()
    logs = db.scalars(sa.select(m.AuditLog).where(m.AuditLog.event_type == "movie.similar_movies.updated")).all()
    pairs = db.scalar(sa.select(sa.func.count()).select_from(m.MovieSimilarity))
    assert bool(logs) == bool(pairs)
    for entry in logs:
        assert entry.user_id == auth_user_owner.id
        change = entry.changes["similar_movies"]
        assert change["old"] == []
        assert 1 <= len(change["new"]) <= 5
        assert entry.changes["source_movie"] == {
            "key": source_movie.key,
            "title": next(
                translation.title
                for translation in source_movie.translations
                if translation.language == s.Language.EN.value
            ),
            "poster": source_movie.poster,
        }

    summary_response = client.get(
        "/api/audit-logs",
        params={
            "user_uuid": auth_user_owner.uuid,
            "category": "similar_movies",
            "limit": 100,
        },
    )
    assert summary_response.status_code == status.HTTP_200_OK
    summary_events = _general_audit_events(summary_response.json())
    assert len(summary_events) == len(logs)
    assert all(
        event["source_movie"] == entry.changes["source_movie"]
        for event in summary_events
        for entry in logs
        if event["id"] == entry.id
    )
    latest_event = summary_response.json()["latest_event"]
    assert latest_event["event_type"] == "movie.similar_movies.updated"
    latest_log = max(logs, key=lambda entry: entry.id)
    assert latest_event["id"] == latest_log.id
    assert latest_event["source_movie"] == latest_log.changes["source_movie"]


def test_get_movie_description(client: TestClient, db: Session):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie

    response = client.get(f"/api/movies/description/{movie.key}")
    assert response.status_code == status.HTTP_200_OK
    data = s.MovieDescriptionOut.model_validate(response.json())
    assert data
    assert data.description_en is not None
    assert data.description_uk is not None

    # Test with non-existent movie key
    response = client.get("/api/movies/description/non-existent-movie")
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_edit_description(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie

    form_data = s.MovieEditDescription(
        movie_key=movie.key,
        description_en="Updated description EN",
        description_uk="Updated description UK",
    )

    response = client.put(
        "/api/movies/description/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK

    db.refresh(movie)
    assert movie.get_description(s.Language.EN) == "Updated description EN"
    assert movie.get_description(s.Language.UK) == "Updated description UK"

    # Test with simple user - should fail
    response = client.put(
        "/api/movies/description/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_simple_user.uuid},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_edit_title(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie

    form_data = s.MovieEditTitle(
        movie_key=movie.key,
        title_en="Updated title EN",
        title_uk="Updated title UK",
    )
    response = client.put(
        "/api/movies/title/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK

    db.refresh(movie)
    assert movie.get_title(s.Language.EN) == form_data.title_en
    assert movie.get_title(s.Language.UK) == form_data.title_uk
    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == movie.id, m.AuditLog.event_type == "movie.title.updated")
        .order_by(m.AuditLog.id.desc())
    )
    assert audit
    assert audit.user_id == auth_user_owner.id
    assert audit.changes["en"]["new"] == form_data.title_en
    assert audit.changes["uk"]["new"] == form_data.title_uk

    response = client.put(
        "/api/movies/title/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_simple_user.uuid},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_edit_movie_details(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie

    form_data = s.MovieEditDetails(
        movie_key=movie.key,
        release_date=datetime.datetime(2025, 3, 4),
        duration=123,
        location_en="Updated location EN",
        location_uk="Updated location UK",
    )
    response = client.put(
        "/api/movies/details/",
        json=form_data.model_dump(mode="json"),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK

    db.refresh(movie)
    assert movie.release_date is not None
    assert movie.release_date.isoformat() == form_data.release_date.isoformat()
    assert movie.duration == form_data.duration
    assert movie.get_location(s.Language.EN) == form_data.location_en
    assert movie.get_location(s.Language.UK) == form_data.location_uk
    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == movie.id, m.AuditLog.event_type == "movie.details.updated")
        .order_by(m.AuditLog.id.desc())
    )
    assert audit
    assert audit.user_id == auth_user_owner.id
    assert audit.changes["release_date"]["new"] == form_data.release_date.isoformat()
    assert audit.changes["duration"]["new"] == form_data.duration
    assert audit.changes["en"]["new"] == {"location": form_data.location_en}
    assert audit.changes["uk"]["new"] == {"location": form_data.location_uk}

    response = client.put(
        "/api/movies/details/",
        json=form_data.model_dump(mode="json"),
        params={"user_uuid": auth_simple_user.uuid},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_general_audit_history_excludes_event_types(client: TestClient, db: Session, auth_user_owner: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie
    db.add_all(
        [
            m.AuditLog(
                entity_type="movie",
                entity_id=movie.id,
                event_type="movie.description.updated",
                user_id=auth_user_owner.id,
                changes={},
            ),
            m.AuditLog(
                entity_type="movie",
                entity_id=movie.id,
                event_type="movie.created",
                user_id=auth_user_owner.id,
                changes={},
            ),
        ]
    )
    db.flush()
    db.commit()
    params = {"user_uuid": auth_user_owner.uuid, "event_type": ["movie.description.updated", "movie.created"]}

    response = client.get(
        "/api/audit-logs",
        params={**params, "exclude_event_type": "movie.description.updated"},
    )
    assert response.status_code == status.HTTP_200_OK
    events = [item["event_type"] for item in _general_audit_events(response.json())]
    assert events == ["movie.created"]

    response = client.get(
        "/api/audit-logs",
        params={
            **params,
            "exclude_event_type": ["movie.description.updated", "movie.created"],
        },
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["groups"] == []


def test_edit_description_audit_log(client: TestClient, db: Session, auth_user_owner: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie
    old_en = movie.get_description(s.Language.EN)
    old_uk = movie.get_description(s.Language.UK)

    def edit(en: str, uk: str):
        return client.put(
            "/api/movies/description/",
            json={"movie_key": movie.key, "description_en": en, "description_uk": uk},
            params={"user_uuid": auth_user_owner.uuid},
        )

    assert edit("New EN", old_uk).status_code == status.HTTP_200_OK
    assert edit("New EN", "New UK").status_code == status.HTTP_200_OK

    url = f"/api/audit-logs/movie/{movie.key}"
    response = client.get(url, params={"user_uuid": auth_user_owner.uuid, "limit": 1})
    assert response.status_code == status.HTTP_200_OK
    page1 = response.json()
    assert len(page1["items"]) == 1 and page1["next_cursor"]
    assert page1["items"][0]["event_type"] == "movie.description.updated"
    assert page1["items"][0]["user_id"] == auth_user_owner.id
    assert page1["items"][0]["changes"] == {"uk": {"old": old_uk, "new": "New UK"}}

    response = client.get(url, params={"user_uuid": auth_user_owner.uuid, "limit": 1, "cursor": page1["next_cursor"]})
    page2 = response.json()
    assert page2["next_cursor"] is None
    assert page2["items"][0]["changes"] == {"en": {"old": old_en, "new": "New EN"}}

    response = client.get(url, params={"user_uuid": auth_user_owner.uuid, "cursor": "bad"})
    assert response.status_code == status.HTTP_400_BAD_REQUEST

    response = client.get("/api/audit-logs/movie/no-such-movie", params={"user_uuid": auth_user_owner.uuid})
    assert response.status_code == status.HTTP_404_NOT_FOUND

    response = client.get(f"/api/audit-logs/unknown/{movie.key}", params={"user_uuid": auth_user_owner.uuid})
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_general_audit_history(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie
    for text in ("A", "B"):
        response = client.put(
            "/api/movies/description/",
            json={"movie_key": movie.key, "description_en": text, "description_uk": text},
            params={"user_uuid": auth_user_owner.uuid},
        )
        assert response.status_code == status.HTTP_200_OK

    params: dict[str, Any] = {"user_uuid": auth_user_owner.uuid, "limit": 1}
    response = client.get("/api/audit-logs", params=params)
    assert response.status_code == status.HTTP_200_OK
    page1 = response.json()
    assert len(page1["groups"]) == 1 and page1["next_cursor"]
    assert len(page1["groups"][0]["items"]) == 1
    summary_group = page1["groups"][0]["items"][0]
    assert len(summary_group["items"]) == 1
    item = summary_group["items"][0]
    assert summary_group["id"] == item["id"]
    assert page1["groups"][0]["date"] == item["created_at"][:10]
    assert item["user_id"] == auth_user_owner.id
    assert "user_name" in item
    assert item["user_role"] == auth_user_owner.role
    assert item["event_type"] == "movie.description.updated"
    assert item["entity_type"] == "movie"
    assert item["entity_key"] == movie.key
    assert "changes" not in item

    response = client.get("/api/audit-logs", params={**params, "cursor": page1["next_cursor"]})
    assert response.status_code == status.HTTP_200_OK
    assert _general_audit_events(response.json())[0]["id"] < item["id"]

    response = client.get("/api/audit-logs", params={**params, "event_type": "movie.visited"})
    assert response.status_code == status.HTTP_200_OK
    assert all(i["event_type"] == "movie.visited" for i in _general_audit_events(response.json()))

    latest = page1["latest_event"]
    assert latest["id"] == item["id"]

    assert item["entity_title"] and "entity_poster" in item

    base: dict[str, Any] = {"user_uuid": auth_user_owner.uuid, "limit": 100}

    def ids(**extra):
        response = client.get("/api/audit-logs", params={**base, **extra})
        assert response.status_code == status.HTTP_200_OK
        return [i["id"] for i in _general_audit_events(response.json())]

    everything = ids()
    assert ids(sort="asc") == everything[::-1]
    assert ids(user_id=auth_user_owner.id) == everything
    assert ids(user_id=auth_user_owner.id + 9999) == []
    assert ids(entity_type="movie", entity_key=movie.key) == everything
    assert ids(entity_type="movie", entity_key="no-such-movie") == []
    assert ids(category="content") == everything
    assert ids(event_type="movie.rating.created") == []
    assert ids(event_type="movie.description.updated") == everything
    assert ids(event_type=["movie.description.updated", "movie.created"]) == everything
    assert ids(event_type="movie.keywords.updated") == []
    description_ids = ids(event_type="movie.description.updated")
    assert ids(exclude_event_type="movie.description.updated") == [
        event_id for event_id in everything if event_id not in description_ids
    ]
    assert (
        ids(
            event_type=["movie.description.updated", "movie.created"],
            exclude_event_type="movie.description.updated",
        )
        == []
    )
    assert ids(category="similar_movies") == []
    assert ids(search="Shawshank!") == everything
    assert ids(search="zzzzzz-nothing") == []
    today = item["created_at"][:10]
    assert ids(date_from=today, date_to=today, timezone="UTC") == everything
    assert ids(date_to="2000-01-01") == []
    assert ids(sort="asc", limit=1)

    for bad in (
        {"category": "nope"},
        {"category": "ratings"},
        {"category": "visits"},
        {"category": "content", "event_type": "movie.similar_movies.updated"},
        {"category": "content", "exclude_event_type": "movie.similar_movies.updated"},
        {"entity_key": "x"},
        {"entity_type": "unknown"},
        {"date_from": "2026-02-01", "date_to": "2026-01-01"},
    ):
        response = client.get("/api/audit-logs", params={**base, **bad})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, bad

    response = client.get("/api/audit-logs", params={**params, "cursor": "bad"})
    assert response.status_code == status.HTTP_400_BAD_REQUEST

    response = client.get("/api/audit-logs/users", params={"user_uuid": auth_user_owner.uuid})
    assert response.status_code == status.HTTP_200_OK
    users = response.json()["users"]
    assert any(u["id"] == auth_user_owner.id and u["role"] == auth_user_owner.role and u["full_name"] for u in users)

    response = client.get("/api/audit-logs", params={"user_uuid": auth_simple_user.uuid})
    assert response.status_code == status.HTTP_403_FORBIDDEN
    response = client.get("/api/audit-logs/users", params={"user_uuid": auth_simple_user.uuid})
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_general_audit_history_search_normalizes_query(client: TestClient, db: Session, auth_user_owner: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie
    db.add(
        m.AuditLog(
            entity_type="movie",
            entity_id=movie.id,
            event_type="movie.description.updated",
            user_id=auth_user_owner.id,
            changes={},
        )
    )
    db.commit()

    response = client.get(
        "/api/audit-logs",
        params={"user_uuid": auth_user_owner.uuid, "search": "Shawshank!"},
    )
    assert response.status_code == status.HTTP_200_OK
    events = _general_audit_events(response.json())
    assert any(item["entity_key"] == movie.key for item in events)


def test_general_audit_history_groups_by_day_user_and_movie(
    client: TestClient,
    db: Session,
    auth_user_owner: m.User,
    auth_simple_user: m.User,
):
    movies = db.scalars(sa.select(m.Movie).order_by(m.Movie.id).limit(2)).all()
    assert len(movies) == 2
    movie_a, movie_b = movies
    day = datetime.datetime(2026, 1, 10)
    rows = [
        (movie_a, auth_user_owner.id, day.replace(hour=13)),
        (movie_a, auth_simple_user.id, day.replace(hour=12)),
        (movie_b, auth_user_owner.id, day.replace(hour=11)),
        (movie_a, auth_user_owner.id, day.replace(hour=10)),
        (movie_b, None, day.replace(hour=9)),
        (movie_a, None, day.replace(hour=8)),
        (movie_a, auth_user_owner.id, day.replace(day=9, hour=23)),
    ]
    db.add_all(
        [
            m.AuditLog(
                entity_type="movie",
                entity_id=movie.id,
                event_type="movie.title.updated",
                user_id=user_id,
                changes={},
                created_at=created_at,
            )
            for movie, user_id, created_at in rows
        ]
    )
    db.commit()

    response = client.get(
        "/api/audit-logs",
        params={
            "user_uuid": auth_user_owner.uuid,
            "event_type": "movie.title.updated",
            "date_from": "2026-01-09",
            "date_to": "2026-01-10",
            "timezone": "UTC",
            "limit": 100,
        },
    )

    assert response.status_code == status.HTTP_200_OK
    groups_by_day = response.json()["groups"]
    assert [group["date"] for group in groups_by_day] == ["2026-01-10", "2026-01-09"]
    assert len(groups_by_day[0]["items"]) == 4
    assert len(groups_by_day[1]["items"]) == 1

    first_day_groups = {(group["user_id"], group["entity_key"]): group for group in groups_by_day[0]["items"]}
    owner_movie_a = first_day_groups[(auth_user_owner.id, movie_a.key)]
    assert [item["created_at"] for item in owner_movie_a["items"]] == sorted(
        [item["created_at"] for item in owner_movie_a["items"]], reverse=True
    )
    assert len(owner_movie_a["items"]) == 2
    assert len(first_day_groups[(auth_simple_user.id, movie_a.key)]["items"]) == 1
    assert len(first_day_groups[(auth_user_owner.id, movie_b.key)]["items"]) == 1

    anonymous_groups = [group for group in groups_by_day[0]["items"] if group["user_id"] is None]
    assert len(anonymous_groups) == 1
    assert len(anonymous_groups[0]["items"]) == 2
    assert {item["entity_key"] for item in anonymous_groups[0]["items"]} == {movie_a.key, movie_b.key}


def test_get_actors(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    response = client.get("/api/movies/actors/", params={"user_uuid": auth_user_owner.uuid})
    assert response.status_code == status.HTTP_200_OK
    data = s.MovieGetActors.model_validate(response.json())
    assert data
    assert data.actors
    assert data.characters

    # Test with simple user - should fail
    response = client.get("/api/movies/actors/", params={"user_uuid": auth_simple_user.uuid})
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_edit_actors(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie

    old_actor_ids = {actor.id for actor in movie.actors}
    old_char_ids = {rel.character_id for rel in movie.characters}

    # Pick an actor and character that are not currently associated with this movie
    new_actor = db.scalar(sa.select(m.Actor).where(m.Actor.key.not_in([a.key for a in movie.actors])))
    assert new_actor
    new_character = db.scalar(
        sa.select(m.Character).where(m.Character.key.not_in([r.character.key for r in movie.characters]))
    )
    assert new_character

    form_data = s.MovieEditActors(
        movie_key=movie.key,
        actors=[s.ActorCharacterKey(key=new_actor.key, character_key=new_character.key)],
    )

    response = client.put(
        "/api/movies/actors/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK

    db.refresh(movie)

    # Both the many-to-many (movie_actors) and the rich join (movie_actor_character)
    # must reflect the new state — the missing movie_actors sync was the original bug.
    assert len(movie.actors) == 1
    assert movie.actors[0].id == new_actor.id

    assert len(movie.characters) == 1
    assert movie.characters[0].actor_id == new_actor.id
    assert movie.characters[0].character_id == new_character.id

    # Old actors must be gone from both tables
    assert not any(a.id in old_actor_ids for a in movie.actors)
    assert not any(rel.character_id in old_char_ids for rel in movie.characters)

    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == movie.id, m.AuditLog.event_type == "movie.actors.updated")
        .order_by(m.AuditLog.id.desc())
    )
    assert audit
    new_list = audit.changes["actors"]["new"]
    assert len(new_list) == 1
    assert new_list[0]["key"] == new_actor.key
    assert new_list[0]["character_key"] == new_character.key
    assert {"key", "name", "avatar", "character_key", "character_name"} == set(new_list[0])
    assert audit.changes["actors"]["old"]

    # Test with simple user - should fail
    response = client.put(
        "/api/movies/actors/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_simple_user.uuid},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_get_directors(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    response = client.get("/api/movies/directors/", params={"user_uuid": auth_user_owner.uuid})
    assert response.status_code == status.HTTP_200_OK
    data = s.MovieGetDirectors.model_validate(response.json())
    assert data
    assert data.directors

    # Test with simple user - should fail
    response = client.get("/api/movies/directors/", params={"user_uuid": auth_simple_user.uuid})
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_edit_directors(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie

    director = db.scalar(sa.select(m.Director))
    assert director

    form_data = s.MovieEditDirectors(
        movie_key=movie.key,
        directors=[director.key],
    )

    response = client.put(
        "/api/movies/directors/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK

    db.refresh(movie)
    assert any(d.key == director.key for d in movie.directors)

    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == movie.id, m.AuditLog.event_type == "movie.directors.updated")
        .order_by(m.AuditLog.id.desc())
    )
    if audit:  # no row when the seed already had exactly this director
        assert [d["key"] for d in audit.changes["directors"]["new"]] == [director.key]
        assert {"key", "name", "avatar"} == set(audit.changes["directors"]["new"][0])

    # Test with simple user - should fail
    response = client.put(
        "/api/movies/directors/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_simple_user.uuid},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_edit_box_office(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-shawshank-redemption"))
    assert movie

    old = {"budget": movie.budget, "domestic_gross": movie.domestic_gross, "worldwide_gross": movie.worldwide_gross}

    form_data = s.MovieBoxOfficeIn(
        movie_key=movie.key,
        budget=25000000,
        domestic_gross=16000000,
        worldwide_gross=16000000,
    )

    response = client.put(
        "/api/movies/box-office/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK

    db.refresh(movie)
    assert movie.budget == form_data.budget
    assert movie.domestic_gross == form_data.domestic_gross
    assert movie.worldwide_gross == form_data.worldwide_gross

    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == movie.id, m.AuditLog.event_type == "movie.box_office.updated")
        .order_by(m.AuditLog.id.desc())
    )
    assert audit
    assert audit.user_id == auth_user_owner.id
    assert audit.changes == {
        key: {"old": old[key], "new": getattr(form_data, key)} for key in old if old[key] != getattr(form_data, key)
    }

    # Test with simple user - should fail
    response = client.put(
        "/api/movies/box-office/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_simple_user.uuid},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_get_movie_genres_subgenres(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    genres = db.scalars(sa.select(m.Genre)).all()
    assert genres
    subgenres = db.scalars(sa.select(m.Subgenre)).all()
    assert subgenres

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == "the-dark-knight"))
    assert movie
    assert movie.genres
    assert movie.subgenres

    response = client.get(
        "/api/movies/genres-subgenres/", params={"movie_key": movie.key, "user_uuid": auth_user_owner.uuid}
    )
    assert response.status_code == status.HTTP_200_OK
    data = s.GenresSubgenresOut.model_validate(response.json())
    assert data
    assert data.genres

    test_genre = s.GenreItemFieldEditIn(key=genres[0].key, name="Test Genre", percentage_match=70)
    test_subgenre = s.GenreItemFieldEditIn(key=subgenres[0].key, name="Test Subgenre", percentage_match=30)
    form_data = s.GenreItemFieldEditFormIn(
        genres=[test_genre],
        subgenres=[test_subgenre],
    )
    response = client.put(
        "/api/movies/genres-subgenres/",
        json=form_data.model_dump(),
        params={"movie_key": movie.key, "user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK
    assert movie.genres[0].key == test_genre.key
    assert movie.subgenres[0].key == test_subgenre.key
    # Check percentage match
    genre_pm = next(
        (
            mg.percentage_match
            for mg in db.query(m.movie_genres).filter_by(movie_id=movie.id, genre_id=movie.genres[0].id)
        ),
        0.0,
    )
    subgenre_pm = next(
        (
            mg.percentage_match
            for mg in db.query(m.movie_subgenres).filter_by(movie_id=movie.id, subgenre_id=movie.subgenres[0].id)
        ),
        0.0,
    )
    assert genre_pm == test_genre.percentage_match
    assert subgenre_pm == test_subgenre.percentage_match

    db.expire_all()
    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == movie.id, m.AuditLog.event_type == "movie.genres.updated")
        .order_by(m.AuditLog.id.desc())
    )
    assert audit
    if audit.changes.get("genres", {}).get("new"):
        entry = audit.changes["genres"]["new"][0]
        assert entry["key"] == test_genre.key and entry["percentage_match"] == test_genre.percentage_match
        assert {"en", "uk"} <= set(entry["name"])
    if audit.changes.get("subgenres", {}).get("new"):
        entry = audit.changes["subgenres"]["new"][0]
        assert entry["key"] == test_subgenre.key and entry["percentage_match"] == test_subgenre.percentage_match
        assert entry["genre"]["key"] and {"en", "uk"} <= set(entry["genre"]["name"])

    # Test with simple user - should fail
    response = client.get(
        "/api/movies/genres-subgenres/", params={"movie_key": movie.key, "user_uuid": auth_simple_user.uuid}
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_manage_movie_collection(client: TestClient, db: Session, auth_user_owner: m.User):
    movies = db.scalars(
        sa.select(m.Movie).where(m.Movie.relation_type.is_(None), m.Movie.collection_base_movie_id.is_(None))
    ).all()
    assert len(movies) >= 3
    a, b, c = movies[:3]
    params = {"user_uuid": auth_user_owner.uuid}
    url = "/api/movies/collection/"

    def bases():
        response = client.get("/api/movies/standalone/", params=params)
        assert response.status_code == status.HTTP_200_OK
        return {x.key: x for x in s.MovieStandaloneList.model_validate(response.json()).bases}

    def collection():
        db.refresh(a)
        members = db.scalars(
            sa.select(m.Movie).where(m.Movie.collection_base_movie_id == a.id).order_by(m.Movie.collection_order)
        ).all()
        return a, members

    assert a.key in bases()

    # standalone movie becomes a base (order 1 by default)
    form: dict[str, Any] = {
        "base_movie_key": a.key,
        "movies": [
            {"movie_key": b.key, "relation_type": "sequel", "collection_order": 3},
            {"movie_key": c.key, "relation_type": "prequel", "collection_order": 2},
        ],
    }
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    base, members = collection()
    assert [x.key for x in members] == [c.key, b.key]
    assert base.collection_order == 1

    # base order can be changed, its type cannot
    base_row = {"movie_key": a.key, "relation_type": "base", "collection_order": 5}
    form["movies"] = [*form["movies"], base_row]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    assert collection()[0].collection_order == 5
    base_row["relation_type"] = "sequel"
    assert client.put(url, json=form, params=params).status_code == status.HTTP_400_BAD_REQUEST
    base_row["relation_type"] = "base"
    base_row["collection_order"] = 1
    form["movies"] = form["movies"][:2] + [base_row]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    assert collection()[0].collection_order == 1
    form["movies"] = form["movies"][:2]

    # members take the base's order, base omitted: it moves to the free slot
    form["movies"] = [
        {"movie_key": c.key, "relation_type": "prequel", "collection_order": 1},
        {"movie_key": b.key, "relation_type": "sequel", "collection_order": 3},
    ]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    base, members = collection()
    assert base.collection_order == 2
    assert [x.key for x in members] == [c.key, b.key]
    form["movies"] = form["movies"][:1] + [{"movie_key": b.key, "relation_type": "sequel", "collection_order": 3}]

    # reorder + remove a member
    form["movies"] = [{"movie_key": b.key, "relation_type": "spin_off", "collection_order": 2}]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    base, members = collection()
    assert [(x.key, x.relation_type) for x in members] == [(b.key, "spin_off")]
    db.refresh(c)
    assert c.relation_type is None and c.collection_base_movie_id is None

    # empty list dissolves the collection
    form["movies"] = []
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    assert a.key in bases()
    db.refresh(a)
    db.refresh(b)
    assert a.relation_type is None and b.relation_type is None


def test_edit_collection_audit_log(client: TestClient, db: Session, auth_user_owner: m.User):
    a, b, c = db.scalars(
        sa.select(m.Movie).where(m.Movie.relation_type.is_(None), m.Movie.collection_base_movie_id.is_(None))
    ).all()[:3]
    params = {"user_uuid": auth_user_owner.uuid}
    url = "/api/movies/collection/"
    form: dict[str, Any] = {
        "base_movie_key": a.key,
        "movies": [
            {"movie_key": b.key, "relation_type": "sequel", "collection_order": 3},
            {"movie_key": c.key, "relation_type": "prequel", "collection_order": 2},
        ],
    }
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK

    def logs():
        return db.scalars(
            sa.select(m.AuditLog)
            .where(m.AuditLog.entity_id == a.id, m.AuditLog.event_type == "movie.collection.updated")
            .order_by(m.AuditLog.id)
        ).all()

    change = logs()[0].changes["collection"]
    assert change["old"] == []
    assert [(x["key"], x["relation_type"], x["order"]) for x in change["new"]] == [
        (a.key, "base", 1),
        (c.key, "prequel", 2),
        (b.key, "sequel", 3),
    ]
    assert set(change["new"][0]) == {"key", "title", "poster", "relation_type", "order"}
    assert set(change["new"][0]["title"]) >= {"en", "uk"}

    # adding a member and changing a relation type: full lists on both sides
    d = db.scalars(
        sa.select(m.Movie).where(m.Movie.relation_type.is_(None), m.Movie.collection_base_movie_id.is_(None))
    ).first()
    assert d is not None
    form["movies"] = [
        {"movie_key": b.key, "relation_type": "spin_off", "collection_order": 3},
        {"movie_key": c.key, "relation_type": "prequel", "collection_order": 2},
        {"movie_key": d.key, "relation_type": "sequel", "collection_order": 4},
    ]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    change = logs()[-1].changes["collection"]
    assert [x["key"] for x in change["old"]] == [a.key, c.key, b.key]
    assert [x["key"] for x in change["new"]] == [a.key, c.key, b.key, d.key]
    assert change["old"][2]["relation_type"] == "sequel" and change["new"][2]["relation_type"] == "spin_off"
    form["movies"] = form["movies"][:2]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    count = len(logs())

    # unchanged resubmit logs nothing; dissolving logs the removal
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    assert len(logs()) == count
    form["movies"] = []
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    last = logs()[-1].changes["collection"]
    assert last["new"] == [] and len(last["old"]) == 3


def test_collection_base_order_shifts_when_earlier_member_removed(
    client: TestClient, db: Session, auth_user_owner: m.User
):
    a, b, c, d = db.scalars(
        sa.select(m.Movie).where(m.Movie.relation_type.is_(None), m.Movie.collection_base_movie_id.is_(None))
    ).all()[:4]
    params = {"user_uuid": auth_user_owner.uuid}
    url = "/api/movies/collection/"
    form = {
        "base_movie_key": a.key,
        "movies": [
            {"movie_key": b.key, "relation_type": "prequel", "collection_order": 1},
            {"movie_key": c.key, "relation_type": "prequel", "collection_order": 2},
            {"movie_key": d.key, "relation_type": "sequel", "collection_order": 4},
        ],
    }
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    db.refresh(a)
    assert a.collection_order == 3

    # base at 3: remove the member at 1, the others move up and so does the base
    form["movies"] = [
        {"movie_key": b.key, "relation_type": "prequel", "collection_order": 1},
        {"movie_key": c.key, "relation_type": "prequel", "collection_order": 2},
        {"movie_key": d.key, "relation_type": "sequel", "collection_order": 4},
        {"movie_key": a.key, "relation_type": "base", "collection_order": 3},
    ]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    form["movies"] = [
        {"movie_key": c.key, "relation_type": "prequel", "collection_order": 1},
        {"movie_key": d.key, "relation_type": "sequel", "collection_order": 3},
    ]
    assert client.put(url, json=form, params=params).status_code == status.HTTP_200_OK
    db.expire_all()
    assert a.collection_order == 2
