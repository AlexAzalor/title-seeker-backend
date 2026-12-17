"""Poster extraction and base-relative OKLCH lighting for title cards."""

import logging
import math
import re
from colorsys import rgb_to_hsv
from dataclasses import dataclass
from math import dist
from typing import BinaryIO, TypedDict

from PIL import Image


class PosterColors(TypedDict):
    original: dict[str, str]
    harmonized: dict[str, str]
    base_color: str
    algorithm_version: int


@dataclass(frozen=True)
class Settings:
    max_side: int = 220
    palette_size: int = 64
    min_saturation: float = 0.18
    min_brightness: float = 0.16
    max_neutral_brightness: float = 0.95
    min_share: float = 0.001
    min_distance: float = 0.14
    accent_brightness: float = 0.65


@dataclass(frozen=True)
class Swatch:
    hex_code: str
    share: float
    saturation: float
    brightness: float
    lab: tuple[float, float, float]


def oklab(r: int, g: int, b: int) -> tuple[float, float, float]:
    """Convert sRGB bytes to perceptual coordinates for distance comparisons, e.g. oklab(255, 0, 0)."""
    r1, g1, b1 = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in (r / 255, g / 255, b / 255))
    short = (0.088302 * r1 + 0.281719 * g1 + 0.629979 * b1) ** (1 / 3)
    medium = (0.211903 * r1 + 0.680700 * g1 + 0.107397 * b1) ** (1 / 3)
    long = (0.412221 * r1 + 0.536333 * g1 + 0.051446 * b1) ** (1 / 3)
    return (
        0.210454 * long + 0.793618 * medium - 0.004072 * short,
        1.977998 * long - 2.428592 * medium + 0.450594 * short,
        0.025904 * long + 0.782772 * medium - 0.808676 * short,
    )


def extract_palette(image: Image.Image, settings: Settings = Settings()) -> dict[str, str]:
    """Rank poster swatches by coverage, vibrancy and OKLab separation.

    For example, extract_palette(image)["accent"] returns a highlight such as
    "#EAC980". Sparse palettes may reuse colors instead of synthesizing hues.
    """
    sample = image.convert("RGB")
    sample.thumbnail((settings.max_side, settings.max_side))
    indexed = sample.quantize(settings.palette_size)
    palette = indexed.getpalette()
    if not palette:
        raise ValueError("Empty palette")
    colors = []
    for index, count in enumerate(indexed.histogram()):
        if not count:
            continue
        r, g, b = palette[index * 3 : index * 3 + 3]
        _, sat, value = rgb_to_hsv(r / 255, g / 255, b / 255)
        colors.append(
            Swatch(f"#{r:02X}{g:02X}{b:02X}", count / (sample.width * sample.height), sat, value, oklab(r, g, b))
        )

    visible = [c for c in colors if c.share >= settings.min_share and c.brightness >= settings.min_brightness]
    chromatic = [c for c in visible if c.saturation >= settings.min_saturation]
    midtones = [c for c in visible if c.brightness <= settings.max_neutral_brightness]
    pool = chromatic or midtones or visible or colors
    primary = max(pool, key=lambda c: c.share**0.5 * (0.25 + c.saturation) * (0.35 + c.brightness))
    others = [c for c in pool if dist(c.lab, primary.lab) >= settings.min_distance]
    if not others:
        others = [c for c in (midtones or colors) if dist(c.lab, primary.lab) >= settings.min_distance] or pool
    highlights = [
        c
        for c in (visible or colors)
        if c.brightness >= settings.accent_brightness
        and c.saturation >= settings.min_saturation / 2
        and dist(c.lab, primary.lab) >= settings.min_distance / 2
    ]
    accent = max(highlights or others, key=lambda c: c.share**0.08 * (0.8 + c.saturation) * c.lab[0] ** 2)

    def separation(c: Swatch) -> float:
        return min(dist(c.lab, primary.lab), dist(c.lab, accent.lab))

    candidates = [c for c in pool if separation(c) >= settings.min_distance]
    secondary = max(candidates or midtones or colors, key=lambda c: separation(c) * c.share**0.3 * (0.5 + c.saturation))
    return {"primary": primary.hex_code, "secondary": secondary.hex_code, "accent": accent.hex_code}


def _oklch(color: str) -> tuple[float, float, float]:
    """Read #RRGGBB as OKLCH with hue in degrees, e.g. _oklch("#009DFF")."""
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("Expected a #RRGGBB swatch")
    r, g, b = bytes.fromhex(color[1:])
    lightness, a, axis_b = oklab(r, g, b)
    return lightness, math.hypot(a, axis_b), math.degrees(math.atan2(axis_b, a)) % 360


