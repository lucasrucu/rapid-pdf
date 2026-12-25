"""Shared definitions and validation for saved markup styles."""

import re


FAMILIES = {"rect": "rect", "line": "line", "arrow": "line", "text": "text"}
_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")
NAME_LIMIT = 64


def preset_family(kinds):
    families = {FAMILIES.get(kind) for kind in kinds}
    return next(iter(families)) if len(families) == 1 else None


def preset_key(preset):
    return preset["kind"], preset["name"].casefold()


def _name(value):
    if not isinstance(value, str):
        raise ValueError("Expected a name")
    name = value.strip()
    if not 1 <= len(name) <= NAME_LIMIT or any(ord(c) < 32 for c in name):
        raise ValueError("Invalid preset name")
    return name


def _color(value):
    if not isinstance(value, str) or not _COLOR.fullmatch(value):
        raise ValueError("Expected an RGB hex color")
    return value.lower()


def _number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("Number outside the style control range")
    return value


def normalize_style(kind, style):
    if not isinstance(style, dict) or kind not in {"rect", "line", "text"}:
        raise ValueError("Unknown markup preset style")
    result = {}
    if kind in {"rect", "line"}:
        width = float(_number(style.get("line_width"), 0, 30))
        stroke = style.get("stroke_color")
        result["stroke_color"] = None if kind == "rect" and width == 0 and stroke is None else _color(stroke)
        result["line_width"] = width
        result["opacity"] = float(_number(style.get("opacity"), 0, 1))
    if kind == "rect":
        if "fill_color" not in style:
            raise ValueError("Expected a fill setting")
        fill = style["fill_color"]
        result["fill_color"] = _color(fill) if fill is not None else None
    if kind in {"rect", "text"}:
        size = style.get("font_size")
        if type(size) is not int:
            raise ValueError("Expected a text size")
        result["font_size"] = _number(size, 4, 144)
        result["font_color"] = _color(style.get("font_color"))
    return result


def normalize_preset(raw):
    if not isinstance(raw, dict):
        raise ValueError("Expected a preset")
    kind = raw.get("kind")
    return {
        "name": _name(raw.get("name")),
        "kind": kind,
        "style": normalize_style(kind, raw.get("style")),
    }


def normalize_presets(raw):
    if not isinstance(raw, list):
        return []
    presets = []
    keys = set()
    for candidate in raw:
        try:
            preset = normalize_preset(candidate)
        except (TypeError, ValueError):
            continue
        key = preset_key(preset)
        if key not in keys:
            keys.add(key)
            presets.append(preset)
    return presets
