#!/usr/bin/env python3
"""Fat Plate Generator

KLE raw JSON -> clean CAD/STL plate.

The normal switch socket is reconstructed from the supplied socket STL.
Stabilized keys use the supplied stabilizer STL as ONE combined cavity
(stabilizer cutout + switch socket).  The stabilizer cross-section is taken
from the actual STL section and preserved as straight CAD geometry; nothing
is scaled, rounded, resampled or smoothed.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import cadquery as cq
import numpy as np
import trimesh
from shapely.affinity import affine_transform, rotate, scale, translate
from shapely.geometry import Polygon, box, Point
from shapely.ops import unary_union
from shapely.validation import make_valid

VERSION = "0.25"
UNIT = 19.05
FUSE_F_ROW_MAX_GAP_UNITS = 1.75  # gaps from this value upward stay open (key widths)
CORNER_ARC_SEGMENTS_PER_QUARTER = 128
DEFAULT_MARGIN = 1
DEFAULT_STABILIZER_MIN_UNIT = 2.0
DEFAULT_JSON = "kle-jsons/keyboard-layout.json"
DEFAULT_SOCKET = "stl-templates/switch_socket.stl"
DEFAULT_SOCKET_WIDE_CAPS = "stl-templates/switch_socket_wide-caps.stl"
DEFAULT_STABILIZER_2U = "stl-templates/stabilizer_2-00u.stl"
DEFAULT_STABILIZER_3U = "stl-templates/stabilizer_3-00u.stl"
DEFAULT_SPACEBAR_6U_CENTERED = "stl-templates/stabilizer_6-00u_centered.stl"
DEFAULT_SPACEBAR_6U_OFF_CENTERED = "stl-templates/stabilizer_6-00u_off-center.stl"
DEFAULT_SPACEBAR_6_25U_CENTERED = "stl-templates/stabilizer_6-25u_centered.stl"
DEFAULT_SPACEBAR_6_25U_OFF_CENTERED = "stl-templates/stabilizer_6-25u_off-center.stl"
DEFAULT_SPACEBAR_7U_CENTERED = "stl-templates/stabilizer_7-00u_centered.stl"
# Switch position of the spacebar template, as seen from above with the typist
# at the bottom of the plate (x to the right).
SPACEBAR_POSITIONS = ("centered", "off-centered-left", "off-centered-right")
DEFAULT_SPACEBAR_POSITION = "centered"
# What a stepped key (KLE "l": true, for example a stepped Caps Lock) gets:
#   standard   the normal socket, at the centre of the first rectangle (w)
#   wide-caps the wide-caps socket template, at the centre of the second rectangle (w2)
# The plate outline always covers both rectangles.
STEPPED_MODES = ("standard", "wide-caps")
DEFAULT_STEPPED_KEY = "standard"
DEFAULT_OUTPUT = "fat_plate_export.stl"
COLOR_MODES = ("auto", "always", "never")
ORANGE_256 = "\x1b[38;5;208m"
YELLOW = "\x1b[33m"
RESET = "\x1b[0m"
EPS = 0.02
SCRIPT_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Orientation of stabilizer cutouts and of the whole plate
# ---------------------------------------------------------------------------
# 2D linear maps are kept as exact integer tuples (a, b, d, e) meaning
#     x' = a*x + b*y
#     y' = d*x + e*y
# so that rotations by multiples of 90 degrees never introduce float noise.
ROTATION_CHOICES = (0, 90, 180, 270)
ROTATION_MATRICES = {
    0: (1, 0, 0, 1),
    90: (0, -1, 1, 0),      # counter-clockwise, as in math (x right, y up)
    180: (-1, 0, 0, -1),
    270: (0, 1, -1, 0),
}
IDENTITY_MATRIX = ROTATION_MATRICES[0]
MIRROR_X_MATRIX = (-1, 0, 0, 1)  # x -> -x (mirror at the YZ plane)
# y -> -y: the mirror of a stabilizer or spacebar cutout along the long axis of its
# template, in the TEMPLATE's own coordinates (before the base orientation and the
# rotations).  Used only by the stab_mirror_* options.  It has the same numbers as KLE_TO_CAD_MATRIX below, but
# a different meaning: that one converts the KLE frame to the CAD frame for the plate
# outline and the switch centres; this one mirrors one cutout template.
MIRROR_Y_MATRIX = (1, 0, 0, -1)

# Fixed base orientation.  These three constants are the orientation every plate
# gets with all settings at their defaults.  The values were set by the project
# owner after checking exported plates; if the templates are turned in Blender so
# that 0 fits, they can go to 0.  The rotation options of OrientationConfig do not
# replace them: they turn the result ADDITIONALLY (offsets, default 0).
#
# KLE frame (y down, towards the typist) -> CAD frame (y up): the exact flip of y.
# Applies to the plate outline and the switch centres.
KLE_TO_CAD_MATRIX = (1, 0, 0, -1)
# The rotation part of that conversion ("rotate 180 deg, then mirror X" is the same
# as flipping y).  The cutouts get this rotation, never the mirror.
CUTOUT_FRAME_ROTATION = 180
# Base rotation of each cutout class, counter-clockwise about its switch centre
# (see cutout_rotation_class() for the classes).
TEMPLATE_BASE_ROTATION = {"horizontal": 180, "vertical": 90, "spacebar": 180, "wide-caps": 180}


@dataclass(frozen=True)
class OrientationConfig:
    """Central configuration of all orientation-related transformations.

    Every rotation here is an ADDITIONAL rotation (an offset) on top of the fixed
    base orientation (``KLE_TO_CAD_MATRIX``, ``CUTOUT_FRAME_ROTATION``,
    ``TEMPLATE_BASE_ROTATION``).  With all values at their defaults (0, mirror
    off) the plate is exactly the one the project owner checked and approved.

    Frames
    ------
    * KLE frame: x to the right, y DOWN (= towards the typist), as stored in
      the KLE JSON, scaled to mm.
    * Plate frame: the CAD frame (y up) after the whole-plate transform below,
      shifted so that the plate's XY bounding box starts at (0, 0).

    What goes where (see ``build_plate_model``)
    -------------------------------------------
    1. Plate outline and switch centres: ``KLE_TO_CAD_MATRIX`` (the y flip),
       then the additional whole-plate rotation ``global_rotation`` about the
       origin, then a mirror along X if ``global_mirror_x``
       (``global_matrix()`` is this map).
    2. Each cutout: the template as designed (switch centre at the origin) is
       rotated about its switch centre, counter-clockwise seen from above, by
       ``TEMPLATE_BASE_ROTATION[class] + offset``.  The offset of the class is
       ``stab_rotation_horizontal``, ``stab_rotation_vertical``,
       ``stab_rotation_spacebar`` or ``wide_caps_rotation``.
    3. Then the cutout gets the rotation of the whole plate:
       ``global_rotation`` plus ``CUTOUT_FRAME_ROTATION``
       (``plate_rotation_matrix()``).  So ``global_rotation`` turns the finished
       plate: outline, switch centres and cutouts together.  The
       mirror of the whole-plate transform never reaches a cutout: a cutout is
       the template as designed, turned in steps of 90 deg.  There are two
       exceptions, and both are a mirror of the template in ITS OWN coordinates,
       an exact integer matrix applied before the base orientation and the
       rotations (so it holds for every rotation): the left off-centered
       spacebar, which IS the right template mirrored (x -> -x), and the
       stabilizers and the spacebar if the user switches on
       ``stab_mirror_horizontal`` / ``stab_mirror_vertical`` /
       ``stab_mirror_spacebar`` (along the long axis of the template,
       y -> -y, ``MIRROR_Y_MATRIX``).  The wide-caps socket and the normal
       sockets are never mirrored.
    4. Everything is shifted so the plate's bounding box (including margin)
       starts at (0, 0).

    ``stab_mirror_horizontal``, ``stab_mirror_vertical`` and ``stab_mirror_spacebar``
    (default off) mirror the stabilizer cutouts.  Stabilized keys (``KIND_STABILIZED``:
    the 2u and 3u templates) are sorted by the key shape, like the rotation: wider than
    tall (``w > h``) is horizontal, everything else vertical.  The spacebar is
    horizontal, too, so ``stab_mirror_horizontal`` mirrors the horizontal stabilizers
    AND the spacebar.  The rare exception is a spacebar turned by 90 or 270 deg with
    ``stab_rotation_spacebar``: it counts as vertical and follows ``stab_mirror_vertical``.
    ``stab_mirror_spacebar`` REVERSES what that switch does to the spacebar: alone it
    mirrors the spacebar, together with the switch of its direction the spacebar is
    back in its original position (to mirror the horizontal stabilizers but not the
    spacebar, switch both on).  This is not the switch position of the spacebar
    (``spacebar_position``): that mirrors along X and moves the switch, the mirror
    options mirror along the long axis and swap the side of the notches.  The 2u and 3u
    templates and the centered spacebar templates are symmetric left/right and differ
    only in Y, so for them a mirror gives the same cutout as an additional rotation of
    180 deg of the same class.  The off-centered spacebar templates are not symmetric:
    there the mirror keeps the switch on its side, which a rotation would not.

    ``global_transform = False`` skips the whole conversion, including the KLE
    to CAD flip: both whole-plate matrices are the identity (mainly for
    comparison with older output).  The class rotations still apply.

    Base orientation
    ----------------
    horizontal 180, vertical 90, spacebar 180, wide-caps 180; plate frame
    ``CUTOUT_FRAME_ROTATION`` 180 and the y flip.  Horizontal and spacebar
    cutouts then have their long axis along X and the wider side of the cutout
    (the template is about 0.7 mm wider towards -Y) towards the typist (low Y of
    the plate); vertical cutouts have their long axis along Y.  The values were
    chosen by the project owner after checking the exported plate.  Old calls
    that gave the rotations as absolute values: new value = old value minus the
    base rotation of the class, modulo 360 (see the README).

    "Rotate 180 deg, then mirror X" equals "flip KLE y".  That is the
    KLE -> CAD handedness fix and nothing else.
    """

    stab_rotation_horizontal: int = 0
    stab_rotation_vertical: int = 0
    stab_rotation_spacebar: int = 0
    wide_caps_rotation: int = 0
    global_transform: bool = True
    global_rotation: int = 0
    global_mirror_x: bool = False
    stab_mirror_horizontal: bool = False
    stab_mirror_vertical: bool = False
    stab_mirror_spacebar: bool = False

    def __post_init__(self):
        for name in ("stab_rotation_horizontal", "stab_rotation_vertical",
                     "stab_rotation_spacebar", "wide_caps_rotation", "global_rotation"):
            value = getattr(self, name)
            if value not in ROTATION_CHOICES:
                raise ValueError(f"{name} must be one of {ROTATION_CHOICES}, got {value!r}")


@dataclass(frozen=True)
class TemplateSet:
    """The set of STL template paths used to build a plate."""

    socket: Path
    wide_caps: Path
    stabilizer_2u: Path
    stabilizer_3u: Path
    spacebar_6u_centered: Path
    spacebar_6u_off_centered: Path
    spacebar_6_25u_centered: Path
    spacebar_6_25u_off_centered: Path
    spacebar_7u_centered: Path

    def __post_init__(self):
        if self.wide_caps is None:
            object.__setattr__(
                self, "wide_caps",
                Path(self.socket).with_name(Path(DEFAULT_SOCKET_WIDE_CAPS).name),
            )

    @classmethod
    def defaults(cls, base: Path | None = None) -> "TemplateSet":
        base = Path(base) if base is not None else SCRIPT_DIR
        return cls(
            socket=base / DEFAULT_SOCKET,
            wide_caps=base / DEFAULT_SOCKET_WIDE_CAPS,
            stabilizer_2u=base / DEFAULT_STABILIZER_2U,
            stabilizer_3u=base / DEFAULT_STABILIZER_3U,
            spacebar_6u_centered=base / DEFAULT_SPACEBAR_6U_CENTERED,
            spacebar_6u_off_centered=base / DEFAULT_SPACEBAR_6U_OFF_CENTERED,
            spacebar_6_25u_centered=base / DEFAULT_SPACEBAR_6_25U_CENTERED,
            spacebar_6_25u_off_centered=base / DEFAULT_SPACEBAR_6_25U_OFF_CENTERED,
            spacebar_7u_centered=base / DEFAULT_SPACEBAR_7U_CENTERED,
        )

    def spacebar_for(self, size: str, position: str) -> tuple[Path, bool]:
        """Template file and mirror flag for a spacebar switch position.

        There is one off-centered template (the right one).  The left position
        is that template mirrored; ``True`` in the second item says so.  This
        is the only place that maps a position to a file.
        """
        centered = {
            "6u": self.spacebar_6u_centered,
            "6-25u": self.spacebar_6_25u_centered,
            "7u": self.spacebar_7u_centered,
        }
        off_centered = {
            "6u": self.spacebar_6u_off_centered,
            "6-25u": self.spacebar_6_25u_off_centered,
        }
        if size == "7u" and position != "centered":
            raise ValueError("no off-centered template for 7u spacebars")
        mapping = {
            "centered": (centered[size], False),
            "off-centered-left": (off_centered[size], True),
            "off-centered-right": (off_centered[size], False),
        } if position != "centered" else {"centered": (centered[size], False)}
        if position not in mapping:
            raise ValueError(f"spacebar_position must be one of {SPACEBAR_POSITIONS}, got {position!r}")
        return mapping[position]

    def replace(self, **kwargs) -> "TemplateSet":
        return replace(self, **kwargs)


@dataclass(frozen=True)
class Settings:
    """Generator settings combining dimensions, features, orientation and templates."""

    margin: float = float(DEFAULT_MARGIN)
    stabilizer_min_unit: float = DEFAULT_STABILIZER_MIN_UNIT
    spacebar_position: str = DEFAULT_SPACEBAR_POSITION
    stepped_key: str = DEFAULT_STEPPED_KEY
    single_mesh: bool = True
    fuse_f_row: bool = False
    corner_radius: float = 0.0
    edge_fillet: float = 0.0
    edge_chamfer: float = 0.0
    color: str = "auto"
    orientation: OrientationConfig = field(default_factory=OrientationConfig)
    templates: TemplateSet = field(default_factory=TemplateSet.defaults)

    def __post_init__(self):
        if not isinstance(self.margin, (int, float)) or isinstance(self.margin, bool) or not np.isfinite(self.margin) or self.margin < 0:
            raise ValueError(f"margin must be a non-negative number, got {self.margin!r}")
        if not isinstance(self.stabilizer_min_unit, (int, float)) or isinstance(self.stabilizer_min_unit, bool) or not np.isfinite(self.stabilizer_min_unit) or self.stabilizer_min_unit <= 0:
            raise ValueError(f"stabilizer_min_unit must be a positive number, got {self.stabilizer_min_unit!r}")
        if self.spacebar_position not in SPACEBAR_POSITIONS:
            raise ValueError(f"spacebar_position must be one of {SPACEBAR_POSITIONS}, got {self.spacebar_position!r}")
        if self.stepped_key not in STEPPED_MODES:
            raise ValueError(f"stepped_key must be one of {STEPPED_MODES}, got {self.stepped_key!r}")
        if not isinstance(self.single_mesh, bool):
            raise ValueError(f"single_mesh must be a boolean, got {self.single_mesh!r}")
        if not isinstance(self.fuse_f_row, bool):
            raise ValueError(f"fuse_f_row must be a boolean, got {self.fuse_f_row!r}")
        if not isinstance(self.corner_radius, (int, float)) or isinstance(self.corner_radius, bool):
            raise ValueError(f"corner_radius must be a finite non-negative number, got {self.corner_radius!r}")
        if not np.isfinite(self.corner_radius) or self.corner_radius < 0:
            raise ValueError(f"corner_radius must be finite and non-negative, got {self.corner_radius!r}")
        for name in ("edge_fillet", "edge_chamfer"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
            if not np.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative, got {value!r}")
        if self.edge_fillet > 0 and self.edge_chamfer > 0:
            raise ValueError(
                f"edge_fillet and edge_chamfer cannot both be set: "
                f"edge_fillet={self.edge_fillet}, edge_chamfer={self.edge_chamfer}")
        if self.color not in COLOR_MODES:
            raise ValueError(
                f"color must be one of {COLOR_MODES}, got {self.color!r}")
        thickness = PLATE_Z_MAX - PLATE_Z_MIN
        for name in ("edge_fillet", "edge_chamfer"):
            size = getattr(self, name)
            if size >= thickness / 2:
                raise ValueError(
                    f"{name} size {size} mm must be smaller than half the plate thickness "
                    f"{thickness / 2:g} mm")
            if size > 0 and self.corner_radius > 0 and size >= self.corner_radius:
                raise ValueError(
                    f"{name} size {size} mm must be smaller than corner_radius "
                    f"{self.corner_radius:g} mm")
        if not isinstance(self.orientation, OrientationConfig):
            raise ValueError(f"orientation must be an OrientationConfig, got {self.orientation!r}")
        if not isinstance(self.templates, TemplateSet):
            raise ValueError(f"templates must be a TemplateSet, got {self.templates!r}")

    def replace(self, **kwargs) -> "Settings":
        return replace(self, **kwargs)


# ---------------------------------------------------------------------------
# Configuration file (TOML)
# ---------------------------------------------------------------------------
# Every key is optional; what is missing keeps its built-in default.  The
# names are the CLI option names with an underscore instead of a hyphen.  The
# input and output file (--json, --output) are not part of a config file: the
# same config is meant to serve different layouts.
CONFIG_KEYS = {                   # key -> kind of value
    "margin": "number",
    "stabilizer_min_unit": "number",
    "color": "string",
    "single_mesh": "boolean",
    "fuse_f_row": "boolean",
    "corner_radius": "number",
    "edge_fillet": "number",
    "edge_chamfer": "number",
    "spacebar_position": "string",
    "stepped_key": "string",
}
CONFIG_ORIENTATION_KEYS = {
    "stab_rotation_horizontal": "integer",
    "stab_rotation_vertical": "integer",
    "stab_rotation_spacebar": "integer",
    "wide_caps_rotation": "integer",
    "global_transform": "boolean",
    "global_rotation": "integer",
    "global_mirror_x": "boolean",
    "stab_mirror_horizontal": "boolean",
    "stab_mirror_vertical": "boolean",
    "stab_mirror_spacebar": "boolean",
}
CONFIG_TEMPLATE_KEYS = {key: "path" for key in (
    "socket", "wide_caps", "stabilizer_2u", "stabilizer_3u", "spacebar_6u_centered",
    "spacebar_6u_off_centered", "spacebar_6_25u_centered",
    "spacebar_6_25u_off_centered", "spacebar_7u_centered")}
CONFIG_TABLES = {"orientation": CONFIG_ORIENTATION_KEYS, "templates": CONFIG_TEMPLATE_KEYS}
_CONFIG_KIND_TEXT = {"number": "a number", "integer": "an integer", "boolean": "true or false",
                     "string": "a string", "path": "a path (string)"}


def _toml_module():
    """The standard library TOML reader, imported only when a config file is used."""
    try:
        import tomllib
    except ImportError as exc:
        raise ValueError("config files need Python 3.11 or newer "
                         "(the standard library module 'tomllib' is not available)") from exc
    return tomllib


def _config_value(file_name, key, value, kind):
    """``value`` if it has the type ``kind`` (bool is not a number), else a ValueError."""
    if kind == "number":
        valid = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif kind == "integer":
        valid = isinstance(value, int) and not isinstance(value, bool)
    elif kind == "boolean":
        valid = isinstance(value, bool)
    else:                                   # string and path
        valid = isinstance(value, str) and value != ""
    if not valid:
        raise ValueError(f"{file_name}: '{key}' must be {_CONFIG_KIND_TEXT[kind]}, "
                         f"got {value!r} ({type(value).__name__})")
    return value


def _config_table(file_name, name, table, keys):
    """The checked values of one table: unknown keys and wrong types are errors."""
    if not isinstance(table, dict):
        raise ValueError(f"{file_name}: '{name}' must be a table ([{name}]), "
                         f"got {table!r} ({type(table).__name__})")
    unknown = sorted(set(table) - set(keys))
    if unknown:
        raise ValueError(f"{file_name}: unknown key '{name}.{unknown[0]}' "
                         f"(allowed in [{name}]: {', '.join(keys)})")
    return {key: _config_value(file_name, f"{name}.{key}", value, keys[key])
            for key, value in table.items()}


def settings_from_mapping(raw: dict, config_path: Path, base: Settings | None = None) -> Settings:
    """``base`` (default: the built-in defaults) with the values of a parsed config applied.

    Relative template paths are relative to the folder of the config file.  Any
    unknown key, wrong type, invalid value or missing template file is a
    ValueError that names the file, the key and what is expected.
    """
    base = base or Settings()
    config_path = Path(config_path)
    name = config_path.name
    unknown = sorted(set(raw) - set(CONFIG_KEYS) - set(CONFIG_TABLES))
    if unknown:
        allowed = ", ".join([*CONFIG_KEYS, *(f"[{table}]" for table in CONFIG_TABLES)])
        raise ValueError(f"{name}: unknown key '{unknown[0]}' (allowed: {allowed})")

    changes = {key: _config_value(name, key, raw[key], kind)
               for key, kind in CONFIG_KEYS.items() if key in raw}
    if "color" in changes and changes["color"] not in COLOR_MODES:
        raise ValueError(
            f"{name}: 'color' must be one of {COLOR_MODES}, "
            f"got {changes['color']!r}")
    orientation = _config_table(name, "orientation", raw.get("orientation", {}), CONFIG_ORIENTATION_KEYS)
    templates = _config_table(name, "templates", raw.get("templates", {}), CONFIG_TEMPLATE_KEYS)

    folder = config_path.resolve().parent
    for key, value in templates.items():
        path = folder / value                  # an absolute path stays as it is
        if not path.is_file():
            raise ValueError(f"{name}: 'templates.{key}' must name an existing template STL, "
                             f"file not found: {path}")
        templates[key] = path

    try:
        return replace(base, orientation=replace(base.orientation, **orientation),
                       templates=replace(base.templates, **templates), **changes)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc


def load_config(path: Path, base: Settings | None = None) -> Settings:
    """Read a TOML config file; see ``settings_from_mapping`` for the rules."""
    path = Path(path)
    tomllib = _toml_module()
    if not path.is_file():
        raise ValueError(f"config file not found: {path}")
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path.name}: not a valid TOML file: {exc}") from exc
    return settings_from_mapping(raw, path, base)


def matrix_multiply(outer, inner):
    """Linear map that applies ``inner`` first and then ``outer``."""
    a, b, d, e = outer
    ia, ib, id_, ie = inner
    return (a * ia + b * id_, a * ib + b * ie,
            d * ia + e * id_, d * ib + e * ie)


def rotation_matrix(degrees):
    if degrees not in ROTATION_MATRICES:
        raise ValueError(f"Rotation must be one of {ROTATION_CHOICES}, got {degrees!r}")
    return ROTATION_MATRICES[degrees]


def global_matrix(orientation: OrientationConfig):
    """Linear part of the whole-plate transform for outline and switch centres.

    The KLE -> CAD flip first, then the additional rotation ``global_rotation``,
    then the optional mirror X.  The identity if ``global_transform`` is off.
    """
    if not orientation.global_transform:
        return IDENTITY_MATRIX
    m = matrix_multiply(rotation_matrix(orientation.global_rotation), KLE_TO_CAD_MATRIX)
    if orientation.global_mirror_x:
        m = matrix_multiply(MIRROR_X_MATRIX, m)
    return m


def plate_rotation_matrix(orientation: OrientationConfig):
    """Rotation part of the whole-plate transform, without the mirror.

    This is what the cutouts get after their class rotation: the additional
    ``global_rotation`` and the rotation part of the KLE -> CAD conversion
    (``CUTOUT_FRAME_ROTATION``).  They turn with the plate but are never
    mirrored.  The identity if ``global_transform`` is off.
    """
    if not orientation.global_transform:
        return IDENTITY_MATRIX
    return matrix_multiply(rotation_matrix(orientation.global_rotation),
                           rotation_matrix(CUTOUT_FRAME_ROTATION))


def apply_matrix(matrix, x, y):
    a, b, d, e = matrix
    return a * x + b * y, d * x + e * y


def _key_properties():
    """Properties of the next key as they are before a layout sets any of them."""
    return {"w": 1.0, "h": 1.0, "x2": 0.0, "y2": 0.0, "w2": 1.0, "h2": 1.0, "l": False}


def parse_kle(data):
    """Keys of a KLE Raw Data layout, positioned like the Keyboard Layout Editor does.

    The editor is the reference, not this generator:

    * ``rx`` or ``ry`` in a property object sets the current position to
      ``(rx, ry)``; the one that is not given keeps the value set last
      (initially 0).  ``x`` and ``y`` of the object are added afterwards.
      ``r`` alone does not move anything.  Every row starts at ``rx``.
    * ``r``, ``rx`` and ``ry`` are only allowed on the first item of a row
      (anything else raises ``ValueError``).
    * ``w``, ``h``, ``x2``, ``y2``, ``w2``, ``h2``, ``l`` and ``d`` apply to the
      NEXT key and are reset only after a key; several property objects in a row
      before one key add up.  ``w`` also sets ``w2`` and ``h`` also sets ``h2``;
      a ``w2`` / ``h2`` in the same object overrides that.
    * A decal (``"d": true``) is a legend without a key: it is not returned, but
      the position moves on by its width.
    """
    if not isinstance(data, list):
        raise ValueError(
            "Expected KLE Raw Data from Keyboard Layout Editor as a list of rows."
        )

    keys = []
    x = y = 0.0
    rx = ry = 0.0
    r = 0.0
    props = _key_properties()
    decal = False

    for row_index, row in enumerate(data):
        if row_index == 0 and isinstance(row, dict):
            continue
        if not isinstance(row, list):
            raise ValueError(
                "Expected KLE Raw Data from Keyboard Layout Editor; "
                f"row at index {row_index} must be a list."
            )
        for item_index, item in enumerate(row):
            if isinstance(item, dict):
                misplaced = [name for name in ("r", "rx", "ry") if name in item]
                if misplaced and item_index != 0:
                    raise ValueError(
                        f"KLE Raw Data: {', '.join(repr(n) for n in misplaced)} can only be used "
                        f"on the first key of a row (row at index {row_index}).")
                if "r" in item:
                    r = item["r"]
                if "rx" in item or "ry" in item:
                    rx = item.get("rx", rx)
                    ry = item.get("ry", ry)
                    x, y = rx, ry
                x += item.get("x", 0)
                y += item.get("y", 0)
                if "w" in item:
                    props["w"] = props["w2"] = item["w"]
                if "h" in item:
                    props["h"] = props["h2"] = item["h"]
                for name in ("x2", "y2", "w2", "h2"):
                    if name in item:
                        props[name] = item[name]
                if "l" in item:
                    props["l"] = bool(item["l"])                # stepped key (e.g. Caps Lock)
                if "d" in item:
                    decal = bool(item["d"])
                continue

            if not decal:
                keys.append({"label": item, **props, "r": r, "rx": rx, "ry": ry, "x": x, "y": y})
            x += props["w"]
            props = _key_properties()
            decal = False
        x = rx
        y += 1.0
    return keys


def local_key_shape(k):
    a = box(0, 0, k["w"], k["h"])
    b = box(k["x2"], k["y2"],
            k["x2"] + k["w2"], k["y2"] + k["h2"])
    g = unary_union((a, b))
    if abs(k["r"]) > 1e-12:
        g = rotate(g, k["r"],
                   origin=(k["rx"] - k["x"], k["ry"] - k["y"]),
                   use_radians=False)
    return g


def local_key_rectangles(k):
    """The rectangles a key is made of (the key and its second part), in key units."""
    rectangles = [box(0, 0, k["w"], k["h"]),
                  box(k["x2"], k["y2"], k["x2"] + k["w2"], k["y2"] + k["h2"])]
    if abs(k["r"]) > 1e-12:
        rectangles = [rotate(r, k["r"], origin=(k["rx"] - k["x"], k["ry"] - k["y"]),
                             use_radians=False) for r in rectangles]
    return rectangles


def switch_center(k, second=False):
    """Switch centre of a key in mm (KLE frame).

    By default the centre of the first rectangle (x, y, w, h).  With ``second``
    the centre of the second rectangle (x2, y2, w2, h2), which is the wider part
    of a stepped key.
    """
    if second:
        cx = k["x"] + k["x2"] + k["w2"] / 2.0
        cy = k["y"] + k["y2"] + k["h2"] / 2.0
    else:
        cx = k["x"] + k["w"] / 2.0
        cy = k["y"] + k["h"] / 2.0
    if abs(k["r"]) > 1e-12:
        a = math.radians(k["r"])
        dx, dy = cx - k["rx"], cy - k["ry"]
        cx = k["rx"] + dx * math.cos(a) - dy * math.sin(a)
        cy = k["ry"] + dx * math.sin(a) + dy * math.cos(a)
    return cx * UNIT, cy * UNIT


# ---------------------------------------------------------------------------
# Template STLs
# ---------------------------------------------------------------------------
# Every template is a plate cell with the cutout in it.  The outer size of each
# template is fixed (TEMPLATE_WIDTH_UNITS / TEMPLATE_BOUNDING_BOXES, PLATE_Z_MIN/MAX) so that new
# templates can be designed against it.  The bounding box is only CHECKED: a
# deviation produces a warning and never changes the geometry.  Only the
# contour of the cutout is read from the STL; the outer rim of a closed cell
# (see RIM_TOLERANCE) is ignored, an open shell has none.  Socket, stabilizer and
# spacebar are read and built the same way.
PLATE_Z_MIN = -5.0
PLATE_Z_MAX = 1.2
# All template cells are a whole number of key units wide (a quarter-unit step for 1.75 u and 6.25 u) and exactly 1 u deep.
TEMPLATE_WIDTH_UNITS = {
    "socket": 1,
    "wide-caps": 1.75,
    "stabilizer-2u": 2,
    "stabilizer-3u": 3,
    "spacebar-6u": 6,
    "spacebar-6-25u": 6.25,
    "spacebar-7u": 7,
}
TEMPLATE_BOUNDING_BOXES = {
    kind: (width_units * UNIT, UNIT)
    for kind, width_units in TEMPLATE_WIDTH_UNITS.items()
}
BOUNDING_BOX_TOLERANCE = 0.001   # mm; only decides whether a warning is printed
# STL stores float32, so one horizontal plane shows up with slightly different
# z values (about 1e-7 mm).  Values closer than LEVEL_TOLERANCE are the same plane.
# This only finds the planes; no coordinate is changed.
LEVEL_TOLERANCE = 1e-6           # mm
# Contour points computed from neighbouring triangles are the same point if they
# agree to floating point noise.  Only used to join them; no coordinate is changed.
POINT_TOLERANCE = 1e-9           # mm
# A template may be an open shell or a closed cell with outer walls.  In a closed
# cell every layer has one more contour: the outer wall, which runs along the
# boundary of the whole template and encloses the cutout.  A contour is that rim
# if its bounding box agrees with the XY extent of the whole mesh on all four sides
# within RIM_TOLERANCE (the STL stores float32, so exact walls agree to about 1e-7)
# and it encloses another contour.  The rim is left out; nothing is changed.
RIM_TOLERANCE = 1e-6             # mm
# The triangles of a flat wall leave contour points in the middle of the wall.
# They are no corners and would slide along the wall between two heights, so
# they are dropped.  Douglas-Peucker guarantees that every dropped point lies
# within FLAT_WALL_TOLERANCE of the straight wall that remains, so the shape
# changes by at most this much (50 nm).  The current templates carry about
# 20 nm of noise on such points; for exact templates this can go down to 1e-9.
FLAT_WALL_TOLERANCE = 5e-5       # mm
# A defect of the mesh (for example a step of half a micron whose triangles run
# slantwise) can make two corners fall together inside a layer.  The tolerance is
# then raised step by step, at most by these factors, until the layer can be
# lofted; every raise is reported as a warning with the tolerance that was used.
FLAT_WALL_RELAXATIONS = (10, 100)
MIN_CORNER_DISTANCE = 1e-6       # mm; closer corners cannot be lofted
# If even that does not help but the walls of the layer hardly move between its
# two ends (by less than STRAIGHT_LAYER_TOLERANCE at most: a template whose walls
# lean by a micron), the layer is built as a straight prism from its section at
# half height, and a warning says by how much the walls lean.  A layer whose walls
# really move (a slope) is never straightened: that is an error.
STRAIGHT_LAYER_TOLERANCE = 5e-3  # mm


class TemplateError(ValueError):
    """A template STL cannot be used as a cutter."""


@dataclass
class Ring:
    """One closed contour of a layer, given as the mesh edges its vertices lie on.

    ``lines[i]`` holds the two end points (x, y, z) of the mesh edge of vertex i.
    Evaluating the lines at a height gives the contour at that height, so a
    slanted wall stays exactly slanted, and the vertex order is the same at
    every height (which is what a loft between two heights needs).
    """

    lines: np.ndarray            # shape (N, 2, 3)

    def at(self, z):
        p0, p1 = self.lines[:, 0], self.lines[:, 1]
        t = (z - p0[:, 2]) / (p1[:, 2] - p0[:, 2])
        return p0[:, :2] + t[:, None] * (p1[:, :2] - p0[:, :2])


@dataclass
class Layer:
    z0: float
    z1: float
    rings: list


@dataclass
class Template:
    path: Path
    kind: str
    bounds: np.ndarray           # exact bounds of the STL, shape (2, 3)
    layers: list
    warnings: list               # readable problems found while reading

    @property
    def vertex_count(self):
        return sum(len(r.lines) for layer in self.layers for r in layer.rings)


def _exact_mesh(path: Path):
    """Read an STL; vertices are merged only where they are exactly equal."""
    if not path.is_file():
        raise TemplateError(f"template STL not found: {path}")
    mesh = trimesh.load(path, force="mesh", process=False)
    if mesh.is_empty or len(mesh.faces) == 0:
        raise TemplateError(f"{path.name}: the template STL is empty")
    vertices, inverse = np.unique(np.asarray(mesh.vertices, dtype=float),
                                  axis=0, return_inverse=True)
    faces = inverse.reshape(-1)[np.asarray(mesh.faces)]
    faces = faces[[len(set(f)) == 3 for f in faces.tolist()]]
    return vertices, faces, np.array([vertices.min(axis=0), vertices.max(axis=0)])


def _levels(z_values):
    """Heights of the horizontal planes of a template (see LEVEL_TOLERANCE)."""
    groups = [[float(z)] for z in np.unique(z_values)[:1]]
    for z in np.unique(z_values)[1:]:
        if z - groups[-1][-1] <= LEVEL_TOLERANCE:
            groups[-1].append(float(z))
        else:
            groups.append([float(z)])
    return [sum(g) / len(g) for g in groups]


def _corner_indices(points, tolerance):
    """Indices of the corners of a closed polygon.

    All other points lie within ``tolerance`` of the straight line between the
    corners next to them (Douglas-Peucker on both halves of the ring, starting
    from two points that are certainly corners: the extreme ones).
    """
    count = len(points)
    first = int(np.argmax(np.hypot(*(points - points.mean(axis=0)).T)))
    second = int(np.argmax(np.hypot(*(points - points[first]).T)))
    keep = {first, second}

    def stretch(i, j):
        return [(i + k) % count for k in range(((j - i) % count) + 1)]

    stack = [stretch(first, second), stretch(second, first)]
    while stack:
        path = stack.pop()
        if len(path) < 3:
            continue
        start, end = points[path[0]], points[path[-1]]
        direction = end - start
        length = float(np.hypot(*direction))
        offsets = points[path[1:-1]] - start
        distance = np.abs(direction[0] * offsets[:, 1] - direction[1] * offsets[:, 0]) / length
        worst = int(np.argmax(distance))
        if distance[worst] > tolerance:
            split = worst + 1
            keep.add(path[split])
            stack.append(path[:split + 1])
            stack.append(path[split:])
    return sorted(keep, key=lambda index: (index - first) % count)


def _ring_is_clean(ring, z_lo, z_hi):
    """No two neighbouring corners fall together at either end of the layer."""
    for z in (z_lo, z_hi):
        points = ring.at(z)
        if np.hypot(*(points - np.roll(points, -1, axis=0)).T).min() < MIN_CORNER_DISTANCE:
            return False
    return True


def _wall_movement(ring, z_lo, z_hi):
    """Largest distance the walls of a contour move between two heights."""
    lower = Polygon(ring.at(z_lo)).buffer(0).boundary
    upper = Polygon(ring.at(z_hi)).buffer(0).boundary
    return float(lower.hausdorff_distance(upper))


def _rim_indices(polygons, vertices):
    """Indices of the contours of a layer that are the outer wall of a closed cell.

    A contour is the rim if its bounding box agrees with the XY extent of the
    whole template mesh (``vertices``) on all four sides within RIM_TOLERANCE and
    it encloses at least one other contour of the layer.  A contour that fills the
    whole extent but encloses nothing is a cutout and is not returned.
    """
    low, high = vertices[:, :2].min(axis=0), vertices[:, :2].max(axis=0)
    rim = []
    for i, polygon in enumerate(polygons):
        x0, y0, x1, y1 = polygon.bounds
        spans_cell = (abs(x0 - low[0]) <= RIM_TOLERANCE and abs(y0 - low[1]) <= RIM_TOLERANCE
                      and abs(x1 - high[0]) <= RIM_TOLERANCE and abs(y1 - high[1]) <= RIM_TOLERANCE)
        if spans_cell and any(i != j and polygon.contains(other)
                              for j, other in enumerate(polygons)):
            rim.append(i)
    return rim


def _interval_rings(vertices, faces, z_lo, z_hi, name):
    """Closed contours of the template between two neighbouring levels.

    Between two levels no vertex lies inside, so every wall is a planar strip
    from the lower to the upper level.  The contour is read halfway up and
    chained through the mesh edges it crosses.  The outer wall of a closed cell
    (see ``_rim_indices``) is left out without a warning.  Returns
    ``(rings, dangling, relaxed, straightened)``; ``dangling`` lists contour points
    that belong to no closed contour (a mesh defect), which are left out.
    """
    z_mid = 0.5 * (z_lo + z_hi)
    z = vertices[:, 2]
    positions, lines = [], []

    def node(point, edge):
        for k, q in enumerate(positions):
            if abs(point[0] - q[0]) <= POINT_TOLERANCE and abs(point[1] - q[1]) <= POINT_TOLERANCE:
                return k
        positions.append(point)
        lines.append(np.array([vertices[edge[0]], vertices[edge[1]]]))
        return len(positions) - 1

    adjacency = {}
    for face in faces:
        crossings = []
        for i, j in ((face[0], face[1]), (face[1], face[2]), (face[2], face[0])):
            if (z[i] < z_mid < z[j]) or (z[j] < z_mid < z[i]):
                t = (z_mid - z[i]) / (z[j] - z[i])
                crossings.append(node(vertices[i, :2] + t * (vertices[j, :2] - vertices[i, :2]), (i, j)))
        if len(crossings) == 2 and crossings[0] != crossings[1]:
            a, b = crossings
            adjacency.setdefault(a, set()).add(b)
            adjacency.setdefault(b, set()).add(a)

    dangling = []
    changed = True
    while changed:
        changed = False
        for n in [n for n, nb in adjacency.items() if len(nb) < 2]:
            if n not in adjacency:
                continue
            dangling.append(positions[n])
            for m in adjacency[n]:
                adjacency[m].discard(n)
            del adjacency[n]
            changed = True

    for n, neighbours in adjacency.items():
        if len(neighbours) != 2:
            x, y = positions[n]
            raise TemplateError(
                f"{name}: the contour branches at x={x:.6f}, y={y:.6f} "
                f"(z={z_mid:.4f}); the template mesh is ambiguous there")

    orders, seen = [], set()
    for start in adjacency:
        if start in seen:
            continue
        order, previous, current = [], None, start
        while True:
            order.append(current)
            seen.add(current)
            first, second = sorted(adjacency[current])
            following = first if first != previous else second
            previous, current = current, following
            if current == start:
                break
        orders.append(order)

    polygons_found = [Polygon([positions[n] for n in order]) for order in orders]
    rim = set(_rim_indices(polygons_found, vertices))
    if rim:
        orders = [order for i, order in enumerate(orders) if i not in rim]
        polygons_found = [polygon for i, polygon in enumerate(polygons_found) if i not in rim]
    for i, outer in enumerate(polygons_found):
        for j, inner in enumerate(polygons_found):
            if i != j and outer.contains(inner):
                raise TemplateError(
                    f"{name}: nested contours at z={z_mid:.4f} are not supported "
                    "(a contour inside another one)")
    rings, relaxed, straightened = [], [], []
    for order in orders:
        points = np.array([positions[n] for n in order])
        for factor in (1,) + FLAT_WALL_RELAXATIONS:
            tolerance = FLAT_WALL_TOLERANCE * factor
            corners = _corner_indices(points, tolerance)
            ring = Ring(np.array([lines[order[i]] for i in corners]))
            if len(corners) >= 3 and _ring_is_clean(ring, z_lo, z_hi):
                break
        else:
            moved = _wall_movement(Ring(np.array([lines[n] for n in order])), z_lo, z_hi)
            if moved > STRAIGHT_LAYER_TOLERANCE:
                raise TemplateError(
                    f"{name}: corners of a slanted contour between z={z_lo:.4f} and z={z_hi:.4f} "
                    "fall together inside the layer and the layer cannot be lofted; check the template")
            tolerance = FLAT_WALL_TOLERANCE * FLAT_WALL_RELAXATIONS[-1]
            corners = _corner_indices(points, tolerance)
            ring = Ring(np.array([[[*positions[order[i]], z_lo], [*positions[order[i]], z_hi]]
                                  for i in corners]))
            straightened.append(moved)
            factor = 1
        if factor > 1:
            relaxed.append(tolerance)
        rings.append(ring)
    return rings, dangling, relaxed, straightened


def _bounding_box_warnings(name, kind, bounds):
    spec_x, spec_y = TEMPLATE_BOUNDING_BOXES[kind]
    width_units = TEMPLATE_WIDTH_UNITS[kind]
    extents = bounds[1] - bounds[0]
    problems = []
    for axis, label, spec, units in (
        (0, "x", spec_x, width_units),
        (1, "y", spec_y, 1),
    ):
        deviation = abs(extents[axis] - spec)
        if deviation > BOUNDING_BOX_TOLERANCE:
            problems.append(f"{name}: bounding box {label} is {extents[axis]:.4f} mm, the fixed "
                            f"size is {spec:.4f} mm ({units:g} u) (off by {deviation:.4f} mm)")
    for value, spec, label in ((bounds[0][2], PLATE_Z_MIN, "bottom"), (bounds[1][2], PLATE_Z_MAX, "top")):
        deviation = abs(value - spec)
        if deviation > BOUNDING_BOX_TOLERANCE:
            problems.append(f"{name}: bounding box {label} is at z={value:.4f} mm, the fixed value "
                            f"is {spec} mm (off by {deviation:.4f} mm)")
    return problems


def load_template(path, kind):
    """Read a template STL (kind: socket, stabilizer or spacebar).

    The cutout is described layer by layer between the horizontal planes of the
    mesh.  Nothing is rounded, simplified or left out silently: every contour
    of every layer is kept, and defects of the mesh and deviations from the
    fixed bounding box are returned as ``Template.warnings``.
    """
    path = Path(path)
    vertices, faces, bounds = _exact_mesh(path)
    levels = _levels(vertices[:, 2])
    found, warnings = [], []
    for z_lo, z_hi in zip(levels[:-1], levels[1:]):
        rings, dangling, relaxed, straightened = _interval_rings(
            vertices, faces, z_lo, z_hi, path.name)
        found.append((z_lo, z_hi, rings))
        if straightened:
            warnings.append(
                f"{path.name}: between z={z_lo:.4f} and z={z_hi:.4f} the walls of {len(straightened)} "
                f"contour(s) lean or twist by up to {max(straightened) * 1000:.1f} um (a defect of the "
                "template); the layer was built as a straight prism from its section at half height")
        if relaxed:
            warnings.append(
                f"{path.name}: between z={z_lo:.4f} and z={z_hi:.4f} corners of the mesh fall together "
                f"inside the layer (a defect of the template); {len(relaxed)} contour(s) were simplified "
                f"with a tolerance of {max(relaxed) * 1000:.1f} um instead of {FLAT_WALL_TOLERANCE * 1000:.2f} um")
        if dangling:
            x, y = dangling[0]
            warnings.append(
                f"{path.name}: {len(dangling)} dangling contour point(s) between z={z_lo:.4f} and "
                f"z={z_hi:.4f} were left out (first at x={x:.6f}, y={y:.6f}); the mesh is not closed there")
    while found and not found[0][2]:
        found.pop(0)
    while found and not found[-1][2]:
        found.pop()
    if not found:
        raise TemplateError(f"{path.name}: no cutout contour found")
    if any(not rings for _, _, rings in found):
        raise TemplateError(f"{path.name}: a layer without a contour lies between two layers with one")
    warnings += _bounding_box_warnings(path.name, kind, bounds)
    return Template(path, kind, bounds, [Layer(a, b, r) for a, b, r in found], warnings)


def polygon_wires(poly):
    outer = (cq.Workplane("XY")
             .polyline(list(poly.exterior.coords)[:-1])
             .close().wire().val())
    holes = [(cq.Workplane("XY")
              .polyline(list(r.coords)[:-1])
              .close().wire().val())
             for r in poly.interiors]
    return outer, holes


def rounded_ring_wire(ring, radius):
    segments, _, _ = rounded_ring_segments(ring, radius)
    edges = []
    for segment in segments:
        if segment["type"] == "line":
            edges.append(cq.Edge.makeLine(
                cq.Vector(*segment["start"], 0),
                cq.Vector(*segment["end"], 0)))
        else:
            edges.append(cq.Edge.makeThreePointArc(
                cq.Vector(*segment["start"], 0),
                cq.Vector(*segment["middle"], 0),
                cq.Vector(*segment["end"], 0)))
    if not edges:
        raise RuntimeError("Rounded ring has no segments.")
    return cq.Wire.assembleEdges(edges)


def rounded_polygon_wires(poly, radius):
    outer = rounded_ring_wire(poly.exterior, radius)
    holes = [rounded_ring_wire(ring, radius) for ring in poly.interiors]
    return outer, holes


def face(poly):
    outer, holes = polygon_wires(poly)
    return cq.Face.makeFromWires(outer, holes)


def polygons(geom):
    if geom.geom_type == "Polygon":
        return [geom]
    if geom.geom_type == "MultiPolygon":
        return list(geom.geoms)
    raise ValueError(f"Unexpected polygon geometry: {geom.geom_type}")


def _ring_points(ring):
    if hasattr(ring, "coords"):
        points = [(float(p[0]), float(p[1])) for p in ring.coords]
    else:
        points = [(float(p[0]), float(p[1])) for p in ring]
    if len(points) > 1 and points[0] == points[-1]:
        points.pop()
    return points


def rounded_ring_segments(ring, radius):
    """Return exact line/arc segments and corner-trimming statistics for one ring."""
    points = _ring_points(ring)
    if len(points) < 3 or radius <= 1e-12:
        return ([{"type": "line", "start": p, "end": q}
                 for p, q in zip(points, points[1:] + points[:1])],
                0, radius)

    n = len(points)
    incoming, outgoing, turns, straight = [], [], [], []
    for i, vertex in enumerate(points):
        prev = points[i - 1]
        nxt = points[(i + 1) % n]
        u_in_raw = (vertex[0] - prev[0], vertex[1] - prev[1])
        u_out_raw = (nxt[0] - vertex[0], nxt[1] - vertex[1])
        lin = math.hypot(*u_in_raw)
        lout = math.hypot(*u_out_raw)
        if lin <= 1e-12 or lout <= 1e-12:
            incoming.append((0.0, 0.0))
            outgoing.append((0.0, 0.0))
            turns.append(0.0)
            straight.append(True)
            continue
        u_in = (u_in_raw[0] / lin, u_in_raw[1] / lin)
        u_out = (u_out_raw[0] / lout, u_out_raw[1] / lout)
        dot = max(-1.0, min(1.0, u_in[0] * u_out[0] + u_in[1] * u_out[1]))
        cross = u_in[0] * u_out[1] - u_in[1] * u_out[0]
        turn = math.atan2(cross, dot)
        incoming.append(u_in)
        outgoing.append(u_out)
        turns.append(turn)
        straight.append(abs(turn) <= 1e-9 or abs(math.pi - abs(turn)) <= 1e-9)

    tangent_lengths = [
        0.0 if straight[i] else radius / math.tan(max(abs(turns[i]) / 2.0, 1e-12))
        for i in range(n)
    ]
    edge_scales = [1.0] * n
    for i in range(n):
        nxt = (i + 1) % n
        edge_length = math.hypot(points[nxt][0] - points[i][0],
                                 points[nxt][1] - points[i][1])
        tangent_sum = tangent_lengths[i] + tangent_lengths[nxt]
        if tangent_sum > edge_length + 1e-9:
            edge_scales[i] = min(edge_scales[i],
                                 edge_length / tangent_sum if tangent_sum > 1e-12 else 0.0)

    scales = [min(edge_scales[i - 1], edge_scales[i]) for i in range(n)]
    arcs = {}
    min_effective = radius
    for i, vertex in enumerate(points):
        if straight[i]:
            continue
        effective_radius = radius * scales[i]
        min_effective = min(min_effective, effective_radius)
        tangent = effective_radius / math.tan(max(abs(turns[i]) / 2.0, 1e-12))
        u_in = incoming[i]
        u_out = outgoing[i]
        p1 = (vertex[0] - tangent * u_in[0], vertex[1] - tangent * u_in[1])
        p2 = (vertex[0] + tangent * u_out[0], vertex[1] + tangent * u_out[1])
        left_in = (-u_in[1], u_in[0])
        center = None
        for sign in (1.0, -1.0):
            candidate = (p1[0] + sign * effective_radius * left_in[0],
                         p1[1] + sign * effective_radius * left_in[1])
            if abs(math.hypot(p2[0] - candidate[0], p2[1] - candidate[1])
                   - effective_radius) <= 1e-9:
                center = candidate
                break
        if center is None:
            center = ((p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0)
        a1 = math.atan2(p1[1] - center[1], p1[0] - center[0])
        a2 = math.atan2(p2[1] - center[1], p2[0] - center[0])
        delta = (a2 - a1 + math.pi) % (2 * math.pi) - math.pi
        middle_angle = a1 + delta / 2.0
        middle = (center[0] + effective_radius * math.cos(middle_angle),
                  center[1] + effective_radius * math.sin(middle_angle))
        arcs[i] = {"type": "arc", "start": p1, "middle": middle, "end": p2,
                   "center": center, "radius": effective_radius}

    truncated_count = sum(1 for i in range(n) if i in arcs and scales[i] < 1.0 - 1e-12)
    first_index = min(arcs)
    ordered = [arcs[first_index]]
    current = arcs[first_index]["end"]
    for step in range(1, n):
        i = (first_index + step) % n
        arc = arcs.get(i)
        next_i = (i + 1) % n
        if arc is not None:
            if math.hypot(current[0] - arc["start"][0],
                          current[1] - arc["start"][1]) > 1e-9:
                ordered.append({"type": "line", "start": current, "end": arc["start"]})
            ordered.append(arc)
            current = arc["end"]
        else:
            line_end = points[next_i]
            if next_i in arcs:
                line_end = arcs[next_i]["start"]
            if math.hypot(current[0] - line_end[0],
                          current[1] - line_end[1]) > 1e-9:
                ordered.append({"type": "line", "start": current, "end": line_end})
            current = line_end

    first_start = arcs[first_index]["start"]
    if math.hypot(current[0] - first_start[0],
                  current[1] - first_start[1]) > 1e-9:
        ordered.append({"type": "line", "start": current, "end": first_start})

    return ordered, truncated_count, (min_effective if truncated_count else radius)


def round_ring(ring, radius):
    segments, _, _ = rounded_ring_segments(ring, radius)
    return segments


def round_polygon_ring(ring, radius):
    return round_ring(ring, radius)


def _sample_arc(segment):
    p0 = segment["start"]
    pc = segment["center"]
    p1 = segment["end"]
    a0 = math.atan2(p0[1] - pc[1], p0[0] - pc[0])
    a1 = math.atan2(p1[1] - pc[1], p1[0] - pc[0])
    delta = (a1 - a0 + math.pi) % (2 * math.pi) - math.pi
    radius = segment["radius"]
    count = max(1, int(round(CORNER_ARC_SEGMENTS_PER_QUARTER * abs(delta) / (math.pi / 2))))
    points = [p0]
    for i in range(1, count + 1):
        angle = a0 + delta * i / count
        points.append((pc[0] + radius * math.cos(angle),
                       pc[1] + radius * math.sin(angle)))
    return points


def round_shapely_polygon(poly, radius):
    if radius <= 1e-12:
        return poly

    def ring_to_polygon_points(ring):
        points = []
        segments, _, _ = rounded_ring_segments(ring, radius)
        for segment in segments:
            if segment["type"] == "line":
                if not points:
                    points.append(segment["start"])
                if math.hypot(points[-1][0] - segment["end"][0],
                              points[-1][1] - segment["end"][1]) > 1e-9:
                    points.append(segment["end"])
            else:
                sampled = _sample_arc(segment)
                if not points:
                    points.append(sampled[0])
                for point in sampled[1:]:
                    if math.hypot(points[-1][0] - point[0], points[-1][1] - point[1]) > 1e-9:
                        points.append(point)
        if points and points[-1] != points[0]:
            points.append(points[0])
        return points

    raw = Polygon(ring_to_polygon_points(poly.exterior),
                  [ring_to_polygon_points(ring) for ring in poly.interiors])
    if raw.is_valid:
        return raw
    repaired = make_valid(raw)
    if repaired.geom_type == "Polygon":
        return repaired
    if repaired.geom_type in {"MultiPolygon", "GeometryCollection"}:
        valid_parts = [part for part in polygons(repaired)
                       if part.geom_type == "Polygon"] if repaired.geom_type != "GeometryCollection" else [
            part for part in repaired.geoms if part.geom_type == "Polygon"
        ]
        if valid_parts:
            return unary_union(valid_parts)
    raise RuntimeError("The rounded plate polygon could not be made valid.")


def round_shapely_footprint(footprint, radius):
    if radius <= 1e-12:
        return footprint
    return unary_union([
        round_shapely_polygon(poly, radius)
        for poly in polygons(footprint)
    ])


def ring_rounding_stats(ring, radius):
    _, truncated, minimum = rounded_ring_segments(ring, radius)
    return truncated, minimum


def gap_bridges(rectangles, max_gap=None):
    """Rectangles that fill the space between keys that face each other.

    Two keys face each other if one lies to the right of (or above) the other
    and their extents overlap along the other axis.  The bridge spans the
    whole space between them, over the overlap.  With ``max_gap`` only gaps
    strictly smaller than that distance are closed.
    """
    boxes = [r.bounds for r in rectangles]
    bridges = []
    for i, (ax0, ay0, ax1, ay1) in enumerate(boxes):
        for j, (bx0, by0, bx1, by1) in enumerate(boxes):
            if i == j:
                continue
            low, high = max(ay0, by0), min(ay1, by1)
            horizontal_gap = bx0 - ax1
            if (horizontal_gap > 1e-9 and high - low > 1e-9
                    and (max_gap is None or horizontal_gap < max_gap - 1e-9)):
                bridges.append(box(ax1, low, bx0, high))
            low, high = max(ax0, bx0), min(ax1, bx1)
            vertical_gap = by0 - ay1
            if (vertical_gap > 1e-9 and high - low > 1e-9
                    and (max_gap is None or vertical_gap < max_gap - 1e-9)):
                bridges.append(box(low, ay1, high, by0))
    return bridges


TOP_ROW_TOLERANCE = 1e-9         # key units; keys whose KLE y differs by less are in one row
ROTATION_TOLERANCE = 1e-9        # degrees; a rotation below this counts as no rotation


def top_row_keys(keys):
    """The keys of the top row of a layout (the F-row of a 100% layout).

    These are all keys without rotation whose KLE ``y`` equals the smallest
    ``y`` among the unrotated keys.  Rotated keys are never part of the row, and
    a layout without any unrotated key has no top row (an empty list).  This
    works in the KLE frame, before the whole-plate transform, and needs no CAD.
    """
    unrotated = [k for k in keys if abs(k["r"]) < ROTATION_TOLERANCE]
    if not unrotated:
        return []
    top = min(k["y"] for k in unrotated)
    return [k for k in unrotated if abs(k["y"] - top) <= TOP_ROW_TOLERANCE]


def open_top_row_gaps(keys, matrix):
    a, b, d, e = matrix
    rectangles = []
    for key in top_row_keys(keys):
        for rect in local_key_rectangles(key):
            placed = translate(rect, xoff=key["x"], yoff=key["y"])
            placed = scale(placed, xfact=UNIT, yfact=UNIT, origin=(0, 0))
            rectangles.append(affine_transform(placed, [a, b, d, e, 0, 0]))

    max_gap = FUSE_F_ROW_MAX_GAP_UNITS * UNIT
    open_gaps = set()
    horizontal = sorted(rectangles, key=lambda rect: (rect.bounds[0], rect.bounds[1]))
    for i, left in enumerate(horizontal):
        lx0, ly0, lx1, ly1 = left.bounds
        for right in horizontal[i + 1:]:
            rx0, ry0, rx1, ry1 = right.bounds
            if rx0 >= lx1 - 1e-9:
                low, high = max(ly0, ry0), min(ly1, ry1)
                gap = rx0 - lx1
                if high - low > 1e-9 and gap >= max_gap - 1e-9:
                    open_gaps.add((lx1, rx0, low, high))
                break

    vertical = sorted(rectangles, key=lambda rect: (rect.bounds[1], rect.bounds[0]))
    for i, below in enumerate(vertical):
        bx0, by0, bx1, by1 = below.bounds
        for above in vertical[i + 1:]:
            ax0, ay0, ax1, ay1 = above.bounds
            if ay0 >= by1 - 1e-9:
                low, high = max(bx0, ax0), min(bx1, ax1)
                gap = ay0 - by1
                if high - low > 1e-9 and gap >= max_gap - 1e-9:
                    open_gaps.add((by1, ay0, low, high))
                break
    return open_gaps


def plate_footprint(keys, matrix, margin, single_mesh=False, fuse_top_row=False, corner_radius=0.0):
    """Outline of the plate: the keys grown by ``margin`` (before the shift to (0, 0)).

    With ``single_mesh`` the space between keys that face each other is filled
    first (``gap_bridges``); whatever is still separate or enclosed afterwards is
    joined by ``connect_footprint``.

    With ``fuse_top_row`` the same bridges are added, but only between the
    rectangles of the keys of the top row (``top_row_keys``), so that row becomes
    one strip and nothing else is connected to it.  ``single_mesh`` already
    connects everything, so ``fuse_top_row`` changes nothing then.
    """
    a, b, d, e = matrix

    def place(shape, k):
        shape = translate(shape, xoff=k["x"], yoff=k["y"])
        shape = scale(shape, xfact=UNIT, yfact=UNIT, origin=(0, 0))
        return affine_transform(shape, [a, b, d, e, 0, 0])

    shapes = [place(local_key_shape(k), k) for k in keys]
    if single_mesh:
        shapes += gap_bridges([place(r, k) for k in keys for r in local_key_rectangles(k)])
    elif fuse_top_row:
        top_rectangles = [
            place(rect, key)
            for key in top_row_keys(keys)
            for rect in local_key_rectangles(key)
        ]
        open_gaps = open_top_row_gaps(keys, matrix)
        if open_gaps:
            shapes += gap_bridges(
                top_rectangles,
                max_gap=FUSE_F_ROW_MAX_GAP_UNITS * UNIT,
            )
        else:
            shapes += gap_bridges(top_rectangles)
    footprint = unary_union(shapes).buffer(margin, join_style=2)
    footprint = connect_footprint(footprint) if single_mesh else footprint
    return round_shapely_footprint(footprint, corner_radius) if corner_radius > 1e-12 else footprint


def connect_footprint(footprint):
    """Return the plate outline as ONE polygon without voids.

    The gaps between separated parts are closed by a morphological closing
    (grow, then shrink, both with mitre joins) with the smallest radius that
    joins all parts: half of the longest link of the shortest tree through the
    parts.  Gaps and notches narrower than twice that radius are filled;
    everywhere else the outline stays exactly where it was.  Voids that are
    enclosed by the outline are filled as well.  The key cutouts are not part of
    the outline; they are cut out of the plate afterwards.
    """
    parts = polygons(footprint)
    closed = footprint
    if len(parts) > 1:
        linked, longest = {0}, 0.0
        while len(linked) < len(parts):
            distance, nearest = min((parts[i].distance(parts[j]), j)
                                    for i in linked for j in range(len(parts)) if j not in linked)
            longest = max(longest, distance)
            linked.add(nearest)
        # A hair more than half of the longest gap: parts that are exactly as far
        # apart as the longest link would only touch, and floating point noise
        # decides whether they merge.
        radius = longest / 2.0 * (1.0 + 1e-6)
        for _ in range(50):
            closed = footprint.buffer(radius, join_style=2).buffer(-radius, join_style=2)
            if closed.geom_type == "Polygon":
                break
            radius *= 1.0001
        else:
            raise RuntimeError("The plate outline could not be joined into one piece.")
    return Polygon(closed.exterior)


def extruded_footprint(footprint, z, height, corner_radius=0.0):
    solids = []
    for poly in polygons(footprint):
        if corner_radius <= 1e-12:
            cad_face = face(poly)
        else:
            outer, holes = rounded_polygon_wires(poly, corner_radius)
            cad_face = cq.Face.makeFromWires(outer, holes)
        solids.append(cq.Solid.extrudeLinear(
            cad_face, cq.Vector(0, 0, height)
        ).located(cq.Location(cq.Vector(0, 0, z))))
    if not solids:
        raise RuntimeError("Plate footprint is empty.")
    return solids[0] if len(solids) == 1 else cq.Compound.makeCompound(solids)


def horizontal_outer_edges(solid):
    found = []
    for edge in solid.Edges():
        try:
            start = edge.startPoint()
            end = edge.endPoint()
        except Exception:
            continue
        if abs(float(start.z) - float(end.z)) <= 1e-6:
            z = float(start.z)
            if abs(z - PLATE_Z_MIN) <= 1e-6 or abs(z - PLATE_Z_MAX) <= 1e-6:
                found.append(edge)
    return found


def apply_edge_treatment(plate, settings):
    size = settings.edge_fillet if settings.edge_fillet > 0 else settings.edge_chamfer
    if size <= 1e-12:
        return plate, False
    edges = horizontal_outer_edges(plate)
    if not edges:
        raise ValueError(
            f"No horizontal outer plate edges found for edge "
            f"{'fillet' if settings.edge_fillet > 0 else 'chamfer'} "
            f"size {size:g} mm")
    kind = "fillet" if settings.edge_fillet > 0 else "chamfer"
    try:
        if kind == "fillet":
            return plate.fillet(size, edges), True
        return plate.chamfer(size, None, edges), True
    except Exception as exc:
        raise ValueError(
            f"{kind} size {size:g} mm failed for corner_radius "
            f"{settings.corner_radius:g} mm: {exc}") from exc


def _ring_wire(points, z):
    return cq.Wire.makePolygon([cq.Vector(float(x), float(y), z) for x, y in points], close=True)


def template_cutter(template: Template, matrix):
    """CAD cutter of a template around the origin (= switch centre).

    ``matrix`` is the exact linear 2D map (a, b, d, e) applied to the cutout:
    the per-stabilizer rotation followed by the whole-plate transform (for the
    socket only the whole-plate transform).  Each layer is a ruled loft from
    its lower to its upper contour, so vertical walls stay vertical and slanted
    walls stay slanted, for every template alike.  Below the first and above
    the last layer a straight prism of EPS reaches out of the plate, so that
    the cut never leaves coplanar faces; it lies outside the plate and does not
    change it.
    """
    a, b, d, e = matrix
    linear = np.array([[a, d], [b, e]], dtype=float)      # row vectors: p @ linear

    def loft(name, lower, z0, upper, z1):
        area = 0.5 * np.sum(lower[:, 0] * np.roll(lower[:, 1], -1)
                            - np.roll(lower[:, 0], -1) * lower[:, 1])
        if area < 0:                  # a mirror reverses the ring; extrusion needs counter-clockwise
            lower, upper = lower[::-1], upper[::-1]
        wires = [_ring_wire(lower, z0), _ring_wire(upper, z1)]
        if len(wires[0].Edges()) != len(wires[1].Edges()):
            raise TemplateError(
                f"{name}: contour points lie closer together than CadQuery resolves, "
                "so the layer cannot be lofted; check the template")
        return cq.Solid.makeLoft(wires, ruled=True)

    solids = []
    last = len(template.layers) - 1
    for index, layer in enumerate(template.layers):
        name = f"{template.path.name} (z={layer.z0:.4f}..{layer.z1:.4f})"
        for ring in layer.rings:
            lower, upper = ring.at(layer.z0) @ linear, ring.at(layer.z1) @ linear
            solids.append(loft(name, lower, layer.z0, upper, layer.z1))
            if index == 0:
                solids.append(loft(name, lower, layer.z0 - EPS, lower, layer.z0))
            if index == last:
                solids.append(loft(name, upper, layer.z1, upper, layer.z1 + EPS))
    return solids[0].fuse(*solids[1:]) if len(solids) > 1 else solids[0]


def is_spacebar_key(k):
    return float(k["w"]) >= 6.0


def is_stabilized_key(k, min_units):
    label = k.get("label", "")
    # Caps Lock uses a normal switch cutout.
    if label == "Caps Lock" or is_spacebar_key(k):
        return False
    return max(float(k["w"]), float(k["h"])) >= min_units


KIND_NORMAL = "normal"
KIND_STABILIZED = "stabilized"
KIND_SPACEBAR = "spacebar"
KIND_WIDE_CAPS = "wide-caps"


def classify_key(k, min_units=DEFAULT_STABILIZER_MIN_UNIT, stepped="standard"):
    """Return KIND_SPACEBAR, KIND_STABILIZED, KIND_WIDE_CAPS or KIND_NORMAL.

    A stepped key (``"l": true``) that would get a normal socket is a
    KIND_WIDE_CAPS key when ``stepped`` is ``"wide-caps"``.  Stabilized keys and
    the spacebar keep their cutouts whether they are stepped or not.
    """
    if is_spacebar_key(k):
        return KIND_SPACEBAR
    if is_stabilized_key(k, min_units):
        return KIND_STABILIZED
    if stepped == "wide-caps" and k.get("l", False):
        return KIND_WIDE_CAPS
    return KIND_NORMAL


WIDTH_TOLERANCE = 1e-9
SUPPORTED_WIDTHS_TEXT = "supported widths are 2u, 2.25u, 2.5u, 2.75u, 3u, 6u, 6.25u, 6.5u, 7u and 8u"


@dataclass(frozen=True)
class TemplateChoice:
    kind: str
    size: str | None = None


def _same_width(value, expected):
    return abs(value - expected) <= WIDTH_TOLERANCE


def template_kind_for_key(k, kind, min_units):
    """Return the complete template selection for one classified key."""
    if kind == KIND_NORMAL:
        return TemplateChoice("socket")
    if kind == KIND_WIDE_CAPS:
        return TemplateChoice("wide-caps")

    width = float(k["w"])
    length = max(width, float(k["h"]))
    label = k.get("label", "")
    if kind == KIND_SPACEBAR:
        if _same_width(width, 6.0):
            return TemplateChoice("spacebar-6u", "6u")
        if _same_width(width, 6.25) or _same_width(width, 6.5):
            return TemplateChoice("spacebar-6-25u", "6-25u")
        if _same_width(width, 7.0) or _same_width(width, 8.0):
            return TemplateChoice("spacebar-7u", "7u")
    elif min_units <= length < 6.0:
        if _same_width(length, 3.0):
            return TemplateChoice("stabilizer-3u")
        if length < 3.0:
            return TemplateChoice("stabilizer-2u")

    raise ValueError(
        f"unsupported key width {length:g}u (example label {label!r}); "
        f"{SUPPORTED_WIDTHS_TEXT}")


def stabilizer_rotation(k, orientation: "OrientationConfig", min_units=DEFAULT_STABILIZER_MIN_UNIT, stepped="standard"):
    """Effective rotation (degrees, counter-clockwise) of a key's cutout.

    The base rotation of the key's class plus the offset from ``orientation``
    (see ``rotation_for_kind``).  Returns ``None`` for keys with a normal switch
    socket.
    """
    kind = classify_key(k, min_units, stepped)
    return rotation_for_kind(k, kind, orientation)


def cutout_rotation_class(k, kind):
    """Rotation class of a previously classified key: a key of ``TEMPLATE_BASE_ROTATION``.

    The wide-caps socket of a stepped key and the spacebar have their own class.
    Other stabilized keys that are wider than tall count as horizontal, all
    others as vertical.  ``None`` for keys with a normal switch socket.
    """
    if kind == KIND_WIDE_CAPS:
        return "wide-caps"
    if kind == KIND_SPACEBAR:
        return "spacebar"
    if kind == KIND_STABILIZED:
        return "horizontal" if k["w"] > k["h"] else "vertical"
    return None


def rotation_offset(orientation: "OrientationConfig", rotation_class):
    """The additional rotation the user set for a rotation class."""
    return {"horizontal": orientation.stab_rotation_horizontal,
            "vertical": orientation.stab_rotation_vertical,
            "spacebar": orientation.stab_rotation_spacebar,
            "wide-caps": orientation.wide_caps_rotation}[rotation_class]


def rotation_for_kind(k, kind, orientation: "OrientationConfig"):
    """Effective cutout rotation for a previously classified key kind.

    ``TEMPLATE_BASE_ROTATION`` of the class plus the offset from ``orientation``,
    modulo 360; ``None`` for keys with a normal switch socket.
    """
    rotation_class = cutout_rotation_class(k, kind)
    if rotation_class is None:
        return None
    return (TEMPLATE_BASE_ROTATION[rotation_class]
            + rotation_offset(orientation, rotation_class)) % 360


def stabilizer_mirror(k, kind, orientation: "OrientationConfig"):
    """True if the cutout of a classified key is mirrored by ``stab_mirror_*``.

    Stabilized keys (``KIND_STABILIZED``) are sorted by the shape of the key, the same
    ``w > h`` rule as for the rotation: horizontal ones are mirrored by
    ``stab_mirror_horizontal``, all others by ``stab_mirror_vertical``.

    The spacebar is horizontal as well, so it follows ``stab_mirror_horizontal``.  The
    rare exception is a spacebar whose cutout is turned by 90 or 270 deg
    (``stab_rotation_spacebar``): that one is vertical and follows
    ``stab_mirror_vertical``.  ``stab_mirror_spacebar`` REVERSES that for the spacebar:
    alone it mirrors the spacebar, together with the switch of its direction the spacebar
    is back in its original position (mirrored twice).  All of this is separate from the
    switch position of the spacebar (``--spacebar-position``).  The wide-caps socket and
    the normal sockets never are mirrored.
    """
    if kind == KIND_SPACEBAR:
        turned = orientation.stab_rotation_spacebar in (90, 270)
        by_direction = orientation.stab_mirror_vertical if turned else orientation.stab_mirror_horizontal
        return by_direction != orientation.stab_mirror_spacebar
    if kind == KIND_STABILIZED:
        return (orientation.stab_mirror_horizontal if k["w"] > k["h"]
                else orientation.stab_mirror_vertical)
    return False


@dataclass
class PlateModel:
    """Result of ``build_plate_model``; everything is in the plate frame."""

    keys: list          # parsed KLE keys
    kinds: list         # classify_key() result per key
    rotations: list     # stabilizer rotation per key in degrees, None if normal
    mirrored: list      # True where a mirror is applied to the template: the left off-centered spacebar and
                        # the cutouts of stab_mirror_* (both together give a rotation, the flag stays True)
    centers: list       # switch centre per key (mm)
    footprint: object   # shapely (Multi)Polygon of the plate outline
    cavities: list      # one CAD solid per key, same order as ``keys``
    plate: object       # CAD solid with all cavities cut out
    templates: dict     # the templates that were used, by kind
    warnings: list      # problems found in the templates
    corner_warnings: list
    edge_warnings: list
    edge_warnings: list
    spacebar_path: Path | None
    matrix: tuple       # linear part of the whole-plate transform
    spacebar_left: bool = False  # the spacebar position is off-centered-left (the right template mirrored)


def build_plate_model(kle_path: Path, settings: Settings) -> PlateModel:
    """Build the plate solid without exporting it.

    Frames and order (see ``OrientationConfig``).  Outline and switch centres:
    the fixed KLE -> CAD flip, then the additional whole-plate rotation and the
    optional mirror X (``global_matrix``).  Each cutout: its class rotation
    (``TEMPLATE_BASE_ROTATION`` plus the user's offset) about its switch centre,
    then the rotation of the whole plate (``plate_rotation_matrix``: the
    additional ``global_rotation`` plus ``CUTOUT_FRAME_ROTATION``).  Last, a
    shift so that the plate's bounding box (including margin) starts at (0, 0).
    All of these are exact integer matrices applied to the 2D data (footprint,
    switch centres, cutout sections) before anything is extruded; no mirrored CAD
    solid is ever created.  The cutouts are only rotated, never mirrored, with
    two exceptions: the stabilizers and the spacebar if ``stab_mirror_horizontal``,
    ``stab_mirror_vertical`` or ``stab_mirror_spacebar`` is on (``MIRROR_Y_MATRIX``,
    before the rotations), and the left off-centered spacebar is the right template mirrored
    (exact integer matrix in the template's own coordinates, applied before the
    rotation; ``PlateModel.mirrored`` says where).

    With ``settings.single_mesh`` the space between keys that face each other
    and voids enclosed by the outline are filled, so the plate is one connected
    piece without gaps (see ``plate_footprint``); otherwise the plate follows
    the keys and falls apart where they are far from each other.  With
    ``settings.fuse_f_row`` only the top row of the layout is joined into one
    strip (``top_row_keys``); it has no effect together with ``single_mesh``.

    A stepped key (KLE ``"l": true``) gets, depending on ``settings.stepped_key``,
    the normal socket at the centre of its first rectangle (``"standard"``, w) or
    the wide-caps socket at the centre of its second rectangle (``"wide-caps"``, w2).
    The plate outline covers both rectangles in either case.  The wide-caps
    template is only read if a stepped key needs it.
    """
    orientation = settings.orientation
    data = json.loads(kle_path.read_text(encoding="utf-8"))
    keys = parse_kle(data)
    if not keys:
        raise ValueError("KLE JSON contains no keys.")

    template_paths = {
        "socket": settings.templates.socket,
        "wide-caps": settings.templates.wide_caps,
        "stabilizer-2u": settings.templates.stabilizer_2u,
        "stabilizer-3u": settings.templates.stabilizer_3u,
        "spacebar-6u": settings.templates.spacebar_6u_centered,
        "spacebar-6-25u": settings.templates.spacebar_6_25u_centered,
        "spacebar-7u": settings.templates.spacebar_7u_centered,
    }
    templates = {}

    # gm: outline and switch centres (KLE -> CAD flip, additional rotation, optional
    # mirror X).  pm: what a cutout gets on top of its class rotation (additional
    # rotation and the rotation part of the KLE -> CAD conversion, never a mirror).
    gm = global_matrix(orientation)
    pm = plate_rotation_matrix(orientation)
    footprint = plate_footprint(keys, gm, settings.margin, settings.single_mesh, settings.fuse_f_row)
    minx, miny = footprint.bounds[0], footprint.bounds[1]
    footprint = translate(footprint, xoff=-minx, yoff=-miny)
    extrusion_footprint = footprint
    corner_warnings = []
    if settings.corner_radius > 1e-12:
        truncated_count = 0
        minimum_effective = settings.corner_radius
        for poly in polygons(footprint):
            rings = [poly.exterior, *poly.interiors]
            for ring in rings:
                count, minimum = ring_rounding_stats(ring, settings.corner_radius)
                truncated_count += count
                minimum_effective = min(minimum_effective, minimum)
        if truncated_count:
            corner_warnings.append(
                f"{truncated_count} corner(s) trimmed to fit short edges; "
                f"smallest effective radius {minimum_effective:.6f} mm")
        footprint = round_shapely_footprint(footprint, settings.corner_radius)

    kinds = [classify_key(k, settings.stabilizer_min_unit, settings.stepped_key) for k in keys]
    choices = [template_kind_for_key(k, kind, settings.stabilizer_min_unit)
               for k, kind in zip(keys, kinds)]
    rotations = [rotation_for_kind(k, kind, orientation) for k, kind in zip(keys, kinds)]
    # The exceptions to "cutouts are only turned" (see below): the left off-centered
    # spacebar is the right template mirrored (by its position), and stabilizers and
    # the spacebar are mirrored if the user switched that on.  Nothing else is.  The
    # two are kept apart: both can apply to the same spacebar.
    position_mirrored, option_mirrored = [], []
    spacebar_path = None
    for k, kind, choice in zip(keys, kinds, choices):
        option_mirrored.append(stabilizer_mirror(k, kind, orientation))
        if choice.size is None:
            position_mirrored.append(False)
            continue
        path, is_left = settings.templates.spacebar_for(
            choice.size, settings.spacebar_position)
        if spacebar_path is None:
            spacebar_path = path
        position_mirrored.append(is_left)
    mirrored = [left or option for left, option in zip(position_mirrored, option_mirrored)]
    centers = []
    for k, kind in zip(keys, kinds):
        cx, cy = apply_matrix(gm, *switch_center(k, second=(kind == KIND_WIDE_CAPS)))
        centers.append((cx - minx, cy - miny))

    plate = extruded_footprint(
        extrusion_footprint, PLATE_Z_MIN, PLATE_Z_MAX - PLATE_Z_MIN, settings.corner_radius)
    plate_before_edges = plate
    plate, edge_treated = apply_edge_treatment(plate, settings)

    # Socket, stabilizer and spacebar cutouts are built by the same code.  The
    # templates are used exactly as supplied (nothing is scaled); the spacebar
    # templates keep their internal switch position (centered/off-centered).
    cavities, cutters = [], {}
    for choice, rotation, left, option, (cx, cy) in zip(
            choices, rotations, position_mirrored, option_mirrored, centers):
        template_kind = choice.kind
        if choice.size is not None:
            template_paths[template_kind], _ = settings.templates.spacebar_for(
                choice.size, settings.spacebar_position)
        if template_kind not in templates:
            templates[template_kind] = load_template(template_paths[template_kind], template_kind)
        # Step 1: the class rotation (base rotation plus the user's offset) about the
        # switch centre.  Step 2: the rotation of the whole plate (pm).  The mirror
        # of the whole-plate transform never reaches a cutout.
        m = pm if rotation is None else matrix_multiply(pm, rotation_matrix(rotation))
        if left or option:
            # A mirrored cutout is mirrored in ITS OWN template coordinate system, i.e.
            # before the base orientation and the rotations (matrix_multiply applies the
            # right-hand matrix first).  Mirroring after the rotation would be a different
            # axis for 90 and 270 degrees.  The mirror is an exact integer matrix on the
            # 2D contour (template_cutter reverses the ring order); no mirrored CAD solid.
            # Left off-centered spacebar: the old left template file is the right one
            # mirrored at the template's Y axis (x -> -x), MIRROR_X_MATRIX; only "mirror
            # first, then rotate" gives exactly that file for every stab_rotation_spacebar
            # and global_rotation.  stab_mirror_*: along the long axis of the template
            # (y -> -y), MIRROR_Y_MATRIX, which swaps the side of the notches.  Both on
            # one spacebar: the two mirrors commute, together they are a rotation of 180 deg.
            template_mirror = IDENTITY_MATRIX
            if left:
                template_mirror = matrix_multiply(MIRROR_X_MATRIX, template_mirror)
            if option:
                template_mirror = matrix_multiply(MIRROR_Y_MATRIX, template_mirror)
            m = matrix_multiply(m, template_mirror)
        if (template_kind, m) not in cutters:
            cutters[(template_kind, m)] = template_cutter(templates[template_kind], m)
        cavities.append(cutters[(template_kind, m)].moved(cq.Location(cq.Vector(cx, cy, 0))))

    if not cavities:
        raise RuntimeError("No cavities generated.")
    cavity = cavities[0]
    for c in cavities[1:]:
        cavity = cavity.fuse(c)

    edge_warnings = []
    if settings.edge_fillet > 0 or settings.edge_chamfer > 0:
        removed = plate_before_edges.cut(plate)
        affected = 0
        nearest = float("inf")
        for key_cavity in cavities:
            try:
                overlap = removed.intersect(key_cavity)
                overlap_volume = overlap.Volume()
            except Exception:
                continue
            if overlap_volume > 1e-6:
                affected += 1
                try:
                    bounds = key_cavity.BoundingBox()
                    cavity_box = box(bounds.xmin, bounds.ymin,
                                     bounds.xmax, bounds.ymax)
                    distance = float(footprint.boundary.distance(cavity_box.boundary))
                except Exception:
                    distance = 0.0
                nearest = min(nearest, distance)
        if affected:
            kind = "rounded" if settings.edge_fillet > 0 else "chamfered"
            size = settings.edge_fillet if settings.edge_fillet > 0 else settings.edge_chamfer
            nearest_text = f"{nearest:.6f}" if math.isfinite(nearest) else "0.000000"
            edge_warnings.append(
                f"the {kind} edge reaches into the cutouts of {affected} key(s) "
                f"(edge size {size:g} mm, nearest cutout {nearest_text} mm from the outline); "
                f"reduce the size or increase --margin")

    result = plate.cut(cavity)
    if not result.isValid():
        raise RuntimeError("Generated CAD solid is invalid.")
    result = result.clean()

    return PlateModel(keys=keys, kinds=kinds, rotations=rotations, mirrored=mirrored, centers=centers,
                      footprint=footprint, cavities=cavities, plate=result,
                      templates=templates,
                      warnings=[w for t in templates.values() for w in t.warnings],
                      corner_warnings=corner_warnings,
                      edge_warnings=edge_warnings,
                      spacebar_path=spacebar_path, matrix=gm,
                      spacebar_left=any(position_mirrored))


def check_exported_stl(stl_path: Path, expected_bounds=None,
                       bounds_tolerance: float = 0.1):
    """Check an exported STL without modifying or re-exporting the file.

    Returns ``(mesh, problems)``.  ``problems`` is a list of readable
    messages about the mesh quality (open or shared edges, face direction,
    dimensions); it is empty for a clean STL.  A missing, empty or unreadable
    file cannot be used at all and raises ``RuntimeError``.

    ``expected_bounds`` may be ``(minimum_xyz, maximum_xyz)`` from the source
    CAD model. Mesh processing is performed only in memory so STL triangle
    vertices can be merged for topology checks; the file itself is untouched.
    """
    stl_path = Path(stl_path)
    if not stl_path.is_file():
        raise RuntimeError(f"STL export was not created: {stl_path}")
    if stl_path.stat().st_size == 0:
        raise RuntimeError(f"STL export is empty: {stl_path}")

    try:
        mesh = trimesh.load_mesh(stl_path, force="mesh", process=True)
    except Exception as exc:
        raise RuntimeError(f"Could not read exported STL '{stl_path}': {exc}") from exc

    if not isinstance(mesh, trimesh.Trimesh):
        raise RuntimeError("STL export did not produce a triangle mesh.")
    if mesh.is_empty or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise RuntimeError("STL export contains no triangle geometry.")
    if not np.isfinite(mesh.vertices).all():
        raise RuntimeError("STL export contains NaN or infinite vertex coordinates.")

    bounds = np.asarray(mesh.bounds, dtype=float)
    extents = np.asarray(mesh.extents, dtype=float)
    if bounds.shape != (2, 3) or not np.isfinite(bounds).all():
        raise RuntimeError("STL export has invalid or non-finite bounds.")
    if not np.isfinite(extents).all() or np.any(extents <= 0):
        raise RuntimeError(f"STL export has invalid dimensions: {extents.tolist()}")

    problems = []
    if not mesh.is_watertight:
        _, counts = np.unique(mesh.edges_sorted, axis=0, return_counts=True)
        problems.append(
            "not watertight: "
            f"{int((counts == 1).sum())} open edges (one face only), "
            f"{int((counts > 2).sum())} edges shared by more than two faces"
        )
    if not mesh.is_winding_consistent:
        problems.append("inconsistent face winding")
    if (mesh.is_watertight and mesh.is_winding_consistent
            and (not mesh.is_volume or not np.isfinite(mesh.volume) or mesh.volume <= 0)):
        problems.append("does not describe a valid outward-facing closed volume")

    if expected_bounds is not None:
        try:
            expected_min = np.asarray(expected_bounds[0], dtype=float)
            expected_max = np.asarray(expected_bounds[1], dtype=float)
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError(
                "expected_bounds must be a pair: (minimum_xyz, maximum_xyz)."
            ) from exc
        if (expected_min.shape != (3,) or expected_max.shape != (3,)
                or not np.isfinite(expected_min).all()
                or not np.isfinite(expected_max).all()
                or np.any(expected_min > expected_max)):
            raise ValueError(
                "expected_bounds must contain finite 3D minimum and maximum coordinates."
            )
        if not np.isfinite(bounds_tolerance) or bounds_tolerance < 0:
            raise ValueError("bounds_tolerance must be a finite non-negative number.")

        min_error = float(np.max(np.abs(bounds[0] - expected_min)))
        max_error = float(np.max(np.abs(bounds[1] - expected_max)))
        if max(min_error, max_error) > bounds_tolerance:
            problems.append(
                "bounds differ from the CAD model "
                f"(minimum error {min_error:.4f} mm, maximum error {max_error:.4f} mm, "
                f"allowed {bounds_tolerance:.4f} mm)"
            )

    return mesh, problems


def _enable_windows_virtual_terminal():
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.GetStdHandle(-12)
        if handle in (0, -1):
            return False
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        enable_virtual_terminal = 0x0004
        if not kernel32.SetConsoleMode(handle, mode.value | enable_virtual_terminal):
            return False
        return True
    except (AttributeError, ImportError, OSError):
        return False


def _warning_color(color="auto"):
    if color == "never":
        return None
    if color == "always":
        return YELLOW if _terminal_is_256_color_unsupported() else ORANGE_256
    if "NO_COLOR" in os.environ:
        return None
    term = os.environ.get("TERM", "")
    if term.lower() == "dumb":
        return None
    try:
        is_tty = sys.stderr.isatty()
    except (AttributeError, OSError):
        is_tty = False
    if not is_tty:
        return None
    if sys.platform == "win32":
        if not _enable_windows_virtual_terminal():
            return None
    return YELLOW if _terminal_is_256_color_unsupported() else ORANGE_256


def _terminal_is_256_color_unsupported():
    term = os.environ.get("TERM", "")
    if not term:
        return False
    lower = term.lower()
    if lower in ("dumb", "unknown", "vt100", "vt220"):
        return True
    return "256" not in lower and not lower.startswith(("xterm", "screen", "tmux"))


def warn(text, color="auto"):
    """Write one warning block to stderr, preserving its text and coloring whole lines."""
    mode = color if color in COLOR_MODES else "auto"
    prefix = _warning_color(mode)
    if prefix is None:
        sys.stderr.write(text)
        if not text.endswith("\n"):
            sys.stderr.write("\n")
        return
    body = text[:-1] if text.endswith("\n") else text
    for line in body.split("\n"):
        sys.stderr.write(f"{prefix}{line}{RESET}\n")


def report_corner_warnings(warnings, color="auto"):
    if not warnings:
        return
    warn("\nWARNING: one or more plate corners were trimmed:", color)
    for warning in warnings:
        warn(f"  - {warning}", color)


def report_edge_warnings(warnings, color="auto"):
    if not warnings:
        return
    warn("\nWARNING: edge treatment reaches into one or more cutouts:", color)
    for warning in warnings:
        warn(f"  - {warning}", color)


def report_template_warnings(warnings, color="auto"):
    """Print problems found in the templates; the plate is built from them as they are."""
    if not warnings:
        return
    warn("\nWARNING: the template STLs are not exact. The plate is built from them exactly "
         "as they are:", color)
    for warning in warnings:
        warn(f"  - {warning}", color)


def report_stl_check(mesh, problems, stl_path: Path, color="auto"):
    """Print the result of ``check_exported_stl``; problems become a warning."""
    if not problems:
        print(f"STL check:       passed ({len(mesh.faces)} triangles, "
              f"volume {mesh.volume:.3f} mm³, "
              f"dimensions {[round(float(e), 4) for e in mesh.extents]} mm)")
        return
    warn("\nWARNING: the exported STL has problems and may not slice or print "
         "correctly:", color)
    for problem in problems:
        warn(f"  - {problem}", color)
    warn(f"The STL was written anyway: {stl_path}", color)
    warn("So far this was caused by template STLs that are not exact "
         "(see README, 'Common Errors').", color)


def generate(kle_path: Path, settings: Settings, output: Path = Path(DEFAULT_OUTPUT),
             config_path: Path | None = None):
    """Build the plate and export it.  ``config_path`` is only reported in the header."""
    model = build_plate_model(kle_path, settings)
    keys = model.keys

    output.parent.mkdir(parents=True, exist_ok=True)
    cq.exporters.export(model.plate, str(output), exportType="STL",
                        tolerance=0.001, angularTolerance=0.1)

    # The STL is checked in memory only (see below).  It is never repaired,
    # filtered by component or re-exported: separated layout regions (F-row,
    # navigation cluster, numpad) must not be silently deleted.
    bb = model.plate.BoundingBox()
    expected_bounds = (
        (bb.xmin, bb.ymin, bb.zmin),
        (bb.xmax, bb.ymax, bb.zmax),
    )

    print(f"\nFat Plate Generator v{VERSION}")
    print("----------------------")
    print(f"Config:          {config_path if config_path is not None else 'none'}")
    print(f"KLE:             {kle_path}")
    print(f"Socket:          {settings.templates.socket}")
    print(f"Stabilizer 2u:   {settings.templates.stabilizer_2u}")
    print(f"Stabilizer 3u:   {settings.templates.stabilizer_3u}")
    # "mirrored" here is the switch position (left = the right template mirrored); the
    # mirror options have their own line below
    mirrored_note = ", mirrored" if model.spacebar_left else ""
    if model.spacebar_path is not None:
        print(f"Spacebar:        {model.spacebar_path} ({settings.spacebar_position}{mirrored_note})")
    print(f"Output:          {output}")
    print(f"Keys:            {len(keys)}")
    print(f"Stabilizer keys: {model.kinds.count(KIND_STABILIZED)}")
    print(f"Spacebar keys:   {model.kinds.count(KIND_SPACEBAR)}")
    print(f"Plate thickness: {PLATE_Z_MAX - PLATE_Z_MIN:.4f} mm")
    if settings.corner_radius > 1e-12:
        print(f"Corner radius:   {settings.corner_radius:g} mm (convex and concave)")
    else:
        print("Corner radius:   off")
    if settings.edge_fillet > 1e-12:
        print(f"Edge treatment:  fillet {settings.edge_fillet:g} mm (top and bottom)")
    elif settings.edge_chamfer > 1e-12:
        print(f"Edge treatment:  chamfer {settings.edge_chamfer:g} mm (top and bottom)")
    else:
        print("Edge treatment:  off")
    parts = len(polygons(model.footprint))
    if settings.single_mesh:
        print(f"Plate shape:     one connected mesh, {parts} part")
        if settings.fuse_f_row:
            print("Note:            --fuse-f-row has no effect with --single-mesh; use "
                  "--no-single-mesh together with --fuse-f-row")
    elif settings.fuse_f_row:
        row = len(top_row_keys(keys))
        if row:
            gm = global_matrix(settings.orientation)
            open_gaps = open_top_row_gaps(keys, gm)
            threshold = f"{FUSE_F_ROW_MAX_GAP_UNITS:g}"
            fused = f"top row fused ({row} keys, gaps below {threshold} u"
            if open_gaps:
                count = len(open_gaps)
                suffix = "gap" if count == 1 else "gaps"
                fused += f"; {count} {suffix} of {threshold} u or more left open)"
            else:
                fused += ")"
        else:
            fused = "--fuse-f-row has no effect (no unrotated keys)"
        print(f"Plate shape:     {parts} part(s), separated where the keys are far apart; {fused}")
    else:
        print(f"Plate shape:     {parts} part(s), separated where the keys are far apart")
    for kind, template in model.templates.items():
        print(f"Template {kind + ':':11s} {template.path.name}, {len(template.layers)} layers, "
              f"{template.vertex_count} contour vertices")
    print("Caps Lock:       normal switch cutout")
    stepped = sum(1 for k in keys if k.get("l", False))
    if stepped and settings.stepped_key == "wide-caps":
        print(f"Stepped keys:    {stepped}, wide-caps socket at the centre of w2 "
              f"(rotation {settings.orientation.wide_caps_rotation} deg)")
    elif stepped:
        print(f"Stepped keys:    {stepped}, standard socket at the centre of w")
    print(f"Stab rotation:   horizontal {settings.orientation.stab_rotation_horizontal} deg, "
          f"vertical {settings.orientation.stab_rotation_vertical} deg, "
          f"spacebar {settings.orientation.stab_rotation_spacebar} deg")
    print(f"Stab mirror:     horizontal {'on' if settings.orientation.stab_mirror_horizontal else 'off'}, "
          f"vertical {'on' if settings.orientation.stab_mirror_vertical else 'off'}, "
          f"spacebar {'on' if settings.orientation.stab_mirror_spacebar else 'off'}")
    if settings.orientation.global_transform:
        mirror = "on" if settings.orientation.global_mirror_x else "off"
        print(f"Plate transform: rotate {settings.orientation.global_rotation} deg, "
              f"mirror X {mirror} (KLE y flip built in, matrix {model.matrix})")
    else:
        print("Plate transform: none (--no-global-transform)")
    report_corner_warnings(model.corner_warnings, settings.color)
    report_edge_warnings(model.edge_warnings, settings.color)
    report_template_warnings(model.warnings, settings.color)
    mesh, problems = check_exported_stl(output, expected_bounds=expected_bounds)
    report_stl_check(mesh, problems, output, settings.color)
    print("\nDone." if not (problems or model.warnings or model.corner_warnings or model.edge_warnings)
          else "\nDone, with warnings.")


def build_parser():
    """The command line parser.

    Options that a config file can also set have ``default=None``: that is how
    ``settings_from_args`` tells "not given" from "given", so that the order is
    command line > config file > built-in default.  The help texts name the
    built-in defaults.
    """
    defaults = Settings()
    orientation = defaults.orientation
    parser = argparse.ArgumentParser(description="Generate a clean Fat Plate STL from KLE JSON.")
    parser.add_argument("--version", action="version", version=f"Fat Plate Generator {VERSION}")
    parser.add_argument("--config", type=Path, default=None,
                        help="TOML config file with the settings below (see fat_plate_config.example.toml); "
                             "options on the command line override it")
    parser.add_argument("--color", choices=COLOR_MODES, default=None,
                        help="warning color mode: auto = terminal only, always = force, "
                             "never = plain text "
                             f"(default: {defaults.color})")
    parser.add_argument("--json", type=Path, default=SCRIPT_DIR / DEFAULT_JSON)
    parser.add_argument("--socket", type=Path, default=None,
                        help=f"socket template (default: {DEFAULT_SOCKET})")
    parser.add_argument("--socket-wide-caps", type=Path, default=None,
                        help="socket template for stepped keys with --stepped-key wide-caps "
                             f"(default: {DEFAULT_SOCKET_WIDE_CAPS})")
    parser.add_argument("--stabilizer-2u", type=Path, default=None,
                        help=f"2u stabilizer template (default: {DEFAULT_STABILIZER_2U})")
    parser.add_argument("--stabilizer-3u", type=Path, default=None,
                        help=f"3u stabilizer template (default: {DEFAULT_STABILIZER_3U})")
    parser.add_argument("--spacebar-position", choices=SPACEBAR_POSITIONS, default=None,
                        help="Spacebar switch position, seen from above with the typist at the "
                             "bottom: centered, off-centered-left or off-centered-right "
                             f"(default: {defaults.spacebar_position}).")
    parser.add_argument("--output", type=Path, default=SCRIPT_DIR / DEFAULT_OUTPUT)
    parser.add_argument("--margin", type=float, default=None,
                        help=f"margin around the keys in mm (default: {defaults.margin})")
    parser.add_argument("--corner-radius", type=float, default=None,
                        help="round convex and concave vertical plate corners in mm; "
                             "0 keeps the current outline and cutouts unchanged "
                             f"(default: {defaults.corner_radius})")
    parser.add_argument("--edge-fillet", type=float, default=None,
                        help="round the top and bottom outer plate edges by this size in mm "
                             "(applies to both the top and bottom outer edge; "
                             f"default: {defaults.edge_fillet})")
    parser.add_argument("--edge-chamfer", type=float, default=None,
                        help="chamfer the top and bottom outer plate edges by this size in mm "
                             "(applies to both the top and bottom outer edge; "
                             f"default: {defaults.edge_chamfer})")
    parser.add_argument("--stabilizer-min-unit", type=float, default=None,
                        help="minimum key width or height for a stabilizer cutout "
                             f"(default: {defaults.stabilizer_min_unit})")
    parser.add_argument("--stab-rotation-horizontal", type=int, choices=ROTATION_CHOICES, default=None,
                        help="additional rotation of horizontal stabilizer cutouts in degrees, "
                             "counter-clockwise seen from above, on top of the built-in base "
                             f"orientation (default: {orientation.stab_rotation_horizontal})")
    parser.add_argument("--stab-rotation-vertical", type=int, choices=ROTATION_CHOICES, default=None,
                        help="additional rotation of vertical stabilizer cutouts in degrees, on top of "
                             f"the built-in base orientation (default: {orientation.stab_rotation_vertical})")
    parser.add_argument("--stab-rotation-spacebar", type=int, choices=ROTATION_CHOICES, default=None,
                        help="additional rotation of the spacebar cutout in degrees, on top of the "
                             f"built-in base orientation (default: {orientation.stab_rotation_spacebar})")
    parser.add_argument("--stab-mirror-horizontal", action=argparse.BooleanOptionalAction, default=None,
                        help="mirror the horizontal stabilizer cutouts (2u and 3u keys with the length "
                             "along X) and the spacebar (unless its cutout is turned by 90 degrees with "
                             "--stab-rotation-spacebar) along the long axis of their template, before the "
                             "rotations; with the current symmetric templates this equals "
                             "--stab-rotation-horizontal turned by another 180 degrees "
                             "(--no-stab-mirror-horizontal overrides a config file; "
                             f"default: {'on' if orientation.stab_mirror_horizontal else 'off'})")
    parser.add_argument("--stab-mirror-vertical", action=argparse.BooleanOptionalAction, default=None,
                        help="mirror the vertical stabilizer cutouts (for example ISO Enter, numpad + and "
                             "Enter) and a spacebar whose cutout is turned by 90 degrees with "
                             "--stab-rotation-spacebar, along the long axis of their template, before "
                             "the rotations; with the current symmetric templates this equals "
                             "--stab-rotation-vertical turned by another 180 degrees "
                             "(--no-stab-mirror-vertical overrides a config file; "
                             f"default: {'on' if orientation.stab_mirror_vertical else 'off'})")
    parser.add_argument("--stab-mirror-spacebar", action=argparse.BooleanOptionalAction, default=None,
                        help="mirror the spacebar cutout on its own: this REVERSES what "
                             "--stab-mirror-horizontal does to the spacebar (which mirrors it, too), so "
                             "alone it mirrors the spacebar, and together with --stab-mirror-horizontal "
                             "the spacebar stays as it is while the other horizontal stabilizers are "
                             "mirrored; the mirror swaps the side of the notches and keeps the switch where "
                             "it is, unlike --spacebar-position, which moves the switch "
                             "(--no-stab-mirror-spacebar overrides a config file; "
                             f"default: {'on' if orientation.stab_mirror_spacebar else 'off'})")
    parser.add_argument("--stepped-key", choices=STEPPED_MODES, default=None,
                        help="socket of a stepped key (KLE \"l\": true, for example a stepped Caps "
                             "Lock): standard = the normal socket at the centre of w; wide-caps = "
                             f"the wide-caps socket at the centre of w2 (default: {defaults.stepped_key})")
    parser.add_argument("--wide-caps-rotation", type=int, choices=ROTATION_CHOICES, default=None,
                        help="additional rotation of the wide-caps socket in degrees, on top of the "
                             f"built-in base orientation (default: {orientation.wide_caps_rotation})")
    parser.add_argument("--single-mesh", action=argparse.BooleanOptionalAction, default=None,
                        help="generate the plate as one connected mesh without gaps: the space "
                             "between keys that face each other is filled and enclosed voids are "
                             "closed; without it the plate falls apart where the keys are far apart "
                             "(--no-single-mesh overrides a config file; default: on)")
    parser.add_argument("--fuse-f-row", action=argparse.BooleanOptionalAction, default=None,
                        help="join the top row of the layout (the F-row of a full-size layout: Esc, F1-F12, "
                             "PrtSc, Scroll Lock, Pause Break) into one strip of plate; only that row "
                             "is joined, not the main block; it has no effect together with "
                             "--single-mesh; use --no-single-mesh together with --fuse-f-row "
                             "(--no-fuse-f-row overrides a config file; default: off)")
    parser.add_argument("--global-transform", action=argparse.BooleanOptionalAction, default=None,
                        help="apply the whole-plate transform (the built-in KLE y flip and the cutout frame), "
                             "or skip all of it with --no-global-transform, mainly for comparison "
                             "with older output "
                             f"(default: {'on' if orientation.global_transform else 'off'})")
    parser.add_argument("--global-rotation", type=int, choices=ROTATION_CHOICES, default=None,
                        help="additional rotation of the finished plate in degrees (outline, switch "
                             "centres and cutouts together), counter-clockwise seen from above, "
                             f"before the optional mirror (default: {orientation.global_rotation})")
    parser.add_argument("--global-mirror-x", action=argparse.BooleanOptionalAction, default=None,
                        help="additionally mirror the plate outline and the switch positions along X after "
                             "the rotation; the cutouts are never mirrored "
                             f"(default: {'on' if orientation.global_mirror_x else 'off'})")
    return parser


def settings_from_args(args: argparse.Namespace) -> Settings:
    """Settings from the parsed command line: command line > config file > default."""
    settings = load_config(args.config) if args.config is not None else Settings()

    def given(**options):
        return {key: value for key, value in options.items() if value is not None}

    orientation = given(
        stab_rotation_horizontal=args.stab_rotation_horizontal,
        stab_rotation_vertical=args.stab_rotation_vertical,
        stab_rotation_spacebar=args.stab_rotation_spacebar,
        wide_caps_rotation=args.wide_caps_rotation,
        global_transform=args.global_transform,
        global_rotation=args.global_rotation,
        global_mirror_x=args.global_mirror_x,
        stab_mirror_horizontal=args.stab_mirror_horizontal,
        stab_mirror_vertical=args.stab_mirror_vertical,
        stab_mirror_spacebar=args.stab_mirror_spacebar)
    templates = given(
        socket=args.socket,
        wide_caps=args.socket_wide_caps,
        stabilizer_2u=args.stabilizer_2u,
        stabilizer_3u=args.stabilizer_3u)
    return replace(
        settings,
        orientation=replace(settings.orientation, **orientation),
        templates=replace(settings.templates, **templates),
        **given(margin=args.margin,
                color=args.color,
                stabilizer_min_unit=args.stabilizer_min_unit,
                corner_radius=args.corner_radius,
                edge_fillet=args.edge_fillet,
                edge_chamfer=args.edge_chamfer,
                spacebar_position=args.spacebar_position,
                stepped_key=args.stepped_key,
                single_mesh=args.single_mesh,
                fuse_f_row=args.fuse_f_row))


def main():
    args = build_parser().parse_args()
    try:
        settings = settings_from_args(args)
        generate(args.json, settings, output=args.output, config_path=args.config)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
