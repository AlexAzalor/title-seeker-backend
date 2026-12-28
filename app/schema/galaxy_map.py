from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Percentage = Annotated[float, Field(ge=0, le=100)]
Rating = Annotated[float, Field(ge=0, le=10)]
Minutes = Annotated[int, Field(ge=1)]


class GalaxyMapFilter(BaseModel):
    kind: Literal["genre", "subgenre", "specification", "keyword", "action_time", "visual_profile"]
    key: Key
    minimum: Percentage = 0
    maximum: Percentage = 100
    excluded: bool = False

    @property
    def column(self) -> str:
        return f"{self.kind}:{self.key}"


class GalaxyMapIn(BaseModel):
    filters: list[GalaxyMapFilter] = Field(default_factory=list)
    rating: tuple[Rating, Rating] | None = None
    duration: tuple[Minutes, Minutes] | None = None

    @model_validator(mode="after")
    def validate_filters(self) -> Self:
        """Count a characteristic once and reject ambiguous ranges.

        Example: two identical genre selections produce one coverage column.
        """
        columns: dict[str, GalaxyMapFilter] = {}
        for item in self.filters:
            if item.minimum > item.maximum or columns.setdefault(item.column, item) != item:
                raise ValueError("Invalid or conflicting filter ranges")
        self.filters = list(columns.values())
        for bounds in (self.rating, self.duration):
            if bounds and bounds[0] >= bounds[1]:
                raise ValueError("Expected an increasing range")
        return self


class GalaxyMapExploreIn(GalaxyMapIn):
    focus_key: Key


class GalaxyMapNode(BaseModel):
    key: str
    title: str
    year: int | None
    duration: int
    poster: str | None
    average_rating: float | None
    visual_average: float | None
    matches: dict[str, float]
    outside_range: dict[str, float] = Field(default_factory=dict)
    coverage: int
    filter_match: float | None
    score: float
    core: bool = False


class GalaxyMapEdge(BaseModel):
    source: str
    target: str
    similarity: float


class GalaxyMapOut(BaseModel):
    nodes: list[GalaxyMapNode]
    edges: list[GalaxyMapEdge]
