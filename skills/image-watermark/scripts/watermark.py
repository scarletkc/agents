#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=11.0"]
# ///
"""Add a text or logo watermark to images without degrading the rest of the picture.

The image keeps its size, format, color mode and metadata (ICC profile, EXIF,
XMP, DPI, PNG text). PNG, WebP and BMP output is lossless, so every pixel
outside the watermark stays identical. JPEG cannot be edited without
re-encoding; it is re-encoded with its own quantization tables, chroma
subsampling and progressive setting, straight from YCbCr. Every run decodes
its own output and reports how much changed outside the watermark.

Prints one JSON object per input. Exit status: 0 when every image succeeded,
1 when any failed, 2 for invalid arguments.
"""

from __future__ import annotations

import argparse
import bisect
import io
import json
import math
import os
import secrets
import struct
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import PIL
    from PIL import (
        Image,
        ImageChops,
        ImageColor,
        ImageDraw,
        ImageEnhance,
        ImageFilter,
        ImageFont,
        ImageOps,
        ImageStat,
        JpegImagePlugin,
        PngImagePlugin,
    )
except ImportError:
    sys.exit(
        "watermark.py needs Pillow 11.0 or newer. Run it with `uv run`, "
        "or install Pillow with `python -m pip install Pillow`."
    )

MIN_PILLOW = (11, 0)
if tuple(int(part) for part in PIL.__version__.split(".")[:2]) < MIN_PILLOW:
    sys.exit(f"watermark.py needs Pillow 11.0 or newer; found {PIL.__version__}.")

ANCHORS = (
    "top-left",
    "top",
    "top-right",
    "left",
    "center",
    "right",
    "bottom-left",
    "bottom",
    "bottom-right",
)
POSITIONS = ANCHORS + ("auto",)
# `auto` keeps the first corner whose busyness is close to the calmest one
# (within AUTO_TOLERANCE times, or AUTO_SLACK points on a 0-255 scale), so a
# batch stays in the same corner unless that corner really is busy.
AUTO_ORDER = ("bottom-right", "bottom-left", "top-right", "top-left")
AUTO_TOLERANCE = 1.15
AUTO_SLACK = 4.0
STYLES = ("shadow", "glass", "pill", "outline", "plain")
LOGO_SHAPES = ("original", "circle", "rounded")
FORMATS = ("keep", "png", "webp")
WEIGHT_NAMES = {
    "thin": 100,
    "extralight": 200,
    "light": 300,
    "regular": 400,
    "medium": 500,
    "semibold": 600,
    "bold": 700,
    "extrabold": 800,
    "black": 900,
}
STYLE_OPACITY = {"shadow": 0.92, "glass": 1.0, "pill": 1.0, "outline": 0.9, "plain": 0.65}
STYLE_SHADOW = {"shadow": 1.0, "glass": 0.6, "pill": 0.6, "outline": 0.0, "plain": 0.0}
LIGHT = (255, 255, 255)
DARK = (22, 22, 24)
# Mean luma (0-255) above which the background counts as light.
LIGHT_BACKGROUND = 168
LIGHT_GLASS = 150
SUPERSAMPLE = 4
MIN_FONT_PX = 12
PREVIEW_MAX_WIDTH = 1200
JPEG_MCU = 16

# Options a JSON config may set; output location and overwrite stay per run.
CONFIG_KEYS = (
    "text",
    "logo",
    "logo_shape",
    "logo_color",
    "position",
    "at",
    "margin",
    "size",
    "font",
    "weight",
    "style",
    "color",
    "opacity",
    "background",
    "radius",
    "padding",
    "shadow",
    "format",
)
DEFAULTS: dict[str, Any] = {
    "text": None,
    "logo": None,
    "logo_shape": "original",
    "logo_color": None,
    "position": "bottom-right",
    "at": None,
    "margin": "3%",
    "size": "3.2%",
    "font": None,
    "weight": "semibold",
    "style": "shadow",
    "color": "auto",
    "opacity": None,
    "background": "auto",
    "radius": 1.0,
    "padding": 0.5,
    "shadow": None,
    "format": "keep",
}

# Inter (SIL Open Font License 1.1) ships with the skill so Latin, Greek and
# Cyrillic text looks the same on every machine, including servers without
# fonts. It has no CJK glyphs; text it cannot cover falls back to the system
# families below, as (file name, weight) pairs. Weight None means a variable
# font, or a collection whose faces name their own weight; every face of a
# .ttc is considered. The first family that covers the whole text wins.
BUNDLED_FONT = Path(__file__).resolve().parent.parent / "assets" / "Inter.ttf"
FONT_FAMILIES: tuple[tuple[tuple[str, int | None], ...], ...] = (
    (("NotoSansSC-VF.ttf", None), ("NotoSansSC[wght].ttf", None)),
    (("msyhbd.ttc", 700), ("msyh.ttc", 400)),
    (("PingFang.ttc", None),),
    (("Hiragino Sans GB.ttc", None),),
    (("NotoSansCJK-Bold.ttc", 700), ("NotoSansCJK-Medium.ttc", 500), ("NotoSansCJK-Regular.ttc", 400), ("NotoSansCJKsc-Bold.otf", 700), ("NotoSansCJKsc-Regular.otf", 400)),
    (("wqy-microhei.ttc", 400), ("wqy-zenhei.ttc", 400)),
    (("YuGothB.ttc", 700), ("YuGothM.ttc", 500), ("YuGothR.ttc", 400)),
    (("malgunbd.ttf", 700), ("malgun.ttf", 400)),
    (("seguisym.ttf", 400),),
    (("Apple Symbols.ttf", 400),),
    (("DejaVuSans-Bold.ttf", 700), ("DejaVuSans.ttf", 400)),
)
STYLE_WEIGHTS = (
    ("extralight", 200),
    ("ultralight", 200),
    ("semibold", 600),
    ("demibold", 600),
    ("extrabold", 800),
    ("ultrabold", 800),
    ("thin", 100),
    ("light", 300),
    ("medium", 500),
    ("bold", 700),
    ("heavy", 800),
    ("black", 900),
)


class WatermarkError(Exception):
    """A problem with the input or options, reported to the caller as is."""


# ---------------------------------------------------------------------------
# Option parsing


@dataclass(frozen=True)
class Length:
    value: float
    percent: bool

    def resolve(self, reference: float) -> float:
        return self.value * reference / 100 if self.percent else self.value


