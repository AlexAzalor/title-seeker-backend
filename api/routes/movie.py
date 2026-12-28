import json
from datetime import datetime
from random import randint
from typing import Annotated, Any, Literal, Sequence

from fastapi_pagination import Page, Params
from fastapi_pagination.customization import CustomizedPage, UseParamsFields
from fastapi_pagination.ext.sqlalchemy import paginate
import sqlalchemy as sa
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query, status, File, UploadFile

from sqlalchemy.orm import Session, selectinload

from app.services.poster_colors import movie_colors
from api.controllers.galaxy_map import explore_similar, galaxy_map
from app.schema.galaxy_map import GalaxyMapEdge, GalaxyMapExploreIn, GalaxyMapIn, GalaxyMapOut
from api.controllers.create_movie import (
    add_image_to_s3_bucket,
    delete_image_from_s3_bucket,
    get_image_metadata,
    get_poster_metadata,
    get_versioned_poster_filename,
    add_poster_to_new_movie,
    add_new_characters,
    add_new_movie_rating,
    add_visual_profile,
    create_new_movie,
    get_movies_data_from_file,
    remove_quick_movie,
    set_percentage_match,
)
from api.controllers.collection import (
    CollectionError,
    get_standalone_movies_data,
    update_collection,
)
from api.controllers.movie import (
    build_movie_query,
    get_main_genres_for_movies,
    get_movie_data,
    get_ranked_similar_movies,
    movie_focus_preview,
    movies_to_previews,
)
from api.controllers.tournament import get_tournament_pool, movies_details
from api.controllers.audit_log import (
    MOVIE_ACTION_TIMES_UPDATED,
    MOVIE_ACTORS_UPDATED,
    MOVIE_BOX_OFFICE_UPDATED,
    MOVIE_COLLECTION_UPDATED,
    MOVIE_CREATED,
    MOVIE_DESCRIPTION_UPDATED,
    MOVIE_DETAILS_UPDATED,
    MOVIE_DIRECTORS_UPDATED,
    MOVIE_ENTITY,
    MOVIE_POSTER_UPDATED,
    MOVIE_GENRES_UPDATED,
    MOVIE_KEYWORDS_UPDATED,
    MOVIE_SPECIFICATIONS_UPDATED,
    MOVIE_TITLE_UPDATED,
    record_audit,
    log_movie_visit,
    record_similar_movies_change,
    snapshot_movie_reference,
    snapshot_similar_movies,
    snapshot_movie_collection,
    snapshot_movie_actors,
    snapshot_movie_directors,
    snapshot_movie_filter,
    snapshot_movie_genres,
)
from api.controllers.movie_filters import get_filters, get_genre_filters, get_people_filters
from api.controllers.super_search import (
    comparison_columns,
    get_duration_query_conditions,
    get_exclude_action_time_conditions,
    get_exclude_genre_conditions,
    get_exclude_keyword_conditions,
    get_exclude_specification_conditions,
    get_exclude_subgenre_conditions,
    get_filter_query_conditions,
    get_genre_query_conditions,
    get_people_query_conditions,
    get_rating_query_conditions,
    get_shared_universe_query_conditions,
    get_visual_profile_query_conditions,
)
from api.dependency.user import get_admin, get_current_user, get_owner
from api.utils import extract_word, get_error_message, get_quick_movie_file_path, normalize_query
import app.models as m
import app.schema as s
from app.database import get_db
from app.logger import log
from config import config

CFG = config()

movie_router = APIRouter(prefix="/movies", tags=["Movies"])

UPLOAD_DIRECTORY = "./uploads/posters/"


@movie_router.get(
    "/",
    status_code=status.HTTP_200_OK,
    response_model=Page[s.MoviePreviewOut],
    responses={status.HTTP_404_NOT_FOUND: {"description": "Movies not found"}},
)
def get_movies(
    sort_by: s.SortBy = s.SortBy.RATED_AT,
    sort_order: s.SortOrder = s.SortOrder.DESC,
    current_user: m.User | None = Depends(get_current_user),
    lang: s.Language = s.Language.UK,
    db: Session = Depends(get_db),
    params: Params = Depends(),
):
    """Get movies by query params"""

    is_reverse = sort_order == s.SortOrder.DESC

    base_query = build_movie_query(sort_by, is_reverse, current_user)

    def transform_movies_to_preview(movies: Sequence[m.Movie]) -> Sequence[s.MoviePreviewOut]:
        return movies_to_previews(db, list(movies), lang, current_user)

    return paginate(db, base_query, params, transformer=transform_movies_to_preview)


@movie_router.get(
    "/preview/{movie_key}",
    response_model=s.MovieFocusPreviewOut,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Movie not found"}},
)
def get_movie_focus_preview(
    movie_key: str,
    lang: s.Language = s.Language.UK,
    db: Session = Depends(get_db),
):
    """Preview a Super Search result without recording a movie visit. Example: GET /api/movies/preview/the-matrix?lang=en."""
    return movie_focus_preview(db, movie_key, lang)