def _hex(lightness: float, chroma: float, hue: float) -> str:
    """Return displayable sRGB, reducing chroma to preserve hue near gamut limits.

    Example: _hex(0.64, 0.11, 225) produces a teal #RRGGBB swatch.
    """
    angle = math.radians(hue)
    # Inverse OKLab transform. Binary search only for colors outside sRGB.
    low, high = 0.0, chroma
    for _ in range(12):
        a, b = chroma * math.cos(angle), chroma * math.sin(angle)
        lms_l = (lightness + 0.39633778 * a + 0.21580376 * b) ** 3
        lms_m = (lightness - 0.10556135 * a - 0.06385417 * b) ** 3
        lms_s = (lightness - 0.08948418 * a - 1.29148555 * b) ** 3
        channels = (
            4.07674166 * lms_l - 3.30771159 * lms_m + 0.23096993 * lms_s,
            -1.268438 * lms_l + 2.6097574 * lms_m - 0.3413194 * lms_s,
            -0.00419609 * lms_l - 0.70341861 * lms_m + 1.7076147 * lms_s,
        )
        if min(channels) >= 0 and max(channels) <= 1:
            if chroma == high:
                break
            low = chroma
        else:
            high = chroma
        chroma = (low + high) / 2

    def encode(v: float) -> int:
        v = min(1.0, max(0.0, v))
        return round(255 * (12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055))

    return "#" + "".join(f"{encode(v):02X}" for v in channels)


def _angle(start: float, end: float) -> float:
    """Shortest signed hue change, e.g. _angle(350, 10) == 20."""
    return (end - start + 180) % 360 - 180


def _clamp(value: float, low: float = 0, high: float = 1) -> float:
    return min(high, max(low, value))


@dataclass(frozen=True)
class PosterColorService:
    """Configure a card family by its rim color, e.g. PosterColorService("#009DFF").

    Reprocess saved originals when the algorithm version or base color changes.
    """

    base_color: str
    algorithm_version: int = 1

    def harmonize(self, palette: dict[str, str]) -> PosterColors:
        """Build the stored record from three hex swatches, e.g. service.harmonize(extract_palette(image)).

        Neutral posters borrow the base hue. Dark colors close to the rim gain a
        deeper tint and a coordinated highlight. Balanced colors pass through.
        """
        _, base_chroma, base = _oklch(self.base_color)
        if base_chroma < 0.02:
            raise ValueError("The card base color needs a distinct hue")
        original = {key: palette[key] for key in ("primary", "secondary", "accent")}
        light, chroma, hue = _oklch(original["primary"])
        shade_l, shade_c, shade_h = _oklch(original["secondary"])
        accent_l, accent_c, accent_h = _oklch(original["accent"])

        neutral = _clamp((0.08 - chroma) / 0.06)
        hue += _angle(hue, base) * neutral
        darkness = _clamp((0.62 - light) / 0.26)
        # Rotate the reference algorithm's 245°/225°/250° anchors with the base.
        proximity = _clamp(1 - abs(_angle(hue, base - 20)) / 55)
        correction = max(neutral, darkness * proximity)
        result = original.copy()
        if not (0.62 <= light <= 0.86 and 0.09 <= chroma <= 0.2):
            result["primary"] = _hex(_clamp(light, 0.64, 0.86), _clamp(chroma, 0.11, 0.2), hue)
        if shade_l > 0.4 or shade_c > 0.12 or correction:
            if shade_c < 0.02:
                shade_h = hue
            result["secondary"] = _hex(
                min(shade_l, 0.36), _clamp(shade_c, 0.04, 0.09), shade_h + _angle(shade_h, base + 5) * correction
            )
        if accent_l < 0.8 or accent_c > 0.14 or correction:
            if accent_c < 0.02:
                accent_h = hue
            result["accent"] = _hex(
                _clamp(accent_l, 0.85 + correction * 0.04, 0.97),
                _clamp(accent_c, 0.06, 0.12),
                accent_h + _angle(accent_h, hue) * correction,
            )
        return PosterColors(
            original=original, harmonized=result, base_color=self.base_color, algorithm_version=self.algorithm_version
        )

    def from_upload(self, stream: BinaryIO) -> PosterColors | None:
        """Extract once before storage, e.g. movie_colors.from_upload(file.file).

        Rewind for S3/local storage. Missing colors must not block a valid upload
        or carry over the old poster's palette.
        """
        try:
            stream.seek(0)
            with Image.open(stream) as image:
                return self.harmonize(extract_palette(image))
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            logging.getLogger(__name__).warning("Unable to extract poster colors", exc_info=True)
            return None
        finally:
            stream.seek(0)


# Movie cards use plasma blue. Other media instantiate their own service.
# Frontend also uses this color - DO NOT CHANGE
movie_colors = PosterColorService(base_color="#009DFF")
