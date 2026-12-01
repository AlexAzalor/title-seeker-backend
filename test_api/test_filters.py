import sqlalchemy as sa
import pytest

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from app import models as m
from app import schema as s
from app.models.movie_filters.movie_keywords import movie_keywords
from app.models.movie_filters.movie_specifications import movie_specifications

from config import config

CFG = config()


@pytest.mark.parametrize("filter_type", ["specification", "keyword", "visual-profile"])
def test_top_movies_only_include_base_and_standalone(
    filter_type: str, client: TestClient, db: Session, auth_user_owner: m.User
):
    movies = list(db.scalars(sa.select(m.Movie).order_by(m.Movie.id).limit(12)).all())
    assert len(movies) == 12
    for movie in movies:
        movie.relation_type = s.RelatedMovie.SEQUEL.value
        movie.is_deleted = False
    movies[0].relation_type = s.RelatedMovie.BASE.value
    movies[1].relation_type = None
    movies[2].relation_type = None
    movies[2].is_deleted = True

    if filter_type in ("specification", "keyword"):
        excluded_keys = ("rewatch", "didnt-watch", "ordinary-world", "franchise")
        item: m.Specification | m.Keyword | None
        if filter_type == "specification":
            table = movie_specifications
            id_column = table.c.specification_id
            db.execute(sa.update(m.Specification).values(movie_count=0))
            item = db.scalar(
                sa.select(m.Specification).where(m.Specification.key.not_in(excluded_keys)).order_by(m.Specification.id)
            )
        else:
            table = movie_keywords
            id_column = table.c.keyword_id
            db.execute(sa.update(m.Keyword).values(movie_count=0))
            item = db.scalar(sa.select(m.Keyword).where(m.Keyword.key.not_in(excluded_keys)).order_by(m.Keyword.id))
        assert item
        item.movie_count = 10
        db.execute(sa.delete(table).where(id_column == item.id))
        db.execute(
            table.insert(),
            [{"movie_id": movie.id, id_column.name: item.id, "percentage_match": 100.0} for movie in movies],
        )
    else:
        db.execute(sa.update(m.VisualProfileRating).values(rating=0))
        category = db.scalar(sa.select(m.VisualProfileCategory).order_by(m.VisualProfileCategory.id))
        criteria = list(db.scalars(sa.select(m.VisualProfileCategoryCriterion).limit(6)).all())
        assert category and len(criteria) == 6
        for movie in movies:
            profile = m.VisualProfile(movie_id=movie.id, user_id=auth_user_owner.id, category_id=category.id)
            profile.ratings = [m.VisualProfileRating(criterion_id=criterion.id, rating=5) for criterion in criteria]
            db.add(profile)

    db.commit()
    url = f"/api/filters/top-movies-by-{filter_type}/"
    response = client.get(url)
    assert response.status_code == status.HTTP_200_OK
    assert {movie["key"] for movie in response.json()["movies"]} == {movies[0].key, movies[1].key}

    movies[0].relation_type = s.RelatedMovie.REMAKE.value
    movies[1].relation_type = s.RelatedMovie.PREQUEL.value
    db.commit()
    response = client.get(url)
    assert response.status_code == status.HTTP_404_NOT_FOUND


def assert_filter_audit(db: Session, movie: m.Movie, event_type: str, field: str, new_key: str, pm: float):
    db.expire_all()
    audit = db.scalar(
        sa.select(m.AuditLog)
        .where(m.AuditLog.entity_id == movie.id, m.AuditLog.event_type == event_type)
        .order_by(m.AuditLog.id.desc())
    )
    assert audit
    entry = next(e for e in audit.changes[field]["new"] if e["key"] == new_key)
    assert entry["percentage_match"] == pm
    assert {"en", "uk"} <= set(entry["name"])