def parse_length(text: str, name: str) -> Length:
    raw = str(text).strip().lower()
    percent = raw.endswith("%")
    number = raw[:-1] if percent else raw.removesuffix("px")
    try:
        value = float(number)
    except ValueError as exc:
        raise WatermarkError(f"{name}: expected pixels like 24 or 24px, or a percentage like 3%; got {text!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise WatermarkError(f"{name}: must be zero or more; got {text!r}")
    return Length(value, percent)


def parse_point(text: str) -> tuple[Length, Length]:
    parts = str(text).split(",")
    if len(parts) != 2:
        raise WatermarkError(f"--at: expected X,Y such as 50%,80% or 640,360; got {text!r}")
    return parse_length(parts[0], "--at"), parse_length(parts[1], "--at")


def parse_fraction(value: Any, name: str, low: float = 0.0, high: float = 1.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise WatermarkError(f"{name}: expected a number from {low:g} to {high:g}; got {value!r}") from exc
    if not low <= number <= high:
        raise WatermarkError(f"{name}: expected a number from {low:g} to {high:g}; got {value!r}")
    return number


def parse_color(value: str, name: str) -> tuple[int, int, int, int]:
    try:
        color = ImageColor.getrgb(str(value))
    except ValueError as exc:
        raise WatermarkError(f"{name}: unknown color {value!r}; use a name, #RRGGBB or #RRGGBBAA") from exc
    return color if len(color) == 4 else (*color, 255)


def parse_weight(value: Any) -> int:
    text = str(value).strip().lower().replace("-", "").replace(" ", "")
    if text in WEIGHT_NAMES:
        return WEIGHT_NAMES[text]
    try:
        weight = int(text)
    except ValueError as exc:
        raise WatermarkError(f"--weight: use {', '.join(WEIGHT_NAMES)} or a number from 100 to 900; got {value!r}") from exc
    if not 100 <= weight <= 900:
        raise WatermarkError(f"--weight: use a number from 100 to 900; got {value!r}")
    return weight


def choice(value: Any, allowed: tuple[str, ...], name: str) -> str:
    text = str(value).strip().lower()
    if text not in allowed:
        raise WatermarkError(f"{name}: choose one of {', '.join(allowed)}; got {value!r}")
    return text


@dataclass
class Settings:
    text: str | None
    logo: Path | None
    logo_shape: str
    logo_color: tuple[int, int, int, int] | str | None
    position: str
    at: tuple[Length, Length] | None
    margin: Length
    size: Length
    font: str | None
    weight: int
    style: str
    color: tuple[int, int, int, int] | str
    opacity: float
    background: tuple[int, int, int, int] | str
    radius: float
    padding: float
    shadow: float
    format: str


def load_config(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise WatermarkError(f"--config: cannot read {path}: {exc.strerror or exc}") from exc
    except json.JSONDecodeError as exc:
        raise WatermarkError(f"--config: {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise WatermarkError(f"--config: {path} must contain a JSON object")
    config: dict[str, Any] = {}
    for key, value in data.items():
        normalized = key.replace("-", "_")
        if normalized not in CONFIG_KEYS:
            allowed = ", ".join(name.replace("_", "-") for name in CONFIG_KEYS)
            raise WatermarkError(f"--config: unknown option {key!r}; allowed: {allowed}")
        config[normalized] = value
    # Relative paths in a config file are relative to the file itself.
    for key in ("logo", "font"):
        value = config.get(key)
        if isinstance(value, str) and value and not Path(value).is_absolute():
            candidate = (path.parent / value).resolve()
            if candidate.exists() or key == "logo":
                config[key] = str(candidate)
    return config


def build_settings(values: dict[str, Any]) -> Settings:
    text = values["text"]
    if text is not None:
        text = str(text).replace("\\n", "\n").strip("\n")
        if not text.strip():
            text = None
    logo = Path(values["logo"]).expanduser() if values["logo"] else None
    if text is None and logo is None:
        raise WatermarkError("nothing to draw: pass --text, --logo, or both")
    style = choice(values["style"], STYLES, "--style")
    logo_color = values["logo_color"]
    if logo_color is not None and str(logo_color).lower() != "auto":
        logo_color = parse_color(logo_color, "--logo-color")
    elif logo_color is not None:
        logo_color = "auto"
    color = values["color"]
    color = "auto" if str(color).lower() == "auto" else parse_color(color, "--color")
    background = values["background"]
    background = "auto" if str(background).lower() == "auto" else parse_color(background, "--background")
    opacity = values["opacity"]
    shadow = values["shadow"]
    return Settings(
        text=text,
        logo=logo,
        logo_shape=choice(values["logo_shape"], LOGO_SHAPES, "--logo-shape"),
        logo_color=logo_color,
        position=choice(values["position"], POSITIONS, "--position"),
        at=parse_point(values["at"]) if values["at"] else None,
        margin=parse_length(values["margin"], "--margin"),
        size=parse_length(values["size"], "--size"),
        font=str(values["font"]) if values["font"] else None,
        weight=parse_weight(values["weight"]),
        style=style,
        color=color,
        opacity=STYLE_OPACITY[style] if opacity is None else parse_fraction(opacity, "--opacity"),
        background=background,
        radius=parse_fraction(values["radius"], "--radius"),
        padding=parse_fraction(values["padding"], "--padding", 0.0, 3.0),
        shadow=STYLE_SHADOW[style] if shadow is None else parse_fraction(shadow, "--shadow"),
        format=choice(values["format"], FORMATS, "--format"),
    )


# ---------------------------------------------------------------------------
# Fonts


def _font_offset(data: bytes, index: int) -> int:
    if data[:4] != b"ttcf":
        if index:
            raise WatermarkError("font index given for a font that is not a collection")
        return 0
    count = struct.unpack_from(">I", data, 8)[0]
    if not 0 <= index < count:
        raise WatermarkError(f"font collection has {count} faces; index {index} is out of range")
    return struct.unpack_from(">I", data, 12 + 4 * index)[0]


def font_face_count(data: bytes) -> int:
    return struct.unpack_from(">I", data, 8)[0] if data[:4] == b"ttcf" else 1


def cmap_lookup(data: bytes, index: int = 0) -> Callable[[int], bool]:
    """Return a predicate telling whether the font face maps a code point to a glyph."""
    try:
        offset = _font_offset(data, index)
        num_tables = struct.unpack_from(">H", data, offset + 4)[0]
        cmap = None
        for i in range(num_tables):
            tag, _, table_offset, _ = struct.unpack_from(">4sIII", data, offset + 12 + 16 * i)
            if tag == b"cmap":
                cmap = table_offset
                break
        if cmap is None:
            raise WatermarkError("font has no character map")
        subtables: dict[tuple[int, int, int], int] = {}
        for i in range(struct.unpack_from(">H", data, cmap + 2)[0]):
            platform, encoding, sub_offset = struct.unpack_from(">HHI", data, cmap + 4 + 8 * i)
            fmt = struct.unpack_from(">H", data, cmap + sub_offset)[0]
            subtables.setdefault((platform, encoding, fmt), cmap + sub_offset)
        for (platform, encoding, fmt), start in subtables.items():
            if fmt == 12 and (platform == 0 or (platform, encoding) == (3, 10)):
                return _cmap_format12(data, start)
        for (platform, encoding, fmt), start in subtables.items():
            if fmt == 4 and (platform == 0 or (platform, encoding) == (3, 1)):
                return _cmap_format4(data, start)
    except struct.error as exc:
        raise WatermarkError("font file is truncated or not a TrueType/OpenType font") from exc
    raise WatermarkError("font has no Unicode character map")


def _cmap_format12(data: bytes, start: int) -> Callable[[int], bool]:
    groups = struct.unpack_from(">I", data, start + 12)[0]
    starts, ends, glyphs = [], [], []
    for i in range(groups):
        first, last, glyph = struct.unpack_from(">III", data, start + 16 + 12 * i)
        starts.append(first)
        ends.append(last)
        glyphs.append(glyph)

    def covers(code: int) -> bool:
        i = bisect.bisect_right(starts, code) - 1
        return i >= 0 and code <= ends[i] and glyphs[i] + code - starts[i] != 0

    return covers


def _cmap_format4(data: bytes, start: int) -> Callable[[int], bool]:
    segments = struct.unpack_from(">H", data, start + 6)[0] // 2
    ends = struct.unpack_from(f">{segments}H", data, start + 14)
    starts = struct.unpack_from(f">{segments}H", data, start + 16 + 2 * segments)
    deltas = struct.unpack_from(f">{segments}h", data, start + 16 + 4 * segments)
    range_base = start + 16 + 6 * segments
    ranges = struct.unpack_from(f">{segments}H", data, range_base)

    def covers(code: int) -> bool:
        if code > 0xFFFF:
            return False
        i = bisect.bisect_left(ends, code)
        if i >= segments or starts[i] > code:
            return False
        if ranges[i] == 0:
            return (code + deltas[i]) & 0xFFFF != 0
        address = range_base + 2 * i + ranges[i] + 2 * (code - starts[i])
        glyph = struct.unpack_from(">H", data, address)[0]
        return glyph != 0 and (glyph + deltas[i]) & 0xFFFF != 0

    return covers


def characters_to_check(text: str) -> list[str]:
    seen: list[str] = []
    for char in text:
        if char.isspace() or unicodedata.category(char) in ("Cc", "Cf"):
            continue
        if 0xFE00 <= ord(char) <= 0xFE0F or 0xE0100 <= ord(char) <= 0xE01EF:
            continue
        if char not in seen:
            seen.append(char)
    return seen


def has_han(text: str) -> bool:
    return any(0x3400 <= ord(c) <= 0x9FFF or 0x20000 <= ord(c) <= 0x3FFFF for c in text)


def style_weight(style: str) -> int:
    name = style.lower().replace(" ", "").replace("-", "")
    for key, weight in STYLE_WEIGHTS:
        if key in name:
            return weight
    return 400


def font_directories() -> list[Path]:
    home = Path.home()
    if sys.platform == "win32":
        windir = Path(os.environ.get("WINDIR", "C:/Windows"))
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
        return [windir / "Fonts", local / "Microsoft/Windows/Fonts"]
    if sys.platform == "darwin":
        return [
            Path("/System/Library/Fonts"),
            Path("/System/Library/Fonts/Supplemental"),
            Path("/Library/Fonts"),
            home / "Library/Fonts",
        ]
    return [
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        home / ".local/share/fonts",
        home / ".fonts",
    ]


_FONT_INDEX: dict[str, Path] | None = None


def font_index() -> dict[str, Path]:
    """Map lowercase font file names to paths under the system font directories."""
    global _FONT_INDEX
    if _FONT_INDEX is None:
        index: dict[str, Path] = {}
        for directory in font_directories():
            if not directory.is_dir():
                continue
            for root, _, files in os.walk(directory):
                for name in files:
                    if name.lower().endswith((".ttf", ".otf", ".ttc")):
                        index.setdefault(name.lower(), Path(root) / name)
        _FONT_INDEX = index
    return _FONT_INDEX


@dataclass
class FontChoice:
    font: ImageFont.FreeTypeFont
    label: str


def _load_face(source: Path | bytes, size: int, index: int) -> ImageFont.FreeTypeFont:
    if isinstance(source, bytes):
        return ImageFont.truetype(io.BytesIO(source), size, index=index)
    return ImageFont.truetype(str(source), size, index=index)


def _apply_weight(font: ImageFont.FreeTypeFont, weight: int, size: int) -> bool:
    """Set the weight (and optical size) axes of a variable font; False for static fonts."""
    try:
        axes = font.get_variation_axes()
    except OSError:
        return False
    values = []
    has_weight = False
    for axis in axes:
        name = axis["name"].decode() if isinstance(axis["name"], bytes) else str(axis["name"])
        key = name.lower().replace(" ", "")
        if key in ("weight", "wght"):
            values.append(min(max(weight, axis["minimum"]), axis["maximum"]))
            has_weight = True
        elif key in ("opticalsize", "opsz"):
            values.append(min(max(size * 0.75, axis["minimum"]), axis["maximum"]))
        else:
            values.append(axis["default"])
    if has_weight:
        font.set_variation_by_axes(values)
    return has_weight


def _pick_face(
    source: Path | bytes, data: bytes, text: str, weight: int, size: int, fixed_weight: int | None
) -> tuple[ImageFont.FreeTypeFont, int, str] | None:
    """Return the best face of a font file that covers the text, its weight distance and a label."""
    chars = characters_to_check(text)
    best: tuple[tuple[int, int, int, int], ImageFont.FreeTypeFont, str] | None = None
    for index in range(font_face_count(data)):
        covers = cmap_lookup(data, index)
        if not all(covers(ord(c)) for c in chars):
            continue
        face = _load_face(source, size, index)
        family, style = face.getname()
        family, style = family or "", style or ""
        if _apply_weight(face, weight, size):
            distance = 0
            label = f"{family} {weight}"
        else:
            face_weight = fixed_weight if fixed_weight is not None else style_weight(style)
            distance = abs(face_weight - weight)
            label = f"{family} {style}".strip()
        # Prefer upright, normal-width faces, and Simplified Chinese forms for Han text.
        unusual = int(any(word in style.lower() for word in ("italic", "oblique", "condensed", "narrow", "compressed")))
        regional = int(has_han(text) and not any(tag in family for tag in (" SC", " GB", "YaHei", "CN")))
        score = (regional, unusual, distance, index)
        if best is None or score < best[0]:
            best = (score, face, label)
    if best is None:
        return None
    return best[1], best[0][2], best[2]


def resolve_font(text: str, request: str | None, weight: int, size: int) -> FontChoice:
    sample = text or "A"
    if request:
        path = Path(request).expanduser()
        if not path.is_file():
            found = font_index().get(path.name.lower())
            if found is None:
                raise WatermarkError(f"--font: {request!r} is neither a font file nor a font installed on this system")
            path = found
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise WatermarkError(f"--font: cannot read {path}: {exc.strerror or exc}") from exc
        picked = _pick_face(path, data, sample, weight, size, None)
        if picked is None:
            missing = missing_characters(data, sample)
            raise WatermarkError(f"--font: {path.name} has no glyphs for {''.join(missing)!r}; choose a font that covers them")
        return FontChoice(picked[0], f"{picked[2]} ({path})")

    if BUNDLED_FONT.is_file():
        picked = _pick_face(BUNDLED_FONT, BUNDLED_FONT.read_bytes(), sample, weight, size, None)
        if picked is not None:
            return FontChoice(picked[0], f"{picked[2]} (bundled)")

    index = font_index()
    for family in FONT_FAMILIES:
        best: tuple[tuple[ImageFont.FreeTypeFont, int, str], Path] | None = None
        for name, file_weight in family:
            path = index.get(name.lower())
            if path is None:
                continue
            try:
                data = path.read_bytes()
                picked = _pick_face(path, data, sample, weight, size, file_weight)
            except (OSError, WatermarkError):
                continue
            if picked is not None and (best is None or picked[1] < best[0][1]):
                best = (picked, path)
        if best is not None:
            return FontChoice(best[0][0], f"{best[0][2]} ({best[1]})")

    builtin = ImageFont.load_default(size)
    if isinstance(builtin, ImageFont.FreeTypeFont):
        covers = cmap_lookup(builtin.font_bytes)
        if all(covers(ord(c)) for c in characters_to_check(sample)):
            return FontChoice(builtin, "Aileron Regular (bundled with Pillow)")
    hint = " (on Debian or Ubuntu: apt install fonts-noto-cjk)" if has_han(sample) and sys.platform.startswith("linux") else ""
    raise WatermarkError(
        f"no installed font covers all of {''.join(characters_to_check(sample))!r}; install one{hint} or pass --font with a font file that does"
    )


def missing_characters(data: bytes, text: str) -> list[str]:
    covered: set[str] = set()
    for index in range(font_face_count(data)):
        covers = cmap_lookup(data, index)
        covered.update(c for c in characters_to_check(text) if covers(ord(c)))
    return [c for c in characters_to_check(text) if c not in covered]


# ---------------------------------------------------------------------------
# Rendering


@dataclass
class Layout:
    width: int
    height: int
    pad_x: int
    pad_y: int
    text_origin: tuple[float, float]  # anchor "la" origin relative to the plate
    logo_origin: tuple[int, int] | None
    halo: int
    radius: float  # plate corner radius in pixels


@dataclass
class Stamp:
    image: Image.Image  # RGBA, plate plus halo
    origin: tuple[int, int]  # top-left of `image` on the canvas
    plate: tuple[int, int, int, int]  # visible watermark box on the canvas
    color: str


def supersampled_rounded_mask(size: tuple[int, int], radius: float, outline: int = 0) -> Image.Image:
    w, h = size
    big = Image.new("L", (w * SUPERSAMPLE, h * SUPERSAMPLE), 0)
    draw = ImageDraw.Draw(big)
    box = (0, 0, w * SUPERSAMPLE - 1, h * SUPERSAMPLE - 1)
    if outline:
        draw.rounded_rectangle(box, radius=radius * SUPERSAMPLE, outline=255, width=outline * SUPERSAMPLE)
    else:
        draw.rounded_rectangle(box, radius=radius * SUPERSAMPLE, fill=255)
    return big.resize(size, Image.Resampling.BOX)


def load_logo(settings: Settings, height: int) -> Image.Image:
    assert settings.logo is not None
    try:
        with Image.open(settings.logo) as source:
            logo = ImageOps.exif_transpose(source).convert("RGBA")
    except FileNotFoundError as exc:
        raise WatermarkError(f"--logo: {settings.logo} does not exist") from exc
    except (OSError, Image.UnidentifiedImageError) as exc:
        raise WatermarkError(f"--logo: cannot read {settings.logo} as an image (SVG is not supported; export a PNG)") from exc
    if settings.logo_shape != "original":
        side = min(logo.size)
        left, top = (logo.width - side) // 2, (logo.height - side) // 2
        logo = logo.crop((left, top, left + side, top + side))
    width = max(1, round(logo.width * height / logo.height))
    logo = logo.convert("RGBa").resize((width, height), Image.Resampling.LANCZOS).convert("RGBA")
    if settings.logo_shape != "original":
        radius = height / 2 if settings.logo_shape == "circle" else height * 0.22
        mask = supersampled_rounded_mask(logo.size, radius)
        logo.putalpha(ImageChops.multiply(logo.getchannel("A"), mask))
    return logo


def text_metrics(font: ImageFont.FreeTypeFont, text: str, spacing: float) -> tuple[tuple[int, int, int, int], float]:
    """Ink box for anchor "la" and the bottom edge used for vertical centering."""
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    box = draw.multiline_textbbox((0, 0), text, font=font, anchor="la", spacing=spacing)
    if "\n" in text:
        return box, box[3]
    ascent = font.getmetrics()[0]
    # Count descenders at half weight so "@handle" and "Hg" look centered
    # between their caps and the baseline instead of riding high.
    bottom = min(box[3], ascent) + 0.5 * max(0, box[3] - ascent)
    return box, bottom


def build_layout(settings: Settings, font: FontChoice | None, logo: Image.Image | None, font_px: int) -> Layout:
    ink = (0, 0, 0, 0)
    text_bottom = 0.0
    spacing = font_px * 0.25
    if settings.text and font is not None:
        ink, text_bottom = text_metrics(font.font, settings.text, spacing)
    text_w = ink[2] - ink[0]
    text_h = text_bottom - ink[1] if settings.text else 0
    gap = round(font_px * 0.35) if settings.text and logo is not None else 0
    logo_w, logo_h = logo.size if logo is not None else (0, 0)
    content_w = logo_w + gap + text_w
    content_h = max(text_h, logo_h)
    plated = settings.style in ("glass", "pill")
    pad_y = round(font_px * settings.padding * 0.62) if plated else 0
    pad_x = round(font_px * settings.padding * 1.25) if plated else 0
    if plated and logo is not None and not settings.text:
        pad_x = pad_y
    width = math.ceil(content_w) + 2 * pad_x
    height = math.ceil(content_h) + 2 * pad_y
    text_origin = (
        pad_x + logo_w + gap - ink[0],
        pad_y + (content_h - text_h) / 2 - ink[1],
    )
    logo_origin = (pad_x, pad_y + round((content_h - logo_h) / 2)) if logo is not None else None
    blur = font_px * (0.9 if settings.style == "glass" else 0.4)
    halo = math.ceil(blur * 2.5 + font_px * 0.1) + 2
    # Round corners as if the plate held one line, so a multi-line plate
    # becomes a rounded rectangle rather than a capsule.
    one_line = max(round(font_px * 1.1), logo_h) + 2 * pad_y
    radius = settings.radius * min(height, one_line) / 2
    return Layout(width, height, pad_x, pad_y, text_origin, logo_origin, halo, radius)


def place(layout: Layout, settings: Settings, size: tuple[int, int], position: str) -> tuple[tuple[int, int], list[str]]:
    width, height = size
    if layout.width > width or layout.height > height:
        raise WatermarkError(
            f"the watermark ({layout.width}x{layout.height}px) is larger than the image ({width}x{height}px); lower --size"
        )
    notes: list[str] = []
    short = min(width, height)
    if settings.at is not None:
        cx = settings.at[0].resolve(width)
        cy = settings.at[1].resolve(height)
        x, y = round(cx - layout.width / 2), round(cy - layout.height / 2)
    else:
        margin = round(settings.margin.resolve(short))
        horizontal = "left" if "left" in position else "right" if "right" in position else "center"
        vertical = "top" if position.startswith("top") else "bottom" if position.startswith("bottom") else "middle"
        x = {"left": margin, "center": (width - layout.width) // 2, "right": width - margin - layout.width}[horizontal]
        y = {"top": margin, "middle": (height - layout.height) // 2, "bottom": height - margin - layout.height}[vertical]
    clamped_x = min(max(x, 0), max(width - layout.width, 0))
    clamped_y = min(max(y, 0), max(height - layout.height, 0))
    if (clamped_x, clamped_y) != (x, y):
        notes.append("Moved the watermark inward so it stays inside the image.")
    return (clamped_x, clamped_y), notes


def busyness(gray: Image.Image, edges: Image.Image, box: tuple[int, int, int, int]) -> float:
    left, top, right, bottom = box
    region = (max(1, left), max(1, top), min(gray.width - 1, right), min(gray.height - 1, bottom))
    if region[2] <= region[0] or region[3] <= region[1]:
        return float("inf")
    edge = ImageStat.Stat(edges.crop(region)).mean[0]
    spread = ImageStat.Stat(gray.crop(region)).stddev[0]
    return edge + 0.5 * spread


def choose_auto_position(view: Image.Image, layout: Layout, settings: Settings) -> str:
    scale = min(1.0, 480 / max(view.size))
    small_size = (max(1, round(view.width * scale)), max(1, round(view.height * scale)))
    gray = view.convert("L").resize(small_size, Image.Resampling.BOX)
    edges = gray.filter(ImageFilter.FIND_EDGES)
    scores = {}
    for position in AUTO_ORDER:
        (x, y), _ = place(layout, settings, view.size, position)
        grow_x, grow_y = layout.width * 0.25, layout.height * 0.5
        box = (
            round((x - grow_x) * scale),
            round((y - grow_y) * scale),
            round((x + layout.width + grow_x) * scale),
            round((y + layout.height + grow_y) * scale),
        )
        scores[position] = busyness(gray, edges, box)
    calmest = min(scores.values())
    limit = max(calmest * AUTO_TOLERANCE, calmest + AUTO_SLACK)
    return next(p for p in AUTO_ORDER if scores[p] <= limit)


def mean_luma(view: Image.Image, box: tuple[int, int, int, int]) -> float:
    return ImageStat.Stat(view.crop(box).convert("L")).mean[0]


def solid(size: tuple[int, int], rgb: tuple[int, int, int], alpha: Image.Image) -> Image.Image:
    layer = Image.new("RGBA", size, (*rgb, 0))
    layer.putalpha(alpha)
    return layer


def scale_alpha(mask: Image.Image, factor: float) -> Image.Image:
    return mask.point(lambda v: round(v * factor))


def shadow_layer(mask: Image.Image, blur: float, offset: tuple[int, int], rgb: tuple[int, int, int], strength: float) -> Image.Image:
    shifted = Image.new("L", mask.size, 0)
    shifted.paste(mask, offset)
    blurred = shifted.filter(ImageFilter.GaussianBlur(blur)) if blur > 0 else shifted
    return solid(mask.size, rgb, scale_alpha(blurred, strength))


def render_stamp(
    settings: Settings,
    font: FontChoice | None,
    logo: Image.Image | None,
    layout: Layout,
    font_px: int,
    view: Image.Image,
    plate_xy: tuple[int, int],
    align: str,
) -> Stamp:
    halo = layout.halo
    size = (layout.width + 2 * halo, layout.height + 2 * halo)
    px, py = plate_xy
    plate_box = (px, py, px + layout.width, py + layout.height)
    luma = mean_luma(view, plate_box)
    light_bg = luma > LIGHT_BACKGROUND
    style = settings.style
    stamp = Image.new("RGBA", size, (0, 0, 0, 0))

    # Text and logo masks, positioned inside the stamp.
    spacing = font_px * 0.25
    text_mask = Image.new("L", size, 0)
    stroke_mask = None
    if settings.text and font is not None:
        origin = (halo + layout.text_origin[0], halo + layout.text_origin[1])
        ImageDraw.Draw(text_mask).multiline_text(
            origin, settings.text, font=font.font, fill=255, anchor="la", spacing=spacing, align=align
        )
        if style == "outline":
            stroke = max(1, round(font_px * 0.07))
            stroke_mask = Image.new("L", size, 0)
            ImageDraw.Draw(stroke_mask).multiline_text(
                origin,
                settings.text,
                font=font.font,
                fill=255,
                anchor="la",
                spacing=spacing,
                align=align,
                stroke_width=stroke,
                stroke_fill=255,
            )
    logo_layer = None
    if logo is not None and layout.logo_origin is not None:
        logo_layer = Image.new("RGBA", size, (0, 0, 0, 0))
        logo_layer.paste(logo, (halo + layout.logo_origin[0], halo + layout.logo_origin[1]))

    plate_mask = None
    if style in ("glass", "pill"):
        radius = layout.radius
        plate_mask = Image.new("L", size, 0)
        plate_mask.paste(supersampled_rounded_mask((layout.width, layout.height), radius), (halo, halo))

    # Decide the text color and the plate tone.
    if style == "glass":
        tone = settings.background if settings.background != "auto" else ((255, 255, 255, 107) if luma > LIGHT_GLASS else (0, 0, 0, 77))
        on_light = luma > LIGHT_GLASS if settings.background == "auto" else plate_luma(tone, luma) > LIGHT_BACKGROUND
    elif style == "pill":
        tone = settings.background if settings.background != "auto" else (0, 0, 0, 140)
        on_light = plate_luma(tone, luma) > LIGHT_BACKGROUND
    else:
        tone = None
        on_light = light_bg
    if settings.color == "auto":
        text_rgb = DARK if on_light else LIGHT
        text_alpha = 1.0
    else:
        text_rgb = settings.color[:3]
        text_alpha = settings.color[3] / 255
    contrast = LIGHT if sum(text_rgb) < 384 else (0, 0, 0)

    # Shadows sit under everything else.
    if settings.shadow > 0:
        unit = font_px
        if plate_mask is not None:
            stamp.alpha_composite(
                shadow_layer(plate_mask, unit * 0.4, (0, round(unit * 0.06)), (0, 0, 0), 0.22 * settings.shadow)
            )
        else:
            ink = text_mask if stroke_mask is None else stroke_mask
            if logo_layer is not None:
                ink = ImageChops.lighter(ink, logo_layer.getchannel("A"))
            if sum(text_rgb) < 384:
                # Dark text only needs a faint light halo; a drop shadow
                # under it would look embossed.
                stamp.alpha_composite(shadow_layer(ink, unit * 0.3, (0, 0), LIGHT, 0.22 * settings.shadow))
            else:
                stamp.alpha_composite(shadow_layer(ink, unit * 0.35, (0, 0), (0, 0, 0), 0.28 * settings.shadow))
                stamp.alpha_composite(
                    shadow_layer(ink, unit * 0.09, (0, max(1, round(unit * 0.045))), (0, 0, 0), 0.5 * settings.shadow)
                )

    if style == "glass":
        assert plate_mask is not None and tone is not None
        stamp.alpha_composite(glass_plate(view, plate_box, size, halo, plate_mask, font_px, tone))
        border = Image.new("L", size, 0)
        border_width = max(1, round(font_px * 0.035))
        border.paste(
            supersampled_rounded_mask((layout.width, layout.height), layout.radius, border_width),
            (halo, halo),
        )
        border_rgb, border_alpha = ((0, 0, 0), 0.10) if on_light else ((255, 255, 255), 0.30)
        stamp.alpha_composite(solid(size, border_rgb, scale_alpha(border, border_alpha)))
    elif style == "pill":
        assert plate_mask is not None and tone is not None
        stamp.alpha_composite(solid(size, tone[:3], scale_alpha(plate_mask, tone[3] / 255)))

    if stroke_mask is not None:
        stamp.alpha_composite(solid(size, contrast, scale_alpha(stroke_mask, 0.85)))
    if logo_layer is not None:
        if settings.logo_color is not None:
            rgb = text_rgb if settings.logo_color == "auto" else settings.logo_color[:3]
            logo_layer = solid(size, rgb, logo_layer.getchannel("A"))
        stamp.alpha_composite(logo_layer)
    if settings.text:
        stamp.alpha_composite(solid(size, text_rgb, scale_alpha(text_mask, text_alpha)))

    if settings.opacity < 1:
        stamp.putalpha(scale_alpha(stamp.getchannel("A"), settings.opacity))
    return Stamp(stamp, (px - halo, py - halo), plate_box, "#{:02X}{:02X}{:02X}".format(*text_rgb))


def plate_luma(tone: tuple[int, int, int, int], background_luma: float) -> float:
    r, g, b, a = tone
    own = 0.299 * r + 0.587 * g + 0.114 * b
    return own * a / 255 + background_luma * (1 - a / 255)


def glass_plate(
    view: Image.Image,
    plate_box: tuple[int, int, int, int],
    size: tuple[int, int],
    halo: int,
    plate_mask: Image.Image,
    font_px: int,
    tone: tuple[int, int, int, int],
) -> Image.Image:
    radius = max(2.0, font_px * 0.9)
    reach = math.ceil(radius * 3)
    left, top, right, bottom = plate_box
    crop = (max(0, left - reach), max(0, top - reach), min(view.width, right + reach), min(view.height, bottom + reach))
    blurred = view.crop(crop).filter(ImageFilter.GaussianBlur(radius))
    blurred = ImageEnhance.Color(blurred).enhance(1.15)
    frosted = blurred.crop((left - crop[0], top - crop[1], right - crop[0], bottom - crop[1])).convert("RGBA")
    frosted.alpha_composite(Image.new("RGBA", frosted.size, tone))
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    layer.paste(frosted, (halo, halo))
    layer.putalpha(plate_mask)
    return layer


def text_align(position: str) -> str:
    """Align lines toward the edge the watermark sits against."""
    if "left" in position:
        return "left"
    if "right" in position:
        return "right"
    return "center"


# ---------------------------------------------------------------------------
# Image input and output


ORIENTATION_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
INVERSE_TRANSPOSE = {
    Image.Transpose.FLIP_LEFT_RIGHT: Image.Transpose.FLIP_LEFT_RIGHT,
    Image.Transpose.ROTATE_180: Image.Transpose.ROTATE_180,
    Image.Transpose.FLIP_TOP_BOTTOM: Image.Transpose.FLIP_TOP_BOTTOM,
    Image.Transpose.TRANSPOSE: Image.Transpose.TRANSPOSE,
    Image.Transpose.ROTATE_270: Image.Transpose.ROTATE_90,
    Image.Transpose.TRANSVERSE: Image.Transpose.TRANSVERSE,
    Image.Transpose.ROTATE_90: Image.Transpose.ROTATE_270,
}
SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "BMP": ".bmp"}
SUPPORTED_MODES = ("RGB", "RGBA", "L", "LA", "CMYK")
WEBP_MAX_SIDE = 16383


def display_transpose(image: Image.Image) -> Image.Transpose | None:
    """The transpose that turns the stored pixels into what viewers show, from EXIF orientation."""
    return ORIENTATION_TRANSPOSE.get(image.getexif().get(0x0112, 1))


def expanded_mode(image: Image.Image) -> str | None:
    """The mode to draw in when the stored one cannot hold the watermark faithfully, else None."""
    # "transparency" here is a PNG color key: one gray level or RGB color
    # stands for transparent, and watermark ink of that color would vanish.
    keyed = "transparency" in image.info
    if image.mode == "P":
        return "RGBA" if image.has_transparency_data else "RGB"
    if image.mode == "PA":
        return "RGBA"
    if image.mode == "1":
        return "LA" if keyed else "L"
    if image.mode == "L" and keyed:
        return "LA"
    if image.mode == "RGB" and keyed:
        return "RGBA"
    return None


@dataclass
class Source:
    path: Path
    image: Image.Image  # canvas in stored orientation, ready to draw on
    reference: Image.Image  # standard decode used to verify the output
    format: str  # output format
    transpose: Image.Transpose | None
    save_options: dict[str, Any]
    encoding: str
    lossless: bool
    size_bytes: int
    notes: list[str] = field(default_factory=list)


def png_bit_depth(data: bytes) -> int | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR" and len(data) > 24:
        return data[24]
    return None


def webp_is_lossy(data: bytes) -> bool:
    position = 12
    while position + 8 <= len(data):
        tag = data[position : position + 4]
        length = struct.unpack_from("<I", data, position + 4)[0]
        if tag == b"VP8 ":
            return True
        if tag == b"VP8L":
            return False
        position += 8 + length + (length & 1)
    return False


def png_save_options(info: dict[str, Any], text: dict[str, Any] | None) -> dict[str, Any]:
    pnginfo = PngImagePlugin.PngInfo()
    for key, value in (text or {}).items():
        if isinstance(value, PngImagePlugin.iTXt):
            pnginfo.add_itxt(key, value, value.lang or "", value.tkey or "")
        else:
            pnginfo.add_text(key, str(value))
    if "gamma" in info:
        pnginfo.add(b"gAMA", struct.pack(">I", round(info["gamma"] * 100000)))
    if "srgb" in info:
        pnginfo.add(b"sRGB", bytes([info["srgb"]]))
    if "chromaticity" in info:
        pnginfo.add(b"cHRM", struct.pack(">8I", *(round(v * 100000) for v in info["chromaticity"])))
    options: dict[str, Any] = {"pnginfo": pnginfo}
    for key in ("icc_profile", "exif", "dpi"):
        if info.get(key):
            options[key] = info[key]
    return options


def metadata_options(info: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: info[key] for key in keys if info.get(key)}


def open_image(data: bytes) -> Image.Image:
    try:
        return Image.open(io.BytesIO(data))
    except Image.UnidentifiedImageError as exc:
        raise WatermarkError("not an image Pillow can read") from exc


def open_source(path: Path, output_format: str) -> Source:
    # Work from bytes in memory so no handle on the input stays open; on
    # Windows an open handle would block replacing the file with --force.
    try:
        data = path.read_bytes()
    except FileNotFoundError as exc:
        raise WatermarkError("file does not exist") from exc
    image = open_image(data)
    notes: list[str] = []
    source_format = image.format or "unknown"
    frames = getattr(image, "n_frames", 1)
    if source_format == "MPO":
        if frames > 1:
            notes.append(
                f"Kept only the primary image; dropped {frames - 1} secondary image(s) stored after it "
                "(for example an HDR gain map or depth map)."
            )
    elif frames > 1:
        raise WatermarkError(f"animated or multi-page image ({frames} frames) is not supported")
    if source_format == "PNG" and png_bit_depth(data) == 16:
        raise WatermarkError("16-bit PNG is not supported: Pillow would reduce it to 8 bits per channel")

    info = dict(image.info)
    is_jpeg = source_format in ("JPEG", "MPO")
    if output_format == "keep":
        if is_jpeg:
            target = "JPEG"
        elif source_format in ("PNG", "WEBP", "BMP"):
            target = source_format
        else:
            raise WatermarkError(f"{source_format} cannot be written back losslessly; pass --format png or --format webp")
    else:
        target = output_format.upper()

    if target == "JPEG":
        # JPEG decoders leave the orientation to the viewer, and open_jpeg
        # has to pick its decode mode before anything is loaded.
        return open_jpeg(path, data, image, info, display_transpose(image), notes)

    image.load()
    # Read metadata and orientation only after loading: PNG chunks stored
    # after the image data (such as a late eXIf) reach info during load(),
    # and Pillow's TIFF decoder rotates the pixels itself and drops the tag.
    info = dict(image.info)
    transpose = display_transpose(image)
    text = dict(image.text) if source_format == "PNG" else None
    mode = image.mode
    expanded = expanded_mode(image)
    if expanded is not None:
        keyed = mode in ("1", "L", "RGB") and "transparency" in image.info
        image = image.convert(expanded)
        if keyed:
            notes.append(f"Turned the transparent color into an alpha channel, {mode} to {expanded} (lossless; the file may be larger).")
        else:
            notes.append(f"Expanded {mode} pixels to {expanded} (lossless; the file may be larger).")
    if image.mode == "CMYK":
        raise WatermarkError("CMYK images can only be written back as JPEG")
    if image.mode not in SUPPORTED_MODES:
        raise WatermarkError(f"{image.mode} images are not supported")
    reference = image.copy()

    options: dict[str, Any]
    if target == "PNG":
        options = png_save_options(info, text)
        if info.get("xmp") and source_format != "PNG":
            xmp = info["xmp"]
            options["pnginfo"].add_itxt("XML:com.adobe.xmp", xmp.decode("utf-8", "replace") if isinstance(xmp, bytes) else xmp)
        encoding = "PNG, lossless"
    elif target == "WEBP":
        if max(image.size) > WEBP_MAX_SIDE:
            raise WatermarkError(
                f"{image.width}x{image.height} is too large for WebP, which allows {WEBP_MAX_SIDE} pixels per side; pass --format png"
            )
        options = {"lossless": True, "exact": True, "quality": 90, "method": 4}
        options.update(metadata_options(info, ("icc_profile", "exif", "xmp")))
        encoding = "WebP, lossless"
        if source_format == "WEBP" and webp_is_lossy(data):
            notes.append("The source WebP was lossy; it is saved as lossless WebP so nothing is compressed again (the file may be larger).")
    else:
        options = metadata_options(info, ("dpi",))
        encoding = "BMP, uncompressed"
    if target != source_format and not (target == "JPEG" and is_jpeg):
        notes.append(f"Converted {source_format} to {target} as requested.")
    return Source(path, image, reference, target, transpose, options, encoding, True, len(data), notes)


def open_jpeg(
    path: Path, data: bytes, image: Image.Image, info: dict[str, Any], transpose: Image.Transpose | None, notes: list[str]
) -> Source:
    qtables = image.quantization
    if not qtables:
        raise WatermarkError("JPEG has no quantization tables Pillow can reuse")
    sampling = JpegImagePlugin.get_sampling(image)
    layers = getattr(image, "layers", len(image.getbands()))
    if layers == 3 and sampling == -1:
        raise WatermarkError("unusual JPEG chroma subsampling cannot be reproduced; pass --format png")
    options: dict[str, Any] = {"qtables": qtables, "optimize": True}
    if sampling != -1:
        options["subsampling"] = sampling
    progressive = bool(info.get("progressive") or info.get("progression"))
    if progressive:
        options["progressive"] = True
    options.update(metadata_options(info, ("icc_profile", "exif", "xmp", "comment", "dpi")))

    reference = open_image(data)
    reference.load()
    stored_as_rgb = image.mode == "RGB" and info.get("adobe_transform") == 0
    if stored_as_rgb:
        options["keep_rgb"] = True
        options.pop("subsampling", None)
    elif image.mode == "RGB":
        # Decode straight to YCbCr so the re-encode skips an RGB round trip.
        image.draft("YCbCr", None)
    image.load()
    if image.mode not in ("YCbCr", "RGB", "L", "CMYK"):
        raise WatermarkError(f"{image.mode} JPEG images are not supported")
    canvas = image
    native_chroma = False
    if image.mode == "YCbCr" and sampling == 2:
        canvas, native_chroma = with_native_chroma(data, image)
    labels = {0: "4:4:4", 1: "4:2:2", 2: "4:2:0"}
    parts = ["JPEG, original quantization tables"]
    if sampling in labels:
        parts.append(labels[sampling])
    if progressive:
        parts.append("progressive")
    if image.mode == "RGB" and not stored_as_rgb:
        parts.append("via RGB")
    if sampling == 2 and image.mode == "YCbCr" and not native_chroma:
        parts.append("chroma resampled")
    return Source(path, canvas, reference, "JPEG", transpose, options, ", ".join(parts), False, len(data), notes)


def with_native_chroma(data: bytes, full: Image.Image) -> tuple[Image.Image, bool]:
    """Rebuild a 4:2:0 YCbCr canvas whose chroma survives re-encoding.

    A normal decode upsamples chroma with a smoothing filter, and the encoder
    averages it back down, so each round trip blurs color edges. Decoding at
    half size makes libjpeg return the chroma planes at their stored
    resolution; repeating each sample 2x2 lets the encoder's averaging land
    on exactly those values again.
    """
    width, height = full.size
    if width < 2 or height < 2:
        return full, False
    half = open_image(data)
    half.draft("YCbCr", (width // 2, height // 2))
    half.load()
    if half.mode != "YCbCr" or half.size != ((width + 1) // 2, (height + 1) // 2):
        return full, False

    def repeat(plane: Image.Image) -> Image.Image:
        doubled = plane.resize((plane.width * 2, plane.height * 2), Image.Resampling.NEAREST)
        return doubled.crop((0, 0, width, height))

    return Image.merge("YCbCr", (full.getchannel(0), repeat(half.getchannel(1)), repeat(half.getchannel(2)))), True


def composite(canvas: Image.Image, stamp: Stamp) -> Image.Image:
    """Blend the stamp into the canvas in place and return the canvas."""
    sx, sy = stamp.origin
    left, top = max(0, sx), max(0, sy)
    right = min(canvas.width, sx + stamp.image.width)
    bottom = min(canvas.height, sy + stamp.image.height)
    if right <= left or bottom <= top:
        return canvas
    piece = stamp.image.crop((left - sx, top - sy, right - sx, bottom - sy))
    region = canvas.crop((left, top, right, bottom))
    if canvas.mode in ("RGBA", "LA"):
        blended = Image.alpha_composite(region.convert("RGBA"), piece).convert(canvas.mode)
    else:
        color = piece.convert("RGB")
        if canvas.mode != "RGB":
            color = color.convert(canvas.mode)
        region.paste(color, (0, 0), piece.getchannel("A"))
        blended = region
    canvas.paste(blended, (left, top))
    return canvas


def expand_box(box: tuple[int, int, int, int], size: tuple[int, int], grid: int) -> tuple[int, int, int, int]:
    """Grow a box to whole JPEG MCUs plus the chroma upsampling reach."""
    left, top, right, bottom = box
    reach = 2
    return (
        max(0, left // grid * grid - reach),
        max(0, top // grid * grid - reach),
        min(size[0], -(-right // grid) * grid + reach),
        min(size[1], -(-bottom // grid) * grid + reach),
    )


def measure_outside(reference: Image.Image, output: Image.Image, box: tuple[int, int, int, int]) -> tuple[float, int]:
    """Return (PSNR in dB, largest channel difference) outside `box`."""
    if reference.mode != output.mode:
        output = output.convert(reference.mode)
    diff = ImageChops.difference(reference, output)
    diff.paste(0, box)
    extrema = diff.getextrema()
    bands = extrema if isinstance(extrema[0], tuple) else (extrema,)
    largest = max(high for _, high in bands)
    outside = reference.width * reference.height - (box[2] - box[0]) * (box[3] - box[1])
    if largest == 0 or outside <= 0:
        return math.inf, largest
    squares = sum(ImageStat.Stat(diff).sum2)
    mse = squares / (outside * len(bands))
    return 10 * math.log10(255**2 / mse), largest


def stored_box(box: tuple[int, int, int, int], display_size: tuple[int, int], transpose: Image.Transpose | None) -> tuple[int, int, int, int]:
    if transpose is None:
        return box
    marker = Image.new("L", display_size, 0)
    marker.paste(255, box)
    found = marker.transpose(INVERSE_TRANSPOSE[transpose]).getbbox()
    assert found is not None
    return found


def default_output(path: Path, target: str, out_dir: Path | None) -> Path:
    suffix = path.suffix if SUFFIXES.get(target) == normalized_suffix(path) else SUFFIXES[target]
    name = f"{path.stem}-watermarked{suffix}"
    return (out_dir or path.parent) / name


def normalized_suffix(path: Path) -> str:
    suffix = path.suffix.lower()
    return ".jpg" if suffix in (".jpg", ".jpeg", ".jpe") else suffix


def path_key(path: Path) -> str:
    """Compare paths as the file system does, so one run never writes a file twice."""
    return os.path.normcase(os.path.realpath(path))


def exclusive_temp(destination: Path) -> tuple[int, Path]:
    """Create a new, empty file beside `destination` and return its descriptor and path.

    The open fails rather than writing through a file or link someone else
    placed at that name, which matters in folders other users can write to.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    temporary = destination.with_name(f".{destination.name}.{secrets.token_hex(6)}.tmp")
    return os.open(temporary, flags, 0o666), temporary


def write_preview(output: Image.Image, plate: tuple[int, int, int, int], destination: Path) -> None:
    left, top, right, bottom = plate
    reach = max(right - left, bottom - top) // 2 + (bottom - top)
    crop = output.crop(
        (max(0, left - reach), max(0, top - reach), min(output.width, right + reach), min(output.height, bottom + reach))
    )
    if crop.width > PREVIEW_MAX_WIDTH:
        crop = crop.resize((PREVIEW_MAX_WIDTH, round(crop.height * PREVIEW_MAX_WIDTH / crop.width)), Image.Resampling.LANCZOS)
    if crop.mode not in ("RGB", "RGBA", "L", "LA"):
        crop = crop.convert("RGB")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = exclusive_temp(destination)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            crop.save(handle, "PNG")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def watermark_file(
    path: Path,
    settings: Settings,
    output: Path | None,
    out_dir: Path | None,
    force: bool,
    preview_dir: Path | None,
    written: set[str],
) -> dict[str, Any]:
    """Watermark one image. `written` holds the path_key of every file this run wrote."""
    source = open_source(path, settings.format)
    target = output or default_output(path, source.format, out_dir)
    preview = preview_dir / f"{target.name}.preview.png" if preview_dir is not None else None
    for planned in (target, preview):
        # --force replaces files from earlier runs, never another input's result.
        if planned is not None and path_key(planned) in written:
            raise WatermarkError(f"{planned} was already written for another input in this run; rename one of them or use separate folders")
    if target.exists() and not force:
        if target.resolve() == path.resolve():
            raise WatermarkError("the output would replace the input; pass --force to allow that")
        raise WatermarkError(f"{target} already exists; pass --force to overwrite it")
    if preview is not None and preview.exists() and not force:
        raise WatermarkError(f"{preview} already exists; pass --force to overwrite it")

    canvas = source.image
    display = canvas.transpose(source.transpose) if source.transpose is not None else canvas.copy()
    view = analysis_view(source.reference, source.transpose)
    width, height = display.size
    short = min(width, height)
    font_px = max(MIN_FONT_PX, round(settings.size.resolve(short)))
    font = resolve_font(settings.text, settings.font, settings.weight, font_px) if settings.text else None
    logo_height = round(font_px * 1.05) if settings.text else font_px
    logo = load_logo(settings, logo_height) if settings.logo else None
    layout = build_layout(settings, font, logo, font_px)
    position = settings.position
    if settings.at is None and position == "auto":
        position = choose_auto_position(view, layout, settings)
    plate_xy, notes = place(layout, settings, (width, height), position)
    align = "center" if settings.at is not None else text_align(position)
    stamp = render_stamp(settings, font, logo, layout, font_px, view, plate_xy, align)
    composite(display, stamp)
    result = display.transpose(INVERSE_TRANSPOSE[source.transpose]) if source.transpose is not None else display

    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = exclusive_temp(target)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            result.save(handle, source.format, **source.save_options)
        with Image.open(temporary) as saved:
            saved.load()
            written_copy = saved.copy()
        changed = stamp_footprint(stamp, (width, height))
        box = stored_box(changed, (width, height), source.transpose) if changed else (0, 0, 0, 0)
        if not source.lossless and changed:
            box = expand_box(box, written_copy.size, JPEG_MCU)
        psnr, largest = measure_outside(source.reference, written_copy, box)
        if source.lossless and largest:
            raise WatermarkError(
                f"internal check failed: {largest} levels changed outside the watermark in lossless output"
            )
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    written.add(path_key(target))

    plate = stamp.plate
    report: dict[str, Any] = {
        "ok": True,
        "input": str(path),
        "output": str(target),
        "format": source.format,
        "size": [width, height],
        "watermark": {
            "position": "custom" if settings.at is not None else position,
            "box": list(plate),
            "box_percent": [
                round(plate[0] * 100 / width, 2),
                round(plate[1] * 100 / height, 2),
                round(plate[2] * 100 / width, 2),
                round(plate[3] * 100 / height, 2),
            ],
            "style": settings.style,
            "font": font.label if font else None,
            "font_px": font_px if settings.text else None,
            "text_color": stamp.color if settings.text else None,
        },
        "encoding": source.encoding,
        "bytes": {"input": source.size_bytes, "output": target.stat().st_size},
        "outside_watermark": {"identical": True}
        if math.isinf(psnr)
        else {"identical": False, "psnr_db": round(psnr, 2), "max_difference": largest},
        "notes": source.notes + notes,
    }
    if settings.at is None and settings.position == "auto":
        report["watermark"]["auto_choice"] = position
    if preview is not None:
        shown = written_copy.transpose(source.transpose) if source.transpose is not None else written_copy
        write_preview(shown, plate, preview)
        written.add(path_key(preview))
        report["preview"] = str(preview)
    return report


def analysis_view(reference: Image.Image, transpose: Image.Transpose | None) -> Image.Image:
    """RGB picture as viewers see it, used for color, placement and glass decisions."""
    view = reference.transpose(transpose) if transpose is not None else reference
    if "A" in view.getbands():
        # Treat transparent areas as dark: white text with a shadow then
        # stays readable on both light and dark page backgrounds.
        rgba = view.convert("RGBA")
        view = Image.alpha_composite(Image.new("RGBA", rgba.size, (0, 0, 0, 255)), rgba)
    return view if view.mode == "RGB" else view.convert("RGB")


def stamp_footprint(stamp: Stamp, size: tuple[int, int]) -> tuple[int, int, int, int] | None:
    bbox = stamp.image.getchannel("A").getbbox()
    if bbox is None:
        return None
    sx, sy = stamp.origin
    left, top = max(0, sx + bbox[0]), max(0, sy + bbox[1])
    right, bottom = min(size[0], sx + bbox[2]), min(size[1], sy + bbox[3])
    if right <= left or bottom <= top:
        return None
    return (left, top, right, bottom)


# ---------------------------------------------------------------------------
# Command line


IMAGE_SUFFIXES = (".jpg", ".jpeg", ".jpe", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff")


def expand_inputs(items: list[str]) -> list[Path]:
    paths: list[Path] = []
    for item in items:
        path = Path(item).expanduser()
        if path.is_dir():
            found = sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES and "-watermarked" not in p.stem)
            if not found:
                raise WatermarkError(f"{path}: no images found in this folder")
            paths.extend(found)
        else:
            paths.append(path)
    return paths


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Add a text or logo watermark without degrading the rest of the image.",
        epilog=(
            "Lengths take pixels (24 or 24px) or a percentage (3%): --size and --margin are relative "
            "to the image's shorter side, --at X,Y to its width and height. Options in a --config JSON "
            "file use the long names (\"text\", \"style\", \"logo-shape\", ...); flags on the command line win."
        ),
    )
    parser.add_argument("inputs", nargs="+", help="image files or folders")
    out = parser.add_argument_group("output")
    out.add_argument("-o", "--output", type=Path, help="output file (single input only)")
    out.add_argument("--out-dir", type=Path, help="folder for outputs (default: next to each input, named <name>-watermarked)")
    out.add_argument("--format", help="keep (default), png or webp; png and webp are always lossless")
    out.add_argument("--force", action="store_true", help="overwrite existing output files")
    out.add_argument("--preview-dir", type=Path, help="also save a 1:1 crop around each watermark here for checking")
    content = parser.add_argument_group("content")
    content.add_argument("--config", type=Path, help="JSON file with default options (a saved preset)")
    content.add_argument("--text", help='watermark text, e.g. "@handle"; \\n starts a new line')
    content.add_argument("--logo", help="image (PNG with transparency works best) drawn before the text")
    content.add_argument("--logo-shape", help="original (default), circle or rounded; circle suits avatars")
    content.add_argument("--logo-color", help="recolor a one-color logo: a color, or auto to match the text")
    place_group = parser.add_argument_group("placement")
    place_group.add_argument("--position", help=f"{', '.join(POSITIONS)} (default bottom-right); auto picks the calmest corner")
    place_group.add_argument("--at", help="center the watermark on X,Y instead, e.g. 50%%,85%% or 960,540")
    place_group.add_argument("--margin", help="distance from the edges (default 3%%)")
    look = parser.add_argument_group("look")
    look.add_argument("--style", help="shadow (default), glass, pill, outline or plain")
    look.add_argument("--size", help="font size (default 3.2%% of the shorter side, at least 12px)")
    look.add_argument("--font", help="font file path, or the file name of an installed font (default: bundled Inter, system fonts for CJK)")
    look.add_argument("--weight", help="regular, medium, semibold (default), bold, ... or 100-900")
    look.add_argument("--color", help="text color, or auto (default): white or near-black by background")
    look.add_argument("--opacity", help="0-1 for the whole watermark (default depends on --style)")
    look.add_argument("--background", help="plate color for pill and glass, with alpha as #RRGGBBAA; auto by default")
    look.add_argument("--radius", help="plate corner roundness, 0 (square) to 1 (pill, default)")
    look.add_argument("--padding", help="plate padding in em (default 0.5)")
    look.add_argument("--shadow", help="shadow strength 0-1 (0 turns it off)")
    return parser


def merged_values(args: argparse.Namespace) -> dict[str, Any]:
    values = dict(DEFAULTS)
    if args.config:
        values.update(load_config(args.config))
    if args.position is not None and args.at is None:
        # --position on the command line replaces a point saved in the preset.
        values["at"] = None
    for key in CONFIG_KEYS:
        value = getattr(args, key, None)
        if value is not None:
            values[key] = value
    return values


def emit(record: dict[str, Any]) -> None:
    # ASCII escapes keep the JSON readable on non-UTF-8 Windows consoles.
    print(json.dumps(record, ensure_ascii=True, allow_nan=False), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = build_settings(merged_values(args))
        inputs = expand_inputs(args.inputs)
    except WatermarkError as exc:
        parser.error(str(exc))
    if args.output and len(inputs) != 1:
        parser.error("--output works with a single input; use --out-dir for several")
    failures = 0
    written: set[str] = set()
    for path in inputs:
        try:
            emit(watermark_file(path, settings, args.output, args.out_dir, args.force, args.preview_dir, written))
        except (WatermarkError, OSError, Image.DecompressionBombError) as exc:
            failures += 1
            message = str(exc) if isinstance(exc, WatermarkError) else f"{type(exc).__name__}: {exc}"
            emit({"ok": False, "input": str(path), "error": message})
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
