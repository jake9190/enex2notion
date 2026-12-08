from datetime import datetime, timezone

import pytest

from enex2notion.enex_types import EvernoteNote
from enex2notion.enex_uploader import _convert_note_blocks
from enex2notion.link_resolver import MARKDOWN_LINK_PATTERN
from enex2notion.note_parser.note import parse_note
from enex2notion.notion_block_converter import _convert_quote, convert_block_to_api_format
from enex2notion.notion_blocks.container import NotionCalloutBlock
from enex2notion.notion_blocks.list import NotionNumberedListBlock
from enex2notion.notion_blocks.text import NotionTextBlock, TextProp
from enex2notion.utils_static import Rules


def parse_content(content, is_email=False, rules=None):
    note = EvernoteNote(
        title="Content preservation",
        created=datetime.now(timezone.utc),
        updated=datetime.now(timezone.utc),
        content=f"<en-note>{content}</en-note>",
        tags=[],
        author="",
        url="",
        is_webclip=False,
        is_email=is_email,
        resources=[],
    )
    return parse_note(note, rules or Rules(False, False, False, None))


def payload_text(value):
    if isinstance(value, dict):
        if value.get("type") == "text" and isinstance(value.get("text"), dict):
            return value["text"]["content"]
        return "".join(payload_text(child) for child in value.values())
    if isinstance(value, list):
        return "".join(payload_text(child) for child in value)
    return ""


def assert_text_limits(value):
    if isinstance(value, dict):
        if "rich_text" in value:
            assert len(value["rich_text"]) <= 100
        if "cells" in value:
            assert all(len(cell) <= 100 for cell in value["cells"])
        if value.get("type") == "text" and isinstance(value.get("text"), dict):
            assert len(value["text"]["content"]) <= 2000
        for child in value.values():
            assert_text_limits(child)
    elif isinstance(value, list):
        for child in value:
            assert_text_limits(child)


@pytest.mark.parametrize("is_email", [False, True])
@pytest.mark.parametrize("sections", [False, True])
def test_table_preserves_headers_and_body(is_email, sections):
    header = "<tr><th>Heading</th><th>Value</th></tr>"
    body = "<tr><th>Label</th><td>Content</td></tr>"
    if sections:
        header = f"<thead>{header}</thead>"
        body = f"<tbody>{body}</tbody>"
    blocks, errors = parse_content(f"<table>{header}{body}</table>", is_email)

    assert errors == []
    assert payload_text(_convert_note_blocks(blocks)) == "HeadingValueLabelContent"


def test_table_preserves_mixed_direct_and_section_rows():
    blocks, errors = parse_content(
        "<table><tr><td>First</td></tr>"
        "<tbody><tr><td>Second</td></tr></tbody></table>"
    )

    assert errors == []
    assert payload_text(_convert_note_blocks(blocks)) == "FirstSecond"


@pytest.mark.parametrize("suffix", ["", ";"])
def test_richlink_accepts_optional_semicolon(suffix):
    blocks, errors = parse_content(
        '<div>Before</div><div style="--en-richlink:true;'
        f'--en-href:https://example.com{suffix}">Saved link</div><div>After</div>'
    )

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert payload_text(payload) == "BeforeSaved linkAfter"
    assert payload[1]["bookmark"]["url"] == "https://example.com"


def test_richlink_without_url_preserves_surrounding_content():
    blocks, errors = parse_content(
        '<div>Before</div><div style="--en-richlink:true;">'
        'Fallback<ul><li>Detail</li></ul></div><div>After</div>'
    )

    assert payload_text(_convert_note_blocks(blocks)) == "BeforeFallbackDetailAfter"
    assert any("Rich link missing URL" in error for error in errors)


def test_task_group_preserves_content():
    blocks, errors = parse_content(
        '<div>Before</div><div style="--en-task-group:true;">'
        '<div><en-todo checked="true"/>Task</div>'
        '<ul><li>Detail</li></ul></div><div>After</div>'
    )

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert payload_text(payload) == "BeforeTaskDetailAfter"
    assert payload[1]["to_do"]["checked"] is True
    assert payload[2]["type"] == "bulleted_list_item"


def test_embedded_clip_preserves_saved_body():
    blocks, errors = parse_content(
        '<div style="--en-clipped-content:true;--en-clipped-source-url:https://example.com;">'
        '<p>Saved text</p><ul><li>Saved item</li></ul>'
        '<table><tr><th>Heading</th></tr><tr><td>Cell</td></tr></table>'
        '<img src="https://example.com/image.png"/></div>'
    )

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert payload_text(payload).endswith("Saved textSaved itemHeadingCell")
    assert [block["type"] for block in payload] == [
        "callout", "paragraph", "bulleted_list_item", "table", "image",
    ]