@movie_router.get(
    "/{movie_key}",
    status_code=status.HTTP_200_OK,
    response_model=s.MovieOut,
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Movie not found"},
    },
)
def get_movie(
    movie_key: str,
    background_tasks: BackgroundTasks,
    lang: s.Language = s.Language.UK,
    current_user: m.User | None = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get all movie details by key"""

    movie = db.scalar(
        sa.select(m.Movie)
        .where(m.Movie.key == movie_key)
        # "selectinload" for deep queries speeds up execution. All other, simple ones, on the contrary, can slow down (like movie.translations).
        .options(
            # Visual profile
            selectinload(m.Movie.visual_profiles)
            .selectinload(m.VisualProfile.ratings)
            .selectinload(m.VisualProfileRating.criterion)
            .selectinload(m.VisualProfileCategoryCriterion.translations),
            # Actor
            selectinload(m.Movie.characters)
            .selectinload(m.MovieActorCharacter.actor)
            .selectinload(m.Actor.translations),
            # Character
            selectinload(m.Movie.characters)
            .selectinload(m.MovieActorCharacter.character)
            .selectinload(m.Character.translations),
        )
    )

    if not movie:
        log(log.ERROR, "Movie [%s] not found", movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    background_tasks.add_task(log_movie_visit, movie.id, current_user.id if current_user else None)

    return get_movie_data(
        movie,
        db,
        lang,
        current_user,
    )


@movie_router.post("/galaxy-map/", response_model=GalaxyMapOut)
def movie_galaxy_map(
    request: GalaxyMapIn,
    lang: s.Language = s.Language.UK,
    current_user: m.User | None = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Load the entire filtered galaxy. Example: POST {"duration": [90, 120]}."""
    return galaxy_map(db, request, lang, current_user)


@movie_router.post("/galaxy-map/similar/", response_model=list[GalaxyMapEdge])
def movie_galaxy_map_similar(request: GalaxyMapExploreIn, db: Session = Depends(get_db)):
    """Score one film against all matches. Example: POST {"duration": [90, 120], "focus_key": "heat"}."""
    return explore_similar(db, request)


SuperSearchPage = CustomizedPage[
    Page[s.SuperSearchMovieOut],
    UseParamsFields(size=Query(12, ge=1, le=100, description="Movies per page")),
]


@movie_router.get(
    "/super-search/",
    status_code=status.HTTP_200_OK,
    response_model=SuperSearchPage,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Movies not found"}},
)
def super_search_movies(
    genre: Annotated[list[str], Query()] = [],
    subgenre: Annotated[list[str], Query()] = [],
    specification: Annotated[list[str], Query()] = [],
    keyword: Annotated[list[str], Query()] = [],
    action_time: Annotated[list[str], Query()] = [],
    actor: Annotated[list[str], Query()] = [],
    director: Annotated[list[str], Query()] = [],
    character: Annotated[list[str], Query()] = [],
    shared_universe: Annotated[list[str], Query()] = [],
    visual_profile: Annotated[list[str], Query()] = [],
    exclude_genre: Annotated[list[str], Query()] = [],
    exclude_subgenre: Annotated[list[str], Query()] = [],
    exclude_specification: Annotated[list[str], Query()] = [],
    exclude_keyword: Annotated[list[str], Query()] = [],
    exclude_action_time: Annotated[list[str], Query()] = [],
    exclude_actor: Annotated[list[str], Query()] = [],
    exclude_director: Annotated[list[str], Query()] = [],
    exclude_character: Annotated[list[str], Query()] = [],
    exclude_shared_universe: Annotated[list[str], Query()] = [],
    exclude_visual_profile: Annotated[list[str], Query()] = [],
    duration: str | None = None,
    rating: str | None = None,
    visual_effects: str | None = None,
    scare_factor: str | None = None,
    humor: str | None = None,
    animation_cartoon: str | None = None,
    exact_match: Annotated[bool, Query()] = False,
    inner_exact_match: Annotated[bool, Query()] = False,
    comparison: bool = Query(False, description="Include selected filter percentages"),
    sort_filter: str | None = Query(None, description="Selected comparison column, e.g. genre:action"),
    sort_by: s.SortBy | Literal["title", "duration", "percentage_match", "my_rating"] = s.SortBy.RATED_AT,
    sort_order: s.SortOrder = s.SortOrder.DESC,
    lang: s.Language = s.Language.UK,
    current_user: m.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Search movies. To show more results, request page=1 with a larger size, e.g. size=24."""

    my_rating = (
        sa.select(m.Rating.rating)
        .where(m.Rating.movie_id == m.Movie.id, m.Rating.user_id == current_user.id)
        .limit(1)
        .scalar_subquery()
        if current_user
        else sa.cast(sa.null(), sa.Float)
    )
    query = sa.select(m.Movie, my_rating).options(selectinload(m.Movie.translations))

    logical_op = sa.and_ if exact_match else sa.or_
    inner_logical_op = sa.and_ if inner_exact_match else sa.or_

    # What Happens to the Query at Each Filter Step?
    # Build conditions for each filter type
    filter_conditions = []

    # RATING + CRITERIA (all combined with AND inside a single ratings.any(...))
    rating_conditions = get_rating_query_conditions(
        rating,
        visual_effects,
        scare_factor,
        humor,
        animation_cartoon,
    )
    if rating_conditions:
        filter_conditions.extend(rating_conditions)

    # GENRES, SUBGENRES
    genre_conditions, subgenre_conditions = get_genre_query_conditions(genre, subgenre, db)
    if genre_conditions:
        filter_conditions.append(inner_logical_op(*genre_conditions))
    if subgenre_conditions:
        filter_conditions.append(inner_logical_op(*subgenre_conditions))

    # SPECIFICATIONS, KEYWORDS, ACTION TIMES
    spec_conditions, keyword_conditions, at_conditions = get_filter_query_conditions(
        specification, keyword, action_time, db
    )
    if spec_conditions:
        filter_conditions.append(inner_logical_op(*spec_conditions))
    if keyword_conditions:
        filter_conditions.append(inner_logical_op(*keyword_conditions))
    if at_conditions:
        filter_conditions.append(inner_logical_op(*at_conditions))

    # ACTORS, DIRECTORS, CHARACTERS
    actor_conditions, director_conditions, char_conditions = get_people_query_conditions(actor, director, character, db)
    if actor_conditions:
        filter_conditions.append(inner_logical_op(*actor_conditions))
    if director_conditions:
        filter_conditions.append(inner_logical_op(*director_conditions))
    if char_conditions:
        filter_conditions.append(inner_logical_op(*char_conditions))

    # SHARED UNIVERSE
    su_conditions = get_shared_universe_query_conditions(shared_universe, db)
    if su_conditions:
        filter_conditions.append(inner_logical_op(*su_conditions))

    # VISUAL PROFILE
    if visual_profile:
        vp_conditions = get_visual_profile_query_conditions(visual_profile, db)
        if vp_conditions:
            filter_conditions.append(inner_logical_op(*vp_conditions))

    if duration:
        duration_conditions = get_duration_query_conditions(duration)
        if duration_conditions:
            filter_conditions.append(inner_logical_op(*duration_conditions))

    # Combine conditions
    if filter_conditions:
        query = query.where(logical_op(*filter_conditions))

    # When inner_exact_match is True, restrict genres/subgenres to exactly the selected ones
    # (movies must not have any genres/subgenres outside those selected)
    if inner_exact_match and genre:
        selected_genre_keys = extract_word(genre)
        if selected_genre_keys:
            query = query.where(~m.Movie.genres.any(m.Genre.key.notin_(selected_genre_keys)))
    if inner_exact_match and subgenre:
        selected_subgenre_keys = extract_word(subgenre)
        if selected_subgenre_keys:
            query = query.where(~m.Movie.subgenres.any(m.Subgenre.key.notin_(selected_subgenre_keys)))

    if inner_exact_match and specification:
        selected_spec_keys = extract_word(specification)
        if selected_spec_keys:
            query = query.where(~m.Movie.specifications.any(m.Specification.key.notin_(selected_spec_keys)))

    if inner_exact_match and keyword:
        selected_keyword_keys = extract_word(keyword)
        if selected_keyword_keys:
            query = query.where(~m.Movie.keywords.any(m.Keyword.key.notin_(selected_keyword_keys)))

    if inner_exact_match and action_time:
        selected_at_keys = extract_word(action_time)
        if selected_at_keys:
            query = query.where(~m.Movie.action_times.any(m.ActionTime.key.notin_(selected_at_keys)))

    # Exclude conditions are always AND — applied after the main filter
    if exclude_genre:
        for cond in get_exclude_genre_conditions(exclude_genre):
            query = query.where(cond)

    if exclude_subgenre:
        for cond in get_exclude_subgenre_conditions(exclude_subgenre):
            query = query.where(cond)

    if exclude_specification:
        exclude_spec_conditions = get_exclude_specification_conditions(exclude_specification)
        for cond in exclude_spec_conditions:
            query = query.where(cond)

    if exclude_keyword:
        for cond in get_exclude_keyword_conditions(exclude_keyword):
            query = query.where(cond)

    if exclude_action_time:
        for cond in get_exclude_action_time_conditions(exclude_action_time):
            query = query.where(cond)

    if exclude_actor:
        query = query.where(~m.Movie.actors.any(m.Actor.key.in_(exclude_actor)))

    if exclude_director:
        query = query.where(~m.Movie.directors.any(m.Director.key.in_(exclude_director)))

    if exclude_character:
        query = query.where(
            ~m.Movie.characters.any(m.MovieActorCharacter.character.has(m.Character.key.in_(exclude_character)))
        )

    if exclude_shared_universe:
        query = query.where(~m.Movie.shared_universe.has(m.SharedUniverse.key.in_(exclude_shared_universe)))

    if exclude_visual_profile:
        query = query.where(
            ~m.Movie.visual_profiles.any(
                m.VisualProfile.category.has(m.VisualProfileCategory.key.in_(exclude_visual_profile))
            )
        )

    columns = {}
    if comparison:
        columns = comparison_columns(genre, subgenre, specification, keyword, action_time)
        for kind, keys, conditions in (
            ("actor", actor, actor_conditions),
            ("director", director, director_conditions),
            ("character", character, char_conditions),
            ("shared_universe", shared_universe, su_conditions),
        ):
            for key, condition in zip(keys, conditions, strict=True):
                columns[f"{kind}:{key}"] = sa.case((condition, 100.0))
        for key in visual_profile:
            matches = m.Movie.visual_profiles.any(m.VisualProfile.category.has(m.VisualProfileCategory.key == key))
            columns[f"visual_profile:{key}"] = sa.case((matches, 100.0))
    if columns:
        query = query.add_columns(*columns.values())

    order: sa.SQLColumnExpression[Any]
    if sort_by == "percentage_match":
        if not sort_filter or sort_filter not in columns:
            raise HTTPException(
                status_code=422,
                detail="Percentage sorting requires comparison=true and a selected sort_filter such as genre:action",
            )
        order = sa.func.coalesce(columns[sort_filter], 0.0)
    elif sort_by == "title":
        translation = m.MovieTranslation
        order = (
            sa.select(sa.func.lower(translation.title))
            .where(translation.movie_id == m.Movie.id)
            .order_by((translation.language == lang.value).desc(), translation.id)
            .limit(1)
            .scalar_subquery()
        )
    elif sort_by == "my_rating":
        order = my_rating
    elif sort_by == "duration":
        order = m.Movie.duration
    elif sort_by == s.SortBy.RELEASE_DATE:
        order = m.Movie.release_date
    elif sort_by == s.SortBy.RANDOM:
        order = sa.func.random()
    elif sort_by == s.SortBy.RATING:
        order = m.Movie.average_rating
    elif sort_by == s.SortBy.RATINGS_COUNT:
        order = m.Movie.ratings_count
    else:
        order = m.Movie.id

    ordering = order.desc() if sort_order == s.SortOrder.DESC else order.asc()
    query = query.order_by(ordering.nulls_last() if sort_by == "my_rating" else ordering, m.Movie.id)

    def movie_to_custom_schema(rows: Sequence[sa.Row]) -> Sequence[s.SuperSearchMovieOut]:
        return [
            s.SuperSearchMovieOut(
                percentage_match=dict(zip(columns, scores, strict=True)),
                key=movie.key,
                title=movie.get_title(lang),
                poster=movie.poster,
                poster_colors=movie.harmonized_poster_colors,
                # TODO: fix none release date
                release_date=movie.release_date if movie.release_date else datetime.now(),
                duration=movie.formatted_duration(lang.value),
                main_genre="",
                average_rating=movie.average_rating,
                my_rating=personal_rating,
            )
            for movie, personal_rating, *scores in rows
        ]

    return paginate(db, query, unwrap_mode="no-unwrap", transformer=movie_to_custom_schema)


@movie_router.get(
    "/search/",
    status_code=status.HTTP_200_OK,
    response_model=s.SearchResults,
    responses={status.HTTP_403_FORBIDDEN: {"description": "Title type not supported"}},
)
def search(
    query: str = Query(default="", max_length=128),
    title_type: s.SearchType = s.SearchType.MOVIES,
    lang: s.Language = s.Language.UK,
    db: Session = Depends(get_db),
):
    """Search titles by query"""

    if title_type != s.SearchType.MOVIES:
        log(log.ERROR, "Title type [%s] not supported", title_type)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Title type not supported")

    normalized_query = normalize_query(query)

    movies_db = (
        db.scalars(
            sa.select(m.Movie)
            .options(selectinload(m.Movie.translations))
            .where(
                m.Movie.translations.any(
                    sa.func.regexp_replace(
                        sa.func.lower(m.MovieTranslation.title), r"[^a-zA-Zа-яА-Я0-9 ]", "", "g"
                    ).ilike(f"%{normalized_query}%")
                )
            )
            .limit(5)
        )
        .unique()
        .all()
    )

    main_genre_map = get_main_genres_for_movies(db, [movie.id for movie in movies_db], lang)

    movies_out = []

    if movies_db:
        for movie in movies_db:
            release_date = movie.release_date.year if movie.release_date else "No release date"
            duration = movie.formatted_duration(lang.value)
            main_genre = main_genre_map.get(movie.id, "No main genre")

            movies_out.append(
                s.SearchResult(
                    key=movie.key,
                    name=movie.get_title(s.Language.EN) + f" ({movie.get_title(s.Language.UK)})",
                    image=movie.poster,
                    extra_info=f"{duration} | {release_date} | {main_genre}",
                    type=s.SearchType.MOVIES,
                )
            )

    return s.SearchResults(
        results=movies_out,
    )


@movie_router.get("/filters/", status_code=status.HTTP_200_OK, response_model=s.MovieFiltersListOut)
def get_movie_filters(
    lang: s.Language = s.Language.UK,
    db: Session = Depends(get_db),
):
    """Get all movie filters"""

    specifications_out, keywords_out, action_times_out, su_out = get_filters(db, lang)
    actors_out, directors_out, characters_out = get_people_filters(db, lang)
    genres_out = get_genre_filters(db, lang)

    # selectinload - used to reduce the number of database requests, especially for loops and working with languages (.get_name(lang)).

    subgenres = db.scalars(
        sa.select(m.Subgenre)
        .options(selectinload(m.Subgenre.translations))  # avoids N+1 queries
        .join(m.Subgenre.translations)
        .where(m.SubgenreTranslation.language == lang.value)
        .order_by(m.Subgenre.movie_count.desc())  # this only works if joined
    ).all()
    if not subgenres:
        log(log.ERROR, "Subgenre [%s] not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subgenre not found")

    visual_profile_categories = db.scalars(
        sa.select(m.VisualProfileCategory).options(selectinload(m.VisualProfileCategory.translations))
    ).all()
    if not visual_profile_categories:
        log(log.ERROR, "Visual profile categories [%s] not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Visual profile categories not found")

    vp_movie_count_rows = (
        db.execute(
            sa.select(m.VisualProfile.category_id, sa.func.count(sa.distinct(m.VisualProfile.movie_id))).group_by(
                m.VisualProfile.category_id
            )
        )
        .tuples()
        .all()
    )
    vp_movie_counts: dict[int, int] = {
        vp_id: movie_count for vp_id, movie_count in vp_movie_count_rows if vp_id is not None
    }

    subgenres_out = [
        s.SubgenreOut(
            key=subgenre.key,
            name=subgenre.get_name(lang),
            description=subgenre.get_description(lang),
            parent_genre_key=subgenre.genre.key,
            movie_count=subgenre.movie_count,
        )
        for subgenre in subgenres
    ]

    vp_categories_out = sorted(
        [
            s.VisualProfileCategoryOut(
                key=category.key,
                name=category.get_name(lang),
                description=category.get_description(lang),
                movie_count=vp_movie_counts.get(category.id, 0),
            )
            for category in visual_profile_categories
        ],
        key=lambda x: x.movie_count,
        reverse=True,
    )

    return s.MovieFiltersListOut(
        genres=genres_out,
        subgenres=subgenres_out,
        specifications=specifications_out,
        keywords=keywords_out,
        action_times=action_times_out,
        actors=actors_out,
        directors=directors_out,
        characters=characters_out,
        visual_profile_categories=vp_categories_out,
        shared_universes=su_out,
    )


@movie_router.get(
    "/pre-create/",
    response_model=s.MoviePreCreateData,
    status_code=status.HTTP_200_OK,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Data not found"}},
)
def get_pre_create_data(
    quick_movie_key: str | None = None,
    lang: s.Language = s.Language.UK,
    current_user: m.User = Depends(get_owner),
    db: Session = Depends(get_db),
):
    """Get pre-create data for a new movie"""

    specifications_out, keywords_out, action_times_out, su_out = get_filters(db, lang)
    actors_out, directors_out, characters_out = get_people_filters(db, lang)
    genres_out = get_genre_filters(db, lang)

    base_movies = db.scalars(
        sa.select(m.Movie)
        .options(selectinload(m.Movie.translations))
        .join(m.Movie.translations)
        .where(m.MovieTranslation.language == lang.value)
        .order_by(
            # Ignore "The" at the beginning of the title (not remove)
            sa.func.regexp_replace(m.MovieTranslation.title, r"^(The\s)", "", "i"),
            m.Movie.relation_type,
        )
    ).all()
    if not base_movies:
        log(log.ERROR, "Base movies not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Base movies not found")

    categories = db.scalars(
        sa.select(m.VisualProfileCategory)
        .options(
            selectinload(m.VisualProfileCategory.translations),
            selectinload(m.VisualProfileCategory.criteria).selectinload(m.VisualProfileCategoryCriterion.translations),
        )
        .join(m.VisualProfileCategory.translations)
        .where(m.VPCategoryTranslation.language == lang.value)
        .order_by(m.VPCategoryTranslation.name)
    ).all()
    if not categories:
        log(log.ERROR, "Title categories not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Title categories not found")

    base_movies_out = [
        s.MovieMenuItem(
            key=base_movie.key,
            name=base_movie.get_title(lang),
        )
        for base_movie in base_movies
    ]

    categories_out = [
        s.VisualProfileData(
            key=category.key,
            name=category.get_name(lang),
            description=category.get_description(lang),
            criteria=[
                s.VisualProfileCriterionData(
                    key=criterion.key,
                    name=criterion.get_name(lang),
                    description=criterion.get_description(lang),
                    rating=0,
                )
                for criterion in category.criteria
            ],
        )
        for category in sorted(categories, key=lambda x: x.id)
    ]

    quick_movie = None

    if quick_movie_key:
        movies = get_movies_data_from_file()

        if movies:
            for movie in movies:
                if movie.key == quick_movie_key:
                    quick_movie = s.QuickMovieFormData(
                        key=movie.key,
                        title_en=movie.title_en,
                        rating=movie.rating,
                        rating_criterion_type=movie.rating_criterion_type,
                        rating_criteria=movie.rating_criteria,
                    )

    return s.MoviePreCreateData(
        visual_profile_categories=categories_out,
        base_movies=base_movies_out,
        actors=actors_out,
        directors=directors_out,
        specifications=specifications_out,
        genres=genres_out,
        keywords=keywords_out,
        action_times=action_times_out,
        quick_movie=quick_movie,
        shared_universes=su_out,
        characters=characters_out,
    )


@movie_router.post(
    "/",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Movie already exists"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Error with type VALIDATION"},
    },
)
def create_movie(
    form_data: Annotated[s.MovieFormData, Body(...)],
    file: UploadFile = File(None),
    lang: s.Language = s.Language.UK,
    is_quick_movie: bool = Query(default=False),
    current_user: m.User = Depends(get_owner),
    db: Session = Depends(get_db),
):
    """Create a new movie"""

    if db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.key)):
        message = get_error_message(lang, "Фільм вже існує", "Movie already exists")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)

    try:
        new_movie = create_new_movie(db, form_data)
        db.add(new_movie)
        # Flush need to get new_movie ID but not commit new data to DB, for rollback (in case of error)
        db.flush()

        new_movie.poster_colors = movie_colors.from_upload(file.file)
        if CFG.ENV == "production":
            file_name = f"{new_movie.id}_{file.filename}"
            new_movie.poster = file_name
            add_image_to_s3_bucket(file, "posters", file_name)
        else:
            add_poster_to_new_movie(new_movie, file, UPLOAD_DIRECTORY)

        set_percentage_match(new_movie.id, db, form_data)

        add_new_characters(new_movie.id, db, form_data.actors_keys)

        add_new_movie_rating(new_movie, db, current_user.id, form_data)

        add_visual_profile(
            form_data.category_key,
            form_data.category_criteria,
            new_movie.id,
            current_user.id,
            db,
        )

        if is_quick_movie:
            remove_quick_movie(form_data.key)

        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=new_movie.id,
            event_type=MOVIE_CREATED,
            user=current_user,
            old={},
            new={"key": new_movie.key},
        )

        db.commit()
        log(log.INFO, "Movie [%s] successfully created", form_data.key)
    except Exception as e:
        db.rollback()
        log(log.ERROR, "Error creating movie [%s]: %s", form_data.key, e)
        error_message = get_error_message(lang, "Помилка створення фільму", "Error creating movie")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{error_message} - {e}")


@movie_router.post(
    "/quick-add/",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Movie already exists"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Error with type VALIDATION"},
    },
)
def quick_add_movie(
    form_data: s.QuickMovieFormData,
    lang: s.Language = s.Language.UK,
    current_user: m.User = Depends(get_owner),
    db: Session = Depends(get_db),
):
    """For quick and temporary adding of new movies in a JSON file.
    Then these data will be used to fully add the movie to the database."""

    if db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.key)):
        message = get_error_message(lang, "Фільм вже існує", "Movie already exists")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)

    try:
        movies = get_movies_data_from_file()

        movies_to_file = [form_data]

        if movies:
            keys = [movie.key for movie in movies]

            if form_data.key in keys:
                message = get_error_message(lang, "Фільм вже існує", "Movie already exists")
                log(log.ERROR, "Movie [%s] already exists", form_data.key)
                raise Exception(message)

            # Add new movie to existing movies
            movies_to_file += movies

        file_path = get_quick_movie_file_path()

        with open(file_path, "w") as file:
            json.dump(s.QuickMovieJSON(movies=movies_to_file).model_dump(mode="json"), file, indent=4)

        log(log.INFO, "Movie [%s] successfully added by [%s]", form_data.key, current_user.email)

    except Exception as e:
        log(log.ERROR, "Error adding movie to JSON [%s]: %s", form_data.key, e)
        error_message = get_error_message(lang, "Помилка додавання фільму до JSON", "Error adding movie to JSON")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{error_message} - {e}")


@movie_router.get(
    "/random/",
    status_code=status.HTTP_200_OK,
    response_model=s.MovieCarouselList,
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Movies not found"},
    },
)
def get_random_list(
    lang: s.Language = s.Language.UK,
    db: Session = Depends(get_db),
):
    """Get 10 random movies (for carousel)"""

    # Get the total number of movies
    total_movies = db.scalar(sa.select(sa.func.count()).select_from(m.Movie))

    if not total_movies:
        log(log.ERROR, "Movies not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movies not found")

    count = 10

    # Generate a random offset
    random_offset = randint(0, max(0, total_movies - count))

    # Select 10 random movies using the random offset
    movies_db = (
        db.scalars(
            sa.select(m.Movie)
            .options(
                selectinload(m.Movie.translations),
                selectinload(m.Movie.genres).selectinload(m.Genre.translations),
                selectinload(m.Movie.actors).selectinload(m.Actor.translations),
                selectinload(m.Movie.directors).selectinload(m.Director.translations),
            )
            .offset(random_offset)
            .limit(count)
        )
        .unique()
        .all()
    )

    def get_genre_matches(movie_id: int):
        return {(mg.genre_id): mg.percentage_match for mg in db.query(m.movie_genres).filter_by(movie_id=movie_id)}

    return s.MovieCarouselList(
        movies=[
            s.MovieCarousel(
                key=movie.key,
                title=movie.get_title(lang),
                description=movie.get_description(lang),
                poster=movie.poster,
                release_date=movie.release_date if movie.release_date else datetime.now(),
                duration=movie.formatted_duration(lang.value),
                location=movie.get_location(lang),
                genres=[
                    s.GenreItemFieldEditIn(
                        key=genre.key,
                        name=genre.get_name(lang),
                        percentage_match=get_genre_matches(movie.id).get(genre.id, 0.0),
                    )
                    for genre in sorted(
                        movie.genres, key=lambda g: get_genre_matches(movie.id).get(g.id, 0.0), reverse=True
                    )
                ],
                actors=[
                    s.PersonWithAvatar(
                        key=actor.key,
                        full_name=actor.full_name(lang),
                        avatar_url=actor.avatar,
                    )
                    for actor in movie.actors
                ],
                directors=[
                    s.PersonWithAvatar(
                        key=director.key,
                        full_name=director.full_name(lang),
                        avatar_url=director.avatar if director.avatar else "",
                    )
                    for director in movie.directors
                ],
            )
            for movie in movies_db
        ]
    )


@movie_router.get(
    "/similar/",
    status_code=status.HTTP_200_OK,
    response_model=s.SimilarMovieOutList,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Movies not found"}},
)
def get_similar_movies(
    movie_key: str,
    lang: s.Language = s.Language.UK,
    db: Session = Depends(get_db),
):
    """Get similar movies for the given movie, ordered by pre-computed similarity score."""
    from app.services.similarity_config import DEFAULT_SIMILARITY_CONFIG

    movie = db.scalar(sa.select(m.Movie).options(selectinload(m.Movie.translations)).where(m.Movie.key == movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    ranked = get_ranked_similar_movies(db, movie.id, DEFAULT_SIMILARITY_CONFIG.default_similar_count)

    return s.SimilarMovieOutList(
        similar_movies=[
            s.SimilarMovieOut(
                key=sim.key,
                title=sim.get_title(lang),
                poster=sim.poster,
                similarity_score=round(score, 2),
            )
            for sim, score in ranked
        ],
    )


@movie_router.post(
    "/recalculate-similarities/",
    status_code=status.HTTP_200_OK,
    response_model=s.RecalculateSimilaritiesOut,
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "Admin access required"},
        status.HTTP_404_NOT_FOUND: {"description": "Source movie not found"},
    },
)
def recalculate_similarities(
    source_movie_key: str = Query(..., min_length=1),
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Recalculate all similarities and attribute resulting audit events to source_movie_key."""
    from app.commands.recalculate_filter_counts import recalculate_filter_counts
    from app.commands.calculate_similarities import calculate_similarities

    source_movie = db.scalar(
        sa.select(m.Movie).options(selectinload(m.Movie.translations)).where(m.Movie.key == source_movie_key)
    )
    if source_movie is None:
        log(log.ERROR, "Source movie [%s] not found", source_movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source movie not found")
    source_movie_snapshot = snapshot_movie_reference(source_movie)

    movie_ids = list(db.scalars(sa.select(m.Movie.id).where(m.Movie.is_deleted.is_(False))))
    old_snapshots = {movie_id: snapshot_similar_movies(db, movie_id) for movie_id in movie_ids}
    db.commit()  # end the read transaction so the snapshots below see the recalculated data

    recalculate_filter_counts()
    pairs_upserted, pairs_skipped = calculate_similarities()

    # The calculation runs in its own transaction, so audit rows are committed separately.
    for movie_id in movie_ids:
        record_similar_movies_change(
            db,
            movie_id,
            current_user,
            old_snapshots[movie_id],
            source_movie_snapshot,
        )
    db.commit()
    return s.RecalculateSimilaritiesOut(
        pairs_upserted=pairs_upserted,
        pairs_skipped=pairs_skipped,
    )


@movie_router.get(
    "/movies-to-add/",
    status_code=status.HTTP_200_OK,
    response_model=s.QuickMovieList,
)
def get_movies_to_add_list(
    admin_user: m.User = Depends(get_admin),
):
    """List of new movies to add"""

    quick_movies_out = []

    quick_movies = get_movies_data_from_file()

    if quick_movies:
        for quick_movie in quick_movies:
            quick_movies_out.append(
                s.QuickMovie(
                    key=quick_movie.key,
                    title_en=quick_movie.title_en,
                    rating=quick_movie.rating,
                )
            )

    return s.QuickMovieList(quick_movies=quick_movies_out)


@movie_router.get(
    "/genres-subgenres/",
    status_code=status.HTTP_200_OK,
    response_model=s.GenresSubgenresOut,
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Genres not found"},
        status.HTTP_200_OK: {"description": "Genres and subgenres successfully retrieved"},
    },
)
def get_genres_subgenres(
    lang: s.Language = s.Language.UK,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Get all genres and related subgenres for the movie page (for edit)"""

    genres = db.scalars(
        sa.select(m.Genre)
        .options(
            selectinload(m.Genre.translations), selectinload(m.Genre.subgenres).selectinload(m.Subgenre.translations)
        )
        .order_by(m.Genre.movie_count.desc())
    ).all()

    if not genres:
        log(log.ERROR, "Genres [%s] not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Genres not found")

    return s.GenresSubgenresOut(
        genres=[
            s.GenreOut(
                key=genre.key,
                name=genre.get_name(lang),
                description=genre.get_description(lang),
                movie_count=genre.movie_count,
                subgenres=sorted(
                    [
                        s.SubgenreOut(
                            key=subgenre.key,
                            name=subgenre.get_name(lang),
                            description=subgenre.get_description(lang),
                            parent_genre_key=subgenre.genre.key,
                            movie_count=subgenre.movie_count,
                        )
                        for subgenre in genre.subgenres
                    ],
                    key=lambda x: x.movie_count if x.movie_count is not None else 0,
                ),
            )
            for genre in genres
        ],
    )


@movie_router.put(
    "/genres-subgenres/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating genres"},
        status.HTTP_204_NO_CONTENT: {"description": "Genres successfully updated"},
    },
)
def edit_genres_subgenres(
    movie_key: str,
    form_data: s.GenreItemFieldEditFormIn,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit genres of a movie"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    items_keys = [item.key for item in form_data.genres]
    genres = db.scalars(sa.select(m.Genre).where(m.Genre.key.in_(items_keys))).all()

    if not genres:
        log(log.ERROR, "Genres [%s] not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Genres not found")

    items_keys = [item.key for item in form_data.subgenres]
    # Subenres can be empty, so we don't raise an error if not found
    subgenres = db.scalars(sa.select(m.Subgenre).where(m.Subgenre.key.in_(items_keys))).all()

    try:
        old_snapshot = snapshot_movie_genres(db, movie.id)

        # Clear existing old genres and subgenres
        movie.genres.clear()
        movie.subgenres.clear()
        # Extend with new genres and subgenres
        movie.genres.extend(genres)
        movie.subgenres.extend(subgenres)
        db.flush()

        for item in form_data.genres:
            genre = db.scalar(sa.select(m.Genre).where(m.Genre.key == item.key))
            if not genre:
                log(log.ERROR, "Genre [%s] not found", item.key)
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Genre not found")
            movie_genre = (
                m.movie_genres.update()
                .values({"percentage_match": item.percentage_match})
                .where(
                    m.movie_genres.c.movie_id == movie.id,
                    m.movie_genres.c.genre_id == genre.id,
                )
            )
            db.execute(movie_genre)

        if subgenres:
            for item in form_data.subgenres:
                subgenre = db.scalar(sa.select(m.Subgenre).where(m.Subgenre.key == item.key))
                if not subgenre:
                    log(log.ERROR, "Subgenre [%s] not found", item.key)
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subgenre not found")
                movie_subgenre = (
                    m.movie_subgenres.update()
                    .values({"percentage_match": item.percentage_match})
                    .where(
                        m.movie_subgenres.c.movie_id == movie.id,
                        m.movie_subgenres.c.subgenre_id == subgenre.id,
                    )
                )
                db.execute(movie_subgenre)

        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_GENRES_UPDATED,
            user=current_user,
            old=old_snapshot,
            new=snapshot_movie_genres(db, movie.id),
        )
        db.commit()

        log(log.INFO, "Genre [%s] successfully updated", movie_key)
    except Exception as e:
        log(log.ERROR, "Error updating genre [%s]: %s", movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating genre")


@movie_router.put(
    "/specifications/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Specification already exists"},
        status.HTTP_201_CREATED: {"description": "Specification successfully created"},
    },
)
def edit_specifications(
    form_data: s.FilterFormIn,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie specifications"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=404, detail="Movie not found")

    items_keys = [item.key for item in form_data.items]
    specifications = db.scalars(sa.select(m.Specification).where(m.Specification.key.in_(items_keys))).all()

    if not specifications:
        log(log.ERROR, "Specification [%s] not found")
        raise HTTPException(status_code=404, detail="Specification not found")

    try:
        old_snapshot = snapshot_movie_filter(db, movie.id, m.Specification, m.movie_specifications, "specification_id")

        movie.specifications.clear()
        movie.specifications.extend(specifications)
        db.flush()

        for item in form_data.items:
            specification = db.scalar(sa.select(m.Specification).where(m.Specification.key == item.key))
            if not specification:
                log(log.ERROR, "Specification [%s] not found", item.key)
                raise HTTPException(status_code=404, detail="Specification not found")
            movie_specification = (
                m.movie_specifications.update()
                .values({"percentage_match": item.percentage_match})
                .where(
                    m.movie_specifications.c.movie_id == movie.id,
                    m.movie_specifications.c.specification_id == specification.id,
                )
            )
            db.execute(movie_specification)
        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_SPECIFICATIONS_UPDATED,
            user=current_user,
            old={"specifications": old_snapshot},
            new={
                "specifications": snapshot_movie_filter(
                    db, movie.id, m.Specification, m.movie_specifications, "specification_id"
                )
            },
        )
        db.commit()

        log(log.INFO, "Specification [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        log(log.ERROR, "Error updating specification [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating specification")


@movie_router.put(
    "/keywords/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Keywords already exists"},
        status.HTTP_201_CREATED: {"description": "Keywords successfully created"},
    },
)
def edit_Keywords(
    form_data: s.FilterFormIn,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie keywords"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=404, detail="Movie not found")

    items_keys = [item.key for item in form_data.items]
    keywords = db.scalars(sa.select(m.Keyword).where(m.Keyword.key.in_(items_keys))).all()

    if not keywords:
        log(log.ERROR, "Keywords [%s] not found")
        raise HTTPException(status_code=404, detail="Keywords not found")

    try:
        old_snapshot = snapshot_movie_filter(db, movie.id, m.Keyword, m.movie_keywords, "keyword_id")

        movie.keywords.clear()
        movie.keywords.extend(keywords)
        db.flush()

        for item in form_data.items:
            keyword = db.scalar(sa.select(m.Keyword).where(m.Keyword.key == item.key))
            if not keyword:
                log(log.ERROR, "Keyword [%s] not found", item.key)
                raise HTTPException(status_code=404, detail="Keyword not found")
            movie_keyword = (
                m.movie_keywords.update()
                .values({"percentage_match": item.percentage_match})
                .where(
                    m.movie_keywords.c.movie_id == movie.id,
                    m.movie_keywords.c.keyword_id == keyword.id,
                )
            )
            db.execute(movie_keyword)
        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_KEYWORDS_UPDATED,
            user=current_user,
            old={"keywords": old_snapshot},
            new={"keywords": snapshot_movie_filter(db, movie.id, m.Keyword, m.movie_keywords, "keyword_id")},
        )
        db.commit()

        log(log.INFO, "Keywords [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        log(log.ERROR, "Error updating keyword [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating keyword")


@movie_router.put(
    "/action-times/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Action Times already exists"},
        status.HTTP_201_CREATED: {"description": "Action Times successfully created"},
    },
)
def edit_action_times(
    form_data: s.FilterFormIn,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie action times"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=404, detail="Movie not found")

    items_keys = [item.key for item in form_data.items]
    action_times = db.scalars(sa.select(m.ActionTime).where(m.ActionTime.key.in_(items_keys))).all()

    if not action_times:
        log(log.ERROR, "Action Times [%s] not found")
        raise HTTPException(status_code=404, detail="Action Times not found")

    try:
        old_snapshot = snapshot_movie_filter(db, movie.id, m.ActionTime, m.movie_action_times, "action_time_id")

        movie.action_times.clear()
        movie.action_times.extend(action_times)
        db.flush()

        for item in form_data.items:
            action_time = db.scalar(sa.select(m.ActionTime).where(m.ActionTime.key == item.key))
            if not action_time:
                log(log.ERROR, "Action Time [%s] not found", item.key)
                raise HTTPException(status_code=404, detail="Action Time not found")
            movie_action_time = (
                m.movie_action_times.update()
                .values({"percentage_match": item.percentage_match})
                .where(
                    m.movie_action_times.c.movie_id == movie.id,
                    m.movie_action_times.c.action_time_id == action_time.id,
                )
            )
            db.execute(movie_action_time)
        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_ACTION_TIMES_UPDATED,
            user=current_user,
            old={"action_times": old_snapshot},
            new={
                "action_times": snapshot_movie_filter(
                    db, movie.id, m.ActionTime, m.movie_action_times, "action_time_id"
                )
            },
        )
        db.commit()

        log(log.INFO, "Action Times [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        log(log.ERROR, "Error updating action time [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating action time")


@movie_router.get(
    "/description/{movie_key}",
    status_code=status.HTTP_200_OK,
    response_model=s.MovieDescriptionOut,
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Movie not found"},
    },
)
def get_movie_description(
    movie_key: str,
    current_user: m.User | None = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get movie description in English and Ukrainian for the given movie key."""

    movie = db.scalar(sa.select(m.Movie).options(selectinload(m.Movie.translations)).where(m.Movie.key == movie_key))
    if not movie:
        log(log.ERROR, "Movie [%s] not found", movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    return s.MovieDescriptionOut(
        description_en=movie.get_description(s.Language.EN),
        description_uk=movie.get_description(s.Language.UK),
    )


@movie_router.put(
    "/description/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Action Times already exists"},
        status.HTTP_201_CREATED: {"description": "Action Times successfully created"},
    },
)
def edit_description(
    form_data: s.MovieEditDescription,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie description"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=404, detail="Movie not found")

    try:
        existing = {t.language: t for t in movie.translations}

        if s.Language.EN.value not in existing or s.Language.UK.value not in existing:
            log(log.ERROR, "Movie translation [%s] not found", form_data.movie_key)
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie translation not found")

        new = {
            s.Language.EN.value: form_data.description_en,
            s.Language.UK.value: form_data.description_uk,
        }
        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_DESCRIPTION_UPDATED,
            user=current_user,
            old={lang: t.description for lang, t in existing.items()},
            new=new,
        )

        for lang, description in new.items():
            existing[lang].description = description

        # single commit: description update and audit record are atomic
        db.commit()

        log(log.INFO, "Descriptions [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        log(log.ERROR, "Error updating description [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating description")


@movie_router.put(
    "/title/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating title"},
        status.HTTP_404_NOT_FOUND: {"description": "Movie or translation not found"},
    },
)
def edit_title(
    form_data: s.MovieEditTitle,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie title in English and Ukrainian."""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))
    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    existing = {translation.language: translation for translation in movie.translations}
    if s.Language.EN.value not in existing or s.Language.UK.value not in existing:
        log(log.ERROR, "Movie translation [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie translation not found")

    new = {
        s.Language.EN.value: form_data.title_en,
        s.Language.UK.value: form_data.title_uk,
    }
    try:
        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_TITLE_UPDATED,
            user=current_user,
            old={lang: translation.title for lang, translation in existing.items()},
            new=new,
        )
        for lang, title in new.items():
            existing[lang].title = title
        db.commit()
        log(log.INFO, "Titles [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        db.rollback()
        log(log.ERROR, "Error updating title [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating title") from e


@movie_router.get(
    "/actors/",
    status_code=status.HTTP_200_OK,
    response_model=s.MovieGetActors,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Actors not found"}},
)
def get_movie_actors(
    lang: s.Language = s.Language.UK,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Get all actors (same data as in pre-create)"""

    actors_out, _, characters_out = get_people_filters(db, lang)

    return s.MovieGetActors(
        actors=actors_out,
        characters=characters_out,
    )


@movie_router.put(
    "/actors/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating actors"},
        status.HTTP_404_NOT_FOUND: {"description": "Movie not found"},
    },
)
def edit_actors(
    form_data: s.MovieEditActors,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie actors and their characters"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    if not form_data.actors:
        log(log.ERROR, "No actors provided for movie [%s]", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No actors provided")

    try:
        old_actors = snapshot_movie_actors(db, movie.id)

        # Remove existing actor-character relations for this movie
        db.execute(sa.delete(m.MovieActorCharacter).where(m.MovieActorCharacter.movie_id == movie.id))
        # Clear the actors many-to-many association
        movie.actors.clear()
        db.flush()

        # Re-add actors and characters using the existing helper
        add_new_characters(movie.id, db, form_data.actors)

        # Re-populate the movie.actors many-to-many association so that
        # actor-based searches (which query the movie_actors junction table) work.
        actor_keys = [a.key for a in form_data.actors]
        new_actors = db.scalars(sa.select(m.Actor).where(m.Actor.key.in_(actor_keys))).all()
        movie.actors.extend(new_actors)
        db.flush()

        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_ACTORS_UPDATED,
            user=current_user,
            old={"actors": old_actors},
            new={"actors": snapshot_movie_actors(db, movie.id)},
        )

        db.commit()
        log(log.INFO, "Actors for movie [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        db.rollback()
        log(log.ERROR, "Error updating actors for movie [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Error updating actors - {e}")


@movie_router.get(
    "/directors/",
    status_code=status.HTTP_200_OK,
    response_model=s.MovieGetDirectors,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Directors not found"}},
)
def get_movie_directors(
    lang: s.Language = s.Language.UK,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Get all directors (same data as in pre-create)"""

    _, directors_out, _ = get_people_filters(db, lang)

    return s.MovieGetDirectors(directors=directors_out)


@movie_router.put(
    "/directors/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating directors"},
        status.HTTP_404_NOT_FOUND: {"description": "Movie not found"},
    },
)
def edit_directors(
    form_data: s.MovieEditDirectors,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie directors and their characters"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    if not form_data.directors:
        log(log.ERROR, "No directors provided for movie [%s]", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No directors provided")

    try:
        old_directors = snapshot_movie_directors(movie)

        movie.directors.clear()
        db.flush()

        # Re-add directors using the existing helper
        directors = db.scalars(sa.select(m.Director).where(m.Director.key.in_(form_data.directors))).all()
        movie.directors.extend(directors)

        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_DIRECTORS_UPDATED,
            user=current_user,
            old={"directors": old_directors},
            new={"directors": snapshot_movie_directors(movie)},
        )

        db.commit()
        log(log.INFO, "Directors for movie [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        db.rollback()
        log(log.ERROR, "Error updating directors for movie [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Error updating directors - {e}")


@movie_router.put(
    "/box-office/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating box office"},
        status.HTTP_201_CREATED: {"description": "Box office successfully updated"},
    },
)
def edit_box_office(
    form_data: s.MovieBoxOfficeIn,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie Box office"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=404, detail="Movie not found")

    try:
        new = {
            "budget": form_data.budget,
            "domestic_gross": form_data.domestic_gross,
            "worldwide_gross": form_data.worldwide_gross,
        }
        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_BOX_OFFICE_UPDATED,
            user=current_user,
            old={key: getattr(movie, key) for key in new},
            new=new,
        )

        for key, value in new.items():
            setattr(movie, key, value)
        db.commit()

        log(log.INFO, "Box office [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        log(log.ERROR, "Error updating Box office [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating Box office")


@movie_router.put(
    "/details/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating movie details"},
        status.HTTP_404_NOT_FOUND: {"description": "Movie or translation not found"},
    },
)
def edit_movie_details(
    form_data: s.MovieEditDetails,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit movie release date, duration, and locations."""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == form_data.movie_key))
    if not movie:
        log(log.ERROR, "Movie [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    existing = {translation.language: translation for translation in movie.translations}
    if s.Language.EN.value not in existing or s.Language.UK.value not in existing:
        log(log.ERROR, "Movie translation [%s] not found", form_data.movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie translation not found")

    new = {
        "release_date": form_data.release_date.isoformat(),
        "duration": form_data.duration,
        s.Language.EN.value: {"location": form_data.location_en},
        s.Language.UK.value: {"location": form_data.location_uk},
    }
    old = {
        "release_date": movie.release_date.isoformat() if movie.release_date else None,
        "duration": movie.duration,
        s.Language.EN.value: {"location": existing[s.Language.EN.value].location},
        s.Language.UK.value: {"location": existing[s.Language.UK.value].location},
    }
    try:
        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_DETAILS_UPDATED,
            user=current_user,
            old=old,
            new=new,
        )
        movie.release_date = form_data.release_date
        movie.duration = form_data.duration
        existing[s.Language.EN.value].location = form_data.location_en
        existing[s.Language.UK.value].location = form_data.location_uk
        db.commit()
        log(log.INFO, "Movie details [%s] successfully updated", form_data.movie_key)
    except Exception as e:
        db.rollback()
        log(log.ERROR, "Error updating movie details [%s]: %s", form_data.movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating movie details") from e


@movie_router.put(
    "/poster/{movie_key}",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating poster"},
        status.HTTP_404_NOT_FOUND: {"description": "Movie not found"},
    },
)
def change_movie_poster(
    movie_key: str,
    file: UploadFile = File(...),
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Replace the movie poster (S3 in production, local uploads otherwise)"""

    movie = db.scalar(sa.select(m.Movie).where(m.Movie.key == movie_key))

    if not movie:
        log(log.ERROR, "Movie [%s] not found", movie_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movie not found")

    old_poster = movie.poster

    try:
        content = file.file.read()
        file.file.seek(0)
        new_image = get_image_metadata(content)
    except Exception as e:
        log(log.ERROR, "Invalid poster image for movie [%s]: %s", movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid image file")

    old_image = get_poster_metadata(old_poster, UPLOAD_DIRECTORY)

    try:
        movie.poster_colors = movie_colors.from_upload(file.file)
        # Unique name per version, so Next.js image cache is not reused
        file.filename = get_versioned_poster_filename(old_poster, file.filename)
        if CFG.ENV == "production":
            file_name = f"{movie.id}_{file.filename}"
            add_image_to_s3_bucket(file, "posters", file_name)
            movie.poster = file_name
        else:
            add_poster_to_new_movie(movie, file, UPLOAD_DIRECTORY)

        record_audit(
            db,
            entity_type=MOVIE_ENTITY,
            entity_id=movie.id,
            event_type=MOVIE_POSTER_UPDATED,
            user=current_user,
            old={"poster": old_poster, **old_image},
            new={"poster": movie.poster, **new_image},
            allow_same=True,
        )
        db.commit()
    except Exception as e:
        db.rollback()
        log(log.ERROR, "Error updating poster for movie [%s]: %s", movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating poster")

    if CFG.ENV == "production" and old_poster and old_poster != movie.poster:
        try:
            delete_image_from_s3_bucket("posters", old_poster)
        except Exception:
            log(log.WARNING, "Old poster [%s] was not removed from S3", old_poster)

    log(log.INFO, "Poster for movie [%s] successfully updated", movie_key)
    return {"poster": movie.poster}


@movie_router.get(
    "/standalone/",
    status_code=status.HTTP_200_OK,
    response_model=s.MovieStandaloneList,
)
def get_standalone_movies_list(
    lang: s.Language = s.Language.UK,
    current_user: m.User = Depends(get_owner),
    db: Session = Depends(get_db),
):
    """Get a list of standalone movies (`relation_type == None`)"""

    return get_standalone_movies_data(db, lang=lang)


@movie_router.put(
    "/collection/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Error updating collection"},
        status.HTTP_404_NOT_FOUND: {"description": "Movie not found"},
    },
)
def edit_collection(
    form_data: s.MovieEditCollection,
    current_user: m.User = Depends(get_admin),
    db: Session = Depends(get_db),
):
    """Edit related movies of a base movie. The list replaces the collection members (the base itself is never changed)"""

    try:
        base_id = db.scalar(sa.select(m.Movie.id).where(m.Movie.key == form_data.base_movie_key))
        old_collection = snapshot_movie_collection(db, base_id) if base_id else []
        update_collection(db, form_data)
        if base_id:
            record_audit(
                db,
                entity_type=MOVIE_ENTITY,
                entity_id=base_id,
                event_type=MOVIE_COLLECTION_UPDATED,
                user=current_user,
                old={"collection": old_collection},
                new={"collection": snapshot_movie_collection(db, base_id)},
                # Full old/new lists are needed (not only the changed items)
                trim_lists=False,
            )
        db.commit()
        log(log.INFO, "Collection of [%s] successfully updated", form_data.base_movie_key)
    except CollectionError as e:
        db.rollback()
        log(log.ERROR, "Error updating collection [%s]: %s", form_data.base_movie_key, e.message)
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except Exception as e:
        db.rollback()
        log(log.ERROR, "Error updating collection [%s]: %s", form_data.base_movie_key, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Error updating collection - {e}")


# Movie Tournament here


@movie_router.post(
    "/tournament/",
    status_code=status.HTTP_200_OK,
    response_model=s.MovieTournamentOut,
    responses={status.HTTP_400_BAD_REQUEST: {"description": "Not enough matching movies"}},
)
def generate_movie_tournament(
    settings: s.MovieTournamentIn,
    lang: s.Language = s.Language.UK,
    current_user: m.User | None = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate an initial movie pool without persisting tournament state."""
    movies, total = get_tournament_pool(db, settings)
    if total < settings.size:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Not enough matching movies", "available_movies": total},
        )
    return s.MovieTournamentOut(movies=movies_details(movies, lang), total=total)


# TODO: remove later
# def collect_request_info(request: Request) -> dict:
#     return {
#         "ip_address": (request.client.host if request.client else None),
#         "user_agent": request.headers.get("user-agent"),
#         "accept_language": request.headers.get("accept-language"),
#         "referer": request.headers.get("referer"),
#         "origin": request.headers.get("origin"),
#     }


# TODO: remove later
# @movie_router.post(
#     "/user-info/",
#     status_code=status.HTTP_201_CREATED,
#     responses={status.HTTP_400_BAD_REQUEST: {"description": "Error saving user info"}},
# )
# def save_user_info(
#     form_data: s.MovieUserInfoIn,
#     request: Request,
#     current_user: m.User | None = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     """Store user info (JSON.stringify-ed string from the frontend) in the audit log"""

#     try:
#         db.add(
#             m.AuditLog(
#                 entity_type="user",
#                 entity_id=current_user.id if current_user else 0,
#                 event_type=MOVIE_USER_INFO,
#                 user_id=current_user.id if current_user else None,
#                 changes={
#                     "user_info": form_data.user_info if form_data.user_info else str(collect_request_info(request))
#                 },
#             )
#         )
#         db.commit()
#     except Exception as e:
#         db.rollback()
#         log(log.ERROR, "Error saving user info: %s", e)
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error saving user info")
