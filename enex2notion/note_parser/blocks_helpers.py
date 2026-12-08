import copy

from bs4 import NavigableString, Tag

from enex2notion.note_parser.string_extractor import preserves_whitespace

BLOCK_TAGS = (
    "div",
    "h1",
    "h2",
    "h3",
    "hr",
    "ul",
    "ol",
    "hr",
    "table",
    "en-crypt",
    "en-media",
    "img",
)


def extract_nested_blocks(root: Tag):
    """Promote embedded blocks without moving them past neighboring text."""
    for child in list(root.children):
        if not isinstance(child, Tag) or _is_nested_block(child):
            continue
        parts = split_around_nested_blocks(child)
        if any(is_block for is_block, _ in parts):
            child.replace_with(*(part for _, part in parts))

    # Table cells only accept text. Keep their media as following sibling blocks.
    for table in root.find_all("table", recursive=False):
        table.insert_after(*extract_table_blocks(table))


def extract_table_blocks(table: Tag):
    return [block.extract() for block in table.find_all(["img", "en-media", "table", "en-crypt"])]


def split_around_nested_blocks(element: Tag):
    """Return wrapped text fragments and standalone blocks in source order."""
    if not element.find(_is_nested_block):
        return [(False, element)]

    parts = []
    inline = []
    for child in element.children:
        if not isinstance(child, Tag):
            inline.append(child)
            continue
        children = [(True, child)] if _is_nested_block(child) else split_around_nested_blocks(child)
        for is_block, part in children:
            if not is_block:
                inline.append(part)
                continue
            if _has_inline_content(inline):
                parts.append((False, _wrap_fragment(element, inline)))
            inline = []
            parts.append((True, part))
    if _has_inline_content(inline):
        parts.append((False, _wrap_fragment(element, inline)))
    return parts


def _wrap_fragment(element: Tag, children):
    fragment = Tag(name=element.name, attrs=copy.copy(element.attrs))
    fragment.extend(copy.copy(child) for child in children)
    return fragment


def _is_nested_block(element: Tag):
    return element.name in {"ol", "ul", "img", "en-media", "table", "en-crypt", "hr"} or (
        element.name == "div" and _is_div_special_block(element)
    )


def flatten_root(root: Tag):
    """Make sure that each <div> block represents single paragraph
    BAD                     | GOOD
    <en-note>               | <en-note>
     <div>                  |  <div>paragraph1</div>
      <div>paragraph1</div> |  <div>paragraph2</div>
      <div>paragraph2</div> |  <div><br /></div>
     </div>                 | </en-note>
     <div></div>            |
     <div><br /></div>      |
    </en-note>              |
    """

    while True:
        divs_with_blocks = [
            d
            for d in root.find_all("div", recursive=False)
            if _is_element_has_direct_blocks(d)
            and not _is_div_special_block(d)
            and not preserves_whitespace(d)
        ]

        if not divs_with_blocks:
            break

        for div in divs_with_blocks:
            div.insert_after(*_group_inline_tags(list(div.contents)))

            div.extract()

    empty_divs = [
        div for div in root.find_all("div", recursive=False)
        if not _has_inline_content(div.contents)
    ]
    for d in empty_divs:
        d.extract()


def _group_inline_tags(elements: list[Tag]):
    blocks = []
    group = []

    for tag in elements:
        is_inline_tag = tag.name not in BLOCK_TAGS

        if is_inline_tag:
            group.append(tag)
        else:
            if _has_inline_content(group):
                blocks.append(_make_block(group))
            group = []

            blocks.append(tag)

    if _has_inline_content(group):
        blocks.append(_make_block(group))

    return blocks


def _has_inline_content(elements):
    return any(
        not isinstance(element, NavigableString) or element.strip(" \t\r\n\f")
        for element in elements
    )


def _make_block(elements: list[Tag]):
    """Make a single block from a list of elements"""

    block = Tag(name="div")

    for element in elements:
        block.append(element)

    return block


def _is_element_has_direct_blocks(element):
    return bool(element.find(BLOCK_TAGS, recursive=False))


def _is_div_special_block(element: Tag):
    """Evernote has special blocks that don't have their own tag:
    1. Code blocks
    2. Task groups
    3. Google drive links
    4. Embedded webclips
    """

    div_style = element.get("style", "")

    if not div_style:
        return False

    special_block_styles = (
        "en-codeblock",
        "en-task-group",
        "en-richlink",
        "en-clipped-content",
    )

    return any(block_style in div_style for block_style in special_block_styles)