def formatted_content(count):
    return "".join(f"<b>{index:03d}</b><i>|</i>" for index in range(count))


@pytest.mark.parametrize("container", [
    "<ul><li>{}</li></ul>",
    "<ol><li>{}</li></ol>",
    '<div><en-todo checked="true"/>{}</div>',
    "<h1>{}</h1>",
    "<h2>{}</h2>",
    "<h3>{}</h3>",
    '<div style="--en-codeblock:true;">{}</div>',
    "<div>{}</div>",
])
def test_formatted_block_overflow_preserves_all_text(container):
    blocks, errors = parse_content(container.format(formatted_content(102)))

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert payload_text(payload) == "".join(f"{index:03d}|" for index in range(102))
    assert_text_limits(payload)


def test_long_list_item_keeps_continuation_before_nested_list():
    blocks, errors = parse_content(
        "<ol><li>" + formatted_content(51) + "<ul><li>Child</li></ul></li><li>Next</li></ol>"
    )

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert len(payload) == 2
    assert [child["type"] for child in payload[0]["numbered_list_item"]["children"]] == [
        "paragraph", "bulleted_list_item",
    ]
    assert payload_text(payload) == "".join(f"{index:03d}|" for index in range(51)) + "ChildNext"


@pytest.mark.parametrize("first_row", [False, True])
def test_table_overflow_preserves_text_within_api_limits(first_row):
    header = "" if first_row else "<tr><td>Header</td></tr>"
    blocks, errors = parse_content(
        f"<table>{header}<tr><td>{formatted_content(102)}</td></tr></table>"
    )

    assert errors == []
    payload = _convert_note_blocks(blocks)
    prefix = "" if first_row else "Header"
    assert payload_text(payload) == prefix + "".join(f"{index:03d}|" for index in range(102))
    for block in payload:
        for row in block["table"]["children"]:
            assert all(len(cell) <= 100 for cell in row["table_row"]["cells"])


def test_html_indentation_does_not_create_blank_paragraphs():
    blocks, errors = parse_content("<div>\n  <div>First</div>\n  <div>Second</div>\n</div>")

    assert errors == []
    assert [block.text_prop.text for block in blocks] == ["First", "Second"]


@pytest.mark.parametrize("content,expected", [
    ("<div>First<br/></div><div>Second<br/></div>", "First\nSecond"),
    ("<div>First</div><div><br/></div><div>Second</div>", "First\n\nSecond"),
    ("<div>Same</div><div>Same</div>", "Same\nSame"),
    ("First\n  second", "First second"),
    ("First<br/><br/>Second", "First\n\nSecond"),
])
def test_list_text_has_only_rendered_line_breaks(content, expected):
    blocks, errors = parse_content(f"<ul><li>{content}</li></ul>")

    assert errors == []
    assert blocks[0].text_prop.text == expected


def test_paragraph_placeholder_breaks_do_not_add_spacing():
    blocks, errors = parse_content("<div>First<br/></div><div>Second<br/></div>")

    assert errors == []
    assert [block.text_prop.text for block in blocks] == ["First", "Second"]


def test_intentional_blank_paragraph_is_preserved():
    blocks, errors = parse_content("<div>First</div><div><br/></div><div>Second</div>")

    assert errors == []
    assert [block.text_prop.text for block in blocks] == ["First", "", "Second"]


@pytest.mark.parametrize("container", [
    '<div style="--en-codeblock:true;">{}</div>',
    "<pre>{}</pre>",
    '<div style="white-space: pre-wrap;">{}</div>',
])
def test_preformatted_whitespace_is_preserved(container):
    text = "First\n\n  indented\n"
    blocks, errors = parse_content(container.format(text))

    assert errors == []
    assert blocks[0].text_prop.text == text


@pytest.mark.parametrize("block_kind", ["callout", "quote", "numbered_list"])
def test_long_plain_text_preserves_overflow(block_kind):
    text = "a" * 200_001
    text_prop = TextProp(text)
    if block_kind == "callout":
        block = NotionCalloutBlock(icon=chr(0x1F4A1), text_prop=text_prop)
        payload = convert_block_to_api_format(block)
        assert isinstance(payload, dict)
    elif block_kind == "quote":
        payload = _convert_quote(NotionTextBlock(text_prop=text_prop))
    else:
        payload = convert_block_to_api_format(NotionNumberedListBlock(text_prop=text_prop))

    assert payload_text(payload) == text
    assert_text_limits(payload)


