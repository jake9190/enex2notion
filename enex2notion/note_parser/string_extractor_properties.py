import re

from bs4 import Tag
from tinycss2 import parse_declaration_list, serialize

from enex2notion.utils_colors import extract_color


def resolve_string_properties(tags: list[Tag]):
    properties = set()
    annotations = {
        "b": "b", "strong": "b", "i": "i", "em": "i", "u": "_",
        "s": "s", "strike": "s", "del": "s", "code": "c",
    }

    for tag in tags:
        annotation = annotations.get(tag.name)
        if annotation:
            properties.add((annotation,))
        if tag.name == "a" and tag.get("href"):
            properties.add(("a", tag["href"]))
        style = tag.get("style")
        if style:
            properties.update(_resolve_style(style))
            if tag.name == "span":
                color = extract_color(style)
                if color is not None:
                    properties.add(("h", color))

    return properties


def _resolve_style(style: str):
    declarations = {
        declaration.lower_name: serialize(declaration.value).strip().lower()
        for declaration in parse_declaration_list(style)
        if declaration.type == "declaration"
    }
    weight = declarations.get("font-weight", "")
    if weight in {"bold", "bolder"} or re.fullmatch(r"[6-9][0-9]{2}|1000", weight):
        yield ("b",)
    font_style = declarations.get("font-style", "").partition(" ")[0]
    if font_style in {"italic", "oblique"}:
        yield ("i",)
    decoration = declarations.get("text-decoration-line", declarations.get("text-decoration", "")).split()
    if "underline" in decoration:
        yield ("_",)
    if "line-through" in decoration:
        yield ("s",)
