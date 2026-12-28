from dataclasses import dataclass

from app.services.similarity_config import DEFAULT_SIMILARITY_CONFIG, SimilarityConfig


@dataclass(frozen=True)
class GalaxyMapConfig:
    """Weights, normalization and work per batch, never a limit on returned films.

    Example: GalaxyMapConfig(overview_neighbors=3, overview_threshold=75).
    """

    filter_weight: float = 0.90
    rating_weight: float = 0.07
    visual_weight: float = 0.03
    selected_weights: tuple[float, ...] = (0.30, 0.50, 0.65, 0.75)
    rating_max: float = 10
    aspects: int = 6
    aspect_min: int = 1
    aspect_max: int = 5
    global_config: SimilarityConfig = DEFAULT_SIMILARITY_CONFIG
    overview_neighbors: int = 2
    overview_threshold: float = 65
    batch_size: int = 2000


CONFIG = GalaxyMapConfig()
