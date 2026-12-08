import logging

from bs4 import NavigableString, PageElement, Tag

from enex2notion.note_parser.blocks_helpers import extract_table_blocks, split_around_nested_blocks
from enex2notion.note_parser.string_extractor import extract_string
from enex2notion.notion_blocks.base import NotionBaseBlock
from enex2notion.notion_blocks.list import (
    NotionBulletedListBlock,
    NotionNumberedListBlock,
    NotionTodoBlock,
)
from enex2notion.notion_blocks.text import NotionTextBlock, TextProp

logger = logging.getLogger(__name__)


class ListNodes(object):
    def __init__(self, is_ul: bool):
        self.nodes: list[NotionBaseBlock] = []
        self.is_ul = is_ul

    def add_li(self, subelement: Tag) -> None:
        from enex2notion.note_parser.blocks import _parse_block

        parts = split_around_nested_blocks(subelement)
        first_is_block, first = parts[0]
        label = TextProp("") if first_is_block else extract_string(first)
        li_item = _parse_list_item(subelement, self.is_ul, label)

        for is_block, part in parts[0 if first_is_block else 1:]:
            if is_block:
                table_blocks = extract_table_blocks(part) if part.name == "table" else []
                for element in [part, *table_blocks]:
                    block = _parse_block(element)
                    if isinstance(block, list):
                        li_item.children.extend(block)
                    elif block is not None:
                        li_item.children.append(block)
            else:
                text = extract_string(part)
                if text.text:
                    li_item.children.append(NotionTextBlock(text_prop=text))
        self.nodes.append(li_item)

    def add_ul_ol(self, subelement: Tag) -> None:
        if not self.nodes:
            self.nodes.append(_make_blank_node(self.is_ul))

        self.nodes[-1].children.extend(parse_list(subelement))

    def add_odd_one(self, subelement):
        li_odd_item = _parse_odd_item(subelement)

        if li_odd_item is None:
            return

        self.nodes.append(li_odd_item)


def parse_list(element: Tag) -> list[NotionBaseBlock]:
    is_ul = element.name == "ul"

    list_nodes = ListNodes(is_ul)
    ordered_items = []

    for subelement in element.children:
        name = subelement.name if isinstance(subelement, Tag) else None

        if name == "li":
            list_nodes.add_li(subelement)
            if not is_ul:
                ordered_items.append((len(list_nodes.nodes) - 1, subelement))

        elif name in {"ul", "ol"}:
            list_nodes.add_ul_ol(subelement)

        else:
            list_nodes.add_odd_one(subelement)

    if ordered_items:
        _apply_ordered_list_numbers(element, list_nodes.nodes, ordered_items)
    return list_nodes.nodes


def _apply_ordered_list_numbers(element, nodes, items):
    descending = element.has_attr("reversed")
    number = _list_number(element.get("start"), len(items) if descending else 1)
    numbers = []
    for _, item in items:
        number = _list_number(item.get("value"), number)
        numbers.append(number)
        number += -1 if descending else 1

    start = numbers[0]
    if 1 <= start <= 2**31 - 1 and numbers == list(range(start, start + len(items))):
        if start != 1:
            nodes[items[0][0]].attrs["list_start_index"] = start
        return

    # Notion only accepts a starting number on the first item of a list.
    for (index, _), number in zip(items, numbers):
        source = nodes[index]
        prefix = f"{number}. "
        text = source.text_prop
        paragraph = NotionTextBlock(text_prop=TextProp(prefix + text.text, [[prefix], *text.properties]))
        paragraph.children = source.children
        nodes[index] = paragraph


def _list_number(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _make_blank_node(is_ul):
    if is_ul:
        return NotionBulletedListBlock(text_prop=TextProp(text=""))

    return NotionNumberedListBlock(text_prop=TextProp(text=""))


def _parse_odd_item(element: PageElement):
    if isinstance(element, NavigableString):
        if not element.text.strip():
            return None

        logger.debug("Non-empty string element inside list")
        return NotionTextBlock(text_prop=TextProp(text=element.text.strip()))

    logger.debug(f"Unexpected tag inside list: {element.name}, parsing as text")
    return NotionTextBlock(text_prop=extract_string(element))


def _parse_list_item(list_item, is_ul, li_text):
    if is_ul:
        # Check if this is a todo item based on style attribute
        style = list_item.get("style", "")
        if "--en-checked:" in style:
            is_checked = "--en-checked:true" in style
            return NotionTodoBlock(text_prop=li_text, checked=is_checked)
        
        # Legacy format: check for en-todo tag
        todo = list_item.find(lambda tag: tag.name == "en-todo" and tag.find_parent("li") is list_item)
        if todo:
            is_checked = todo.get("checked") == "true"
            return NotionTodoBlock(text_prop=li_text, checked=is_checked)

        return NotionBulletedListBlock(text_prop=li_text)

    return NotionNumberedListBlock(text_prop=li_text)