def test_table_overflow_stays_valid_across_table_splits():
    content = "<table><tr><th>Header</th></tr>" + "".join(
        f"<tr><td>Row {index}</td></tr>" for index in range(98)
    ) + f"<tr><td>{formatted_content(102)}</td></tr></table>"
    blocks, errors = parse_content(content)

    assert errors == []
    payload = _convert_note_blocks(blocks)
    tables = [block for block in payload if block["type"] == "table"]
    assert len(tables) == 2
    assert all(len(block["table"]["children"]) <= 100 for block in tables)
    assert_text_limits(payload)
    data_rows = [row for block in tables for row in block["table"]["children"][1:]]
    assert payload_text(data_rows) == "".join(f"Row {index}" for index in range(98)) + "".join(
        f"{index:03d}|" for index in range(102)
    )


@pytest.mark.parametrize("sparse", [False, True])
def test_condensing_does_not_double_placeholder_breaks(sparse):
    blocks, errors = parse_content(
        "<div>First<br/></div><div>Second<br/></div>",
        rules=Rules(False, not sparse, sparse, None),
    )

    assert errors == []
    assert [block.text_prop.text for block in blocks] == ["First\nSecond"]


@pytest.mark.parametrize("sparse", [False, True])
def test_condensing_preserves_indented_paragraphs_after_blank_lines(sparse):
    blocks, errors = parse_content(
        "<h1>Ingredients</h1>"
        "<div><br/></div>"
        '<div style="padding-left:40px;">¾ cup self-rising flour</div>'
        "<div><br/></div>"
        '<div style="padding-left:40px;">½ cup chickpea flour</div>'
        "<h1>Instructions</h1><div>Mix the ingredients.</div>",
        rules=Rules(False, not sparse, sparse, None),
    )

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert [payload_text(block) for block in payload] == [
        "Ingredients", "¾ cup self-rising flour", "½ cup chickpea flour",
        "Instructions", "Mix the ingredients.",
    ]
    for block in payload[1:3]:
        assert payload_text(block["paragraph"]["rich_text"]) == ""
        assert len(block["paragraph"]["children"]) == 1


def test_extracted_nested_list_leaves_no_whitespace_line():
    blocks, errors = parse_content(
        "<ul><li>Parent<div>\n <ol><li>Child</li></ol>\n </div></li></ul>"
    )

    assert errors == []
    assert blocks[0].text_prop.text == "Parent"
    assert blocks[0].children[0].text_prop.text == "Child"


def test_nested_list_and_image_stay_between_their_surrounding_text():
    blocks, errors = parse_content(
        '<ul><li>Lead <div><ol><li>Nested</li></ol> Tail</div>'
        '<img src="https://example.com/image.png" alt="Diagram of the next step"> Last</li></ul>'
    )

    assert errors == []
    item = _convert_note_blocks(blocks)[0]["bulleted_list_item"]
    assert payload_text(item["rich_text"]) == "Lead "
    assert [child["type"] for child in item["children"]] == [
        "numbered_list_item", "paragraph", "image", "paragraph",
    ]
    assert [payload_text(child).strip() for child in item["children"]] == [
        "Nested", "Tail", "Diagram of the next step", "Last",
    ]


def test_image_and_list_in_an_html_wrapper_keep_their_positions():
    blocks, errors = parse_content(
        '<section><p>Before</p><img src="https://example.com/image.png" alt="Caption">'
        '<ol><li>First</li></ol><p>After</p></section>'
    )

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert [block["type"] for block in payload] == ["paragraph", "image", "numbered_list_item", "paragraph"]
    assert [payload_text(block) for block in payload] == ["Before", "Caption", "First", "After"]


def test_preserves_fractions_superscripts_and_subscripts():
    blocks, errors = parse_content(
        "<p>Use 2<sup><small>1</small></sup>/<sub>2</sub> oz and take B<sub>6.</sub></p>"
        "<p>10<sup>2</sup> or x<sup>y+z</sup></p>"
    )

    assert errors == []
    assert [payload_text(block) for block in _convert_note_blocks(blocks)] == [
        "Use 2¹/₂ oz and take B₆.", "10² or x^(y+z)",
    ]


def test_whitespace_only_paragraph_is_not_a_visible_blank_line():
    blocks, errors = parse_content("<div>First</div><div> \n </div><div>Second</div>")

    assert errors == []
    assert [block.text_prop.text for block in blocks] == ["First", "Second"]


def test_mixed_indentation_keeps_all_paragraphs_in_order():
    blocks, errors = parse_content(
        "<div>Heading</div>"
        '<div style="padding-left:40px;">First</div>'
        '<div style="margin-left:20px;">Second</div>'
        "<div>After</div>"
    )

    assert errors == []
    heading, after = [block["paragraph"] for block in _convert_note_blocks(blocks)]
    assert payload_text(heading["rich_text"]) == "Heading"
    assert [payload_text(child).strip() for child in heading["children"]] == ["First", "Second"]
    assert payload_text(after) == "After"


