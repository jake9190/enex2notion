import copy

from bs4 import NavigableString, Tag

LINE_TAGS = ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6")


def split_tag(tag: Tag) -> list[Tag]:
    """Split block-level lines without losing inline spaces or wrapper styles."""
    if not tag.find(LINE_TAGS):
        return [tag]

    lines = []
    inline = []
    for child in tag.children:
        if isinstance(child, Tag) and (child.name in LINE_TAGS or child.find(LINE_TAGS)):
            if _has_content(inline):
                lines.append(_wrap_line(tag, inline))
            inline = []
            lines.extend(_wrap_line(tag, [line]) for line in split_tag(child))
        else:
            inline.append(child)

    if _has_content(inline):
        lines.append(_wrap_line(tag, inline))
    return lines


def _has_content(elements):
    return any(
        not isinstance(element, NavigableString) or element.strip(" \t\r\n\f")
        for element in elements
    )


def _wrap_line(wrapper, elements):
    line = Tag(name=wrapper.name, attrs=copy.copy(wrapper.attrs))
    line.extend(copy.copy(element) for element in elements)
    return line