def test_get_specifications(client: TestClient, db: Session, auth_user_owner: m.User):
    specifications = db.scalars(sa.select(m.Specification)).all()
    assert specifications

    response = client.get(
        "/api/filters/specifications/",
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK
    data = s.FilterList.model_validate(response.json())
    assert data
    assert data.items


def test_get_keywords(client: TestClient, db: Session, auth_user_owner: m.User):
    keywords = db.scalars(sa.select(m.Keyword)).all()
    assert keywords

    response = client.get(
        "/api/filters/keywords/",
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK
    data = s.FilterList.model_validate(response.json())
    assert data
    assert data.items


def test_get_action_times(client: TestClient, db: Session, auth_user_owner: m.User):
    action_times = db.scalars(sa.select(m.ActionTime)).all()
    assert action_times

    response = client.get(
        "/api/filters/action-times/",
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_200_OK
    data = s.FilterList.model_validate(response.json())
    assert data
    assert data.items


def test_create_specification(client: TestClient, db: Session, auth_user_owner: m.User, auth_simple_user: m.User):
    NEW_SPEC_KEY = "test_specification"

    specification = db.scalar(sa.select(m.Specification).where(m.Specification.key == NEW_SPEC_KEY))
    assert not specification

    form_data = s.MovieFilterFormIn(
        key=NEW_SPEC_KEY,
        name_uk="Тестовий специфікація",
        name_en="Test specification",
        description_uk="Тестовий опис специфікації",
        description_en="Test specification description",
    )

    response = client.post(
        "/api/filters/specifications/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_201_CREATED
    data = s.FilterItemOut.model_validate(response.json())
    assert data
    assert data.key == NEW_SPEC_KEY

    # # Test update specifications (on movie page)
    movie = db.scalar(sa.select(m.Movie))
    assert movie
    assert not [s for spec in movie.specifications if spec.key == NEW_SPEC_KEY]

    add_form_data = s.FilterFormIn(
        movie_key=movie.key,
        items=[
            s.FilterItemField(
                key=NEW_SPEC_KEY,
                name="Test specification",
                percentage_match=70.0,
            ),
            s.FilterItemField(
                key="philosophical",
                name="Philosophical",
                percentage_match=40.0,
            ),
        ],
    )

    response = client.put(
        "/api/movies/specifications/",
        json=add_form_data.model_dump(),
        params={
            "user_uuid": auth_user_owner.uuid,
        },
    )
    assert response.status_code == status.HTTP_200_OK
    assert [s for spec in movie.specifications if spec.key == NEW_SPEC_KEY]
    assert_filter_audit(db, movie, "movie.specifications.updated", "specifications", NEW_SPEC_KEY, 70.0)

    # Test edit specification by simple user
    response = client.put(
        "/api/movies/specifications/",
        json=add_form_data.model_dump(),
        params={
            "user_uuid": auth_simple_user.uuid,
        },
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN

    # Test update specification with existing key
    specification = db.scalar(sa.select(m.Specification).where(m.Specification.key == NEW_SPEC_KEY))
    assert specification

    update_form_data = s.FilterFieldsWithUUID(
        uuid=specification.uuid,
        key="new-test-specification-2",
        name_uk="Тестовий специфікація 2",
        name_en="Test specification 2",
        description_uk="Тестовий опис специфікації 2",
        description_en="Test specification description 2",
    )
    response = client.put(
        "/api/filters/",
        json=update_form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid, "type": s.FilterEnum.SPECIFICATION.value},
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert specification.key == update_form_data.key

    # Test get filters fields for form
    response = client.get(
        "/api/filters/form-fields/",
        params={
            "user_uuid": auth_user_owner.uuid,
            "item_key": specification.key,
            "type": s.FilterEnum.SPECIFICATION.value,
        },
    )
    assert response.status_code == status.HTTP_200_OK
    form_data_out = s.FilterFieldsWithUUID.model_validate(response.json())
    assert form_data_out
    assert form_data_out.key == specification.key


def test_create_keyword(client: TestClient, db: Session, auth_user_owner: m.User):
    NEW_KEYWORD_KEY = "test_keyword"

    keyword = db.scalar(sa.select(m.Keyword).where(m.Keyword.key == NEW_KEYWORD_KEY))
    assert not keyword

    form_data = s.MovieFilterFormIn(
        key=NEW_KEYWORD_KEY,
        name_uk="Тестове ключове слово",
        name_en="Test keyword",
        description_uk="Тестовий опис ключового слова",
        description_en="Test keyword description",
    )

    response = client.post(
        "/api/filters/keywords/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_201_CREATED
    data = s.FilterItemOut.model_validate(response.json())
    assert data
    assert data.key == NEW_KEYWORD_KEY

    # Test update keyword for movie
    movie = db.scalar(sa.select(m.Movie))
    assert movie
    assert not [s for keyword in movie.keywords if keyword.key == NEW_KEYWORD_KEY]

    add_form_data = s.FilterFormIn(
        movie_key=movie.key,
        items=[
            s.FilterItemField(
                key=NEW_KEYWORD_KEY,
                name="Test keyword",
                percentage_match=70.0,
            ),
            s.FilterItemField(
                key="cool-antagonist",
                name="Cool Antagonist",
                percentage_match=40.0,
            ),
        ],
    )

    response = client.put(
        "/api/movies/keywords/",
        json=add_form_data.model_dump(),
        params={
            "user_uuid": auth_user_owner.uuid,
        },
    )
    assert response.status_code == status.HTTP_200_OK
    assert [s for keyword in movie.keywords if keyword.key == NEW_KEYWORD_KEY]
    assert_filter_audit(db, movie, "movie.keywords.updated", "keywords", NEW_KEYWORD_KEY, 70.0)


def test_create_action_time(client: TestClient, db: Session, auth_user_owner: m.User):
    NEW_AT_KEY = "test_action_time"

    action_time = db.scalar(sa.select(m.ActionTime).where(m.ActionTime.key == NEW_AT_KEY))
    assert not action_time

    form_data = s.MovieFilterFormIn(
        key=NEW_AT_KEY,
        name_uk="Тест час події",
        name_en="Test action_time",
        description_uk="Тестовий опис часу події",
        description_en="Test action_time description",
    )

    response = client.post(
        "/api/filters/action-times/",
        json=form_data.model_dump(),
        params={"user_uuid": auth_user_owner.uuid},
    )
    assert response.status_code == status.HTTP_201_CREATED
    data = s.FilterItemOut.model_validate(response.json())
    assert data
    assert data.key == NEW_AT_KEY

    # Test update action_time for movie
    movie = db.scalar(sa.select(m.Movie))
    assert movie
    assert not [s for at in movie.action_times if at.key == NEW_AT_KEY]

    add_form_data = s.FilterFormIn(
        movie_key=movie.key,
        items=[
            s.FilterItemField(
                key=NEW_AT_KEY,
                name="Test action_time",
                percentage_match=70.0,
            ),
            s.FilterItemField(
                key="21st-century",
                name="21st Century",
                percentage_match=40.0,
            ),
        ],
    )

    response = client.put(
        "/api/movies/action-times/",
        json=add_form_data.model_dump(),
        params={
            "user_uuid": auth_user_owner.uuid,
        },
    )
    assert response.status_code == status.HTTP_200_OK
    assert [s for at in movie.action_times if at.key == NEW_AT_KEY]
    assert_filter_audit(db, movie, "movie.action_times.updated", "action_times", NEW_AT_KEY, 70.0)