def test_wrapped_paragraphs_keep_line_breaks_and_inline_spaces():
    blocks, errors = parse_content(
        "<section><div><p><strong>One</strong> <em>two</em></p>"
        "<p>Next paragraph.</p><h4>Subheading</h4></div></section>"
    )

    assert errors == []
    assert payload_text(_convert_note_blocks(blocks)) == "One two\nNext paragraph.\nSubheading"


def test_semantic_and_css_inline_formatting():
    blocks, errors = parse_content(
        '<p><strong>Bold</strong> <em>Italic</em> '
        '<span style="font-weight: 700; text-decoration: underline line-through;">Styled</span></p>'
    )

    assert errors == []
    runs = {
        item["text"]["content"]: item["annotations"]
        for item in _convert_note_blocks(blocks)[0]["paragraph"]["rich_text"]
    }
    assert runs["Bold"]["bold"]
    assert runs["Italic"]["italic"]
    assert all(runs["Styled"][annotation] for annotation in ("bold", "underline", "strikethrough"))


@pytest.mark.parametrize("sparse", [False, True])
@pytest.mark.parametrize("container", ["<pre>{}</pre>", '<div style="white-space: pre-wrap">{}</div>'])
def test_condensing_keeps_preformatted_whitespace(container, sparse):
    text = "    first\n  second\n"
    blocks, errors = parse_content(
        "<div>Before</div>" + container.format(text) + "<div>After</div>",
        rules=Rules(False, not sparse, sparse, None),
    )

    assert errors == []
    assert [payload_text(block) for block in _convert_note_blocks(blocks)] == ["Before", text, "After"]


def test_condensing_preserves_preformatted_wrapper_with_nested_lines():
    blocks, errors = parse_content(
        '<div style="white-space: pre-wrap"><div>    First</div><div>  Second</div></div>',
        rules=Rules(False, True, False, None),
    )

    assert errors == []
    assert payload_text(_convert_note_blocks(blocks)) == "    First\n  Second"


def test_table_spans_preserve_column_alignment_and_row_groups():
    blocks, errors = parse_content(
        '<table><thead><tr><th colspan="2">Head</th><th>Third</th></tr></thead>'
        '<tbody><tr><td rowspan="0">A</td><td>B</td><td>C</td></tr>'
        '<tr><td colspan="2">D</td></tr></tbody>'
        '<tbody><tr><td>E</td><td>F</td><td>G</td></tr></tbody></table>'
    )

    assert errors == []
    table = _convert_note_blocks(blocks)[0]["table"]
    assert table["table_width"] == 3
    assert [
        [payload_text(cell) for cell in row["table_row"]["cells"]] for row in table["children"]
    ] == [["Head", "", "Third"], ["A", "B", "C"], ["", "D", ""], ["E", "F", "G"]]


def test_default_ordered_list_uses_native_blocks():
    blocks, errors = parse_content('<ol start="1"><li>First</li><li value="2">Second</li></ol>')

    assert errors == []
    first, second = [block["numbered_list_item"] for block in _convert_note_blocks(blocks)]
    assert payload_text(first["rich_text"]) == "First"
    assert payload_text(second["rich_text"]) == "Second"
    assert "list_start_index" not in first
    assert "list_start_index" not in second


@pytest.mark.parametrize(("attributes", "first", "second"), [
    ('start="2"', 2, 3), ('start="5"', 5, 9), ("reversed", 2, 1),
])
def test_custom_ordered_list_keeps_visible_numbers_and_children(attributes, first, second):
    blocks, errors = parse_content(
        f'<ol {attributes}><li>First<ul><li>Nested</li></ul></li><li value="{second}">Second</li></ol>'
    )

    assert errors == []
    first_item, second_item = [block["paragraph"] for block in _convert_note_blocks(blocks)]
    assert payload_text(first_item["rich_text"]) == f"{first}. First"
    assert payload_text(first_item["children"]) == "Nested"
    assert payload_text(second_item["rich_text"]) == f"{second}. Second"


@pytest.mark.parametrize("container", ["<div>{}</div>", "<table><tr><td>{}</td></tr></table>"])
@pytest.mark.parametrize("label_length", [2000, 2001])
def test_long_evernote_link_keeps_all_text_and_one_resolvable_reference(container, label_length):
    url = "evernote:///view/123/s1/00000000-0000-4000-8000-000000000000/"
    label = "A" * label_length
    blocks, errors = parse_content(container.format(f'<a href="{url}">{label}</a>'))

    assert errors == []
    payload = _convert_note_blocks(blocks)
    assert_text_limits(payload)
    assert payload_text(payload) == f"{label} [Evernote link]({url})"
    block = payload[0]
    if block["type"] == "table":
        runs = block["table"]["children"][0]["table_row"]["cells"][0]
    else:
        runs = block["paragraph"]["rich_text"]
    matches = [MARKDOWN_LINK_PATTERN.search(item["text"]["content"]) for item in runs]
    assert [match["url"] for match in matches if match] == [url]
