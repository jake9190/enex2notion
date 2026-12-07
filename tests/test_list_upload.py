import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from notion_client.errors import APIResponseError

from enex2notion.enex_types import EvernoteNote
from enex2notion.enex_uploader import (
    INVALID_IMAGE_URL_WARNING, _convert_note_blocks, _process_image_blocks, _upload_block_tree, _upload_note,
)
from enex2notion.note_parser.blocks import parse_note_blocks
from enex2notion.notion_blocks.embeddable import NotionImageEmbedBlock
from enex2notion.notion_blocks.minor import NotionBookmarkBlock
from enex2notion.notion_blocks.text import NotionTextBlock, TextProp
from enex2notion.notion_blocks.uploadable import NotionImageBlock


def _make_note(content):
    return EvernoteNote(
        title="Nested lists",
        created=datetime.now(timezone.utc),
        updated=datetime.now(timezone.utc),
        content=content,
        tags=[],
        author="",
        url="",
        is_webclip=False,
        is_email=False,
        resources=[],
    )


@pytest.mark.parametrize("wrapper_tag", ["div", "span"])
@pytest.mark.parametrize("list_tag,child_tag", [("ul", "ol"), ("ol", "ul")])
def test_upload_nested_lists(parse_html, wrapper_tag, list_tag, child_tag):
    content = (
        f"<{list_tag}><li><{wrapper_tag}>parent<{child_tag}><li>child"
        f"<{list_tag}><li>grandchild</li></{list_tag}></li></{child_tag}>"
        f"</{wrapper_tag}></li><li>sibling</li></{list_tag}>"
    )
    note = _make_note(content)
    wrapper = Mock()
    wrapper.create_page.return_value = {"id": "page"}
    wrapper.append_blocks.side_effect = [
        [{"id": "parent"}, {"id": "sibling"}],
        [{"id": "child"}],
        [{"id": "grandchild"}],
    ]

    result = _upload_note(
        wrapper, "root", note, parse_note_blocks(parse_html(content)),
        [], False, None, None, "notebook",
    )

    assert result[1] is False
    calls = wrapper.append_blocks.call_args_list
    assert [call.kwargs["block_id"] for call in calls] == ["page", "parent", "child"]
    assert [
        [block[block["type"]]["rich_text"][0]["text"]["content"] for block in call.kwargs["children"]]
        for call in calls
    ] == [["parent", "sibling"], ["child"], ["grandchild"]]
    list_type = "bulleted_list_item" if list_tag == "ul" else "numbered_list_item"
    child_type = "bulleted_list_item" if child_tag == "ul" else "numbered_list_item"
    assert [
        [block["type"] for block in call.kwargs["children"]] for call in calls
    ] == [[list_type, list_type], [child_type], [list_type]]


def test_upload_large_nested_list(parse_html):
    content = "<ul><li>parent<ol>" + "".join(
        f"<li>child {index}</li>" for index in range(205)
    ) + "</ol></li></ul>"
    api_blocks = _convert_note_blocks(parse_note_blocks(parse_html(content)))
    wrapper = Mock()
    wrapper.append_blocks.side_effect = lambda *, block_id, children: [
        {"id": block[block["type"]]["rich_text"][0]["text"]["content"]} for block in children
    ]

    _upload_block_tree(wrapper, "page", api_blocks)

    calls = wrapper.append_blocks.call_args_list
    assert [call.kwargs["block_id"] for call in calls] == ["page", "parent", "parent", "parent"]
    assert [len(call.kwargs["children"]) for call in calls] == [1, 100, 100, 5]
    assert [
        block["numbered_list_item"]["rich_text"][0]["text"]["content"]
        for call in calls[1:] for block in call.kwargs["children"]
    ] == [f"child {index}" for index in range(205)]
    assert all(
        "children" not in block[block["type"]]
        for call in calls for block in call.kwargs["children"]
    )


def test_ambiguous_nested_append_is_not_replayed(parse_html):
    api_blocks = _convert_note_blocks(parse_note_blocks(parse_html(
        "<ul><li>parent<ol><li>child</li></ol></li></ul>"
    )))
    wrapper = Mock()
    wrapper.append_blocks.side_effect = [
        [{"id": "parent"}], APIResponseError("service_unavailable", 503, "Write state unknown", {}, ""),
    ]

    with pytest.raises(RuntimeError, match="Write state unknown"):
        _upload_block_tree(wrapper, "page", api_blocks)

    assert [call.kwargs["block_id"] for call in wrapper.append_blocks.call_args_list] == [
        "page", "parent",
    ]


def test_nested_upload_failure_marks_partial_import(parse_html):
    content = "<ul><li>parent<ol><li>child</li></ol></li></ul>"
    wrapper = Mock()
    wrapper.create_page.return_value = {"id": "page"}
    wrapper.append_blocks.side_effect = [[{"id": "parent"}], RuntimeError("invalid child")]

    result = _upload_note(
        wrapper, "root", _make_note(content), parse_note_blocks(parse_html(content)),
        [], False, None, None, "notebook",
    )

    assert result[0] == "page"
    assert result[1] is True
    assert any("bulleted_list_item block parent: invalid child" in error for error in result[2])
    assert wrapper.append_blocks.call_count == 2


def test_rejected_nested_images_mark_import_partial_and_keep_valid_content():
    parent = NotionTextBlock(text_prop=TextProp("Parent"))
    parent.children.extend(
        NotionImageEmbedBlock(url=f"https://example.com/{name}.png")
        for name in ("bad-one", "good", "bad-two")
    )
    parent.children.append(NotionTextBlock(text_prop=TextProp("After images")))
    wrapper = Mock()
    wrapper.create_page.return_value = {"id": "page"}
    children_uploaded = []

    def append(*, block_id, children):
        rejected = [
            block for block in children
            if block["type"] == "image" and "/bad-" in block["image"]["external"]["url"]
        ]
        if rejected:
            raise APIResponseError(
                "validation_error", 400, "Content creation Failed. Fix the following:"
                + "\nInvalid image url." * len(rejected), {}, "",
            )
        if block_id == "parent":
            children_uploaded.extend(children)
            return [{"id": f"child-{index}"} for index in range(len(children))]
        return [{"id": "parent"}]

    wrapper.append_blocks.side_effect = append
    page_id, partial, errors, *_ = _upload_note(
        wrapper, "root", _make_note(""), [parent], [], True, None, None, "notebook",
    )

    assert (page_id, partial, errors) == ("page", True, [INVALID_IMAGE_URL_WARNING] * 2)
    assert [
        block["image"]["external"]["url"] if block["type"] == "image"
        else block["paragraph"]["rich_text"][0]["text"]["content"]
        for block in children_uploaded
    ] == [INVALID_IMAGE_URL_WARNING, "https://example.com/good.png", INVALID_IMAGE_URL_WARNING, "After images"]
    assert wrapper.client.pages.update.call_args.kwargs["properties"]["Partial Import"] == {"checkbox": True}


def test_mixed_validation_errors_still_stop_block_upload():
    block = {"type": "image", "image": {"type": "external", "external": {"url": "https://example.com/bad.png"}}}
    wrapper = Mock()
    wrapper.append_blocks.side_effect = APIResponseError(
        "validation_error", 400,
        "Content creation Failed. Fix the following:\nInvalid image url.\nInvalid block color.", {}, "",
    )
    errors = []
    with pytest.raises(APIResponseError, match="Invalid block color"):
        _upload_block_tree(wrapper, "page", [block], errors=errors)
    wrapper.append_blocks.assert_called_once()
    assert errors == []


def test_upload_table_keeps_inline_rows(parse_html):
    api_blocks = _convert_note_blocks(parse_note_blocks(parse_html(
        "<table><tr><td>cell</td></tr></table>"
    )))
    wrapper = Mock()
    wrapper.append_blocks.return_value = [{"id": "table"}]

    _upload_block_tree(wrapper, "page", api_blocks)

    wrapper.append_blocks.assert_called_once()
    table = wrapper.append_blocks.call_args.kwargs["children"][0]["table"]
    assert table["children"][0]["type"] == "table_row"
    assert table["children"][0]["table_row"]["cells"][0][0]["text"]["content"] == "cell"


def test_oversized_bookmark_and_inline_link_keep_text_and_record_failures():
    url = "https://example.com/" + "a" * 2000
    label = "x" * 2000
    blocks = [
        NotionBookmarkBlock(url=url),
        NotionTextBlock(text_prop=TextProp(label, [[label, [["a", url]]]])),
    ]
    wrapper = Mock()
    wrapper.create_page.return_value = {"id": "page"}
    wrapper.append_blocks.side_effect = lambda *, block_id, children: [{"id": str(i)} for i in range(len(children))]

    _, partial, failures, *_ = _upload_note(
        wrapper, "root", _make_note(""), blocks, [], False, None, None, "notebook",
    )

    assert partial
    assert [failure.split(":")[0] for failure in failures] == [
        "Invalid bookmark URL", "Invalid URL marked with broken-link icon",
    ]
    _, bookmark, paragraph = wrapper.append_blocks.call_args.kwargs["children"]
    assert url in "".join(item["text"]["content"] for item in bookmark["paragraph"]["rich_text"])
    assert paragraph["paragraph"]["rich_text"][0]["text"] == {"content": label}


def test_overlong_source_url_does_not_block_database_page_creation():
    note = _make_note("")
    note.url = "https://example.com/" + "x" * 2000
    wrapper = Mock()
    wrapper.create_page.return_value = {"id": "page"}
    wrapper.append_blocks.side_effect = lambda *, block_id, children: [{"id": str(i)} for i in range(len(children))]

    _, partial, failures, *_ = _upload_note(
        wrapper, "root", note, [], [], True, None, None, "notebook",
    )

    assert partial
    assert any("Invalid source URL" in failure for failure in failures)
    properties = wrapper.create_page.call_args.kwargs["properties"]
    assert "URL" not in properties
    assert properties["Partial Import"] == {"checkbox": True}


def test_append_batches_respect_utf8_size_and_anchor():
    blocks = [
        {"type": "paragraph", "paragraph": {"rich_text": [
            {"type": "text", "text": {"content": "漢" * 2000}} for _ in range(45)
        ]}} for _ in range(3)
    ]
    wrapper = Mock()
    wrapper.append_blocks.side_effect = [[{"id": "first"}], [{"id": "second"}], [{"id": "third"}]]
    _upload_block_tree(wrapper, "page", blocks, after="retained")
    calls = wrapper.append_blocks.call_args_list
    assert [call.kwargs["after"] for call in calls] == ["retained", "first", "second"]
    for call in calls:
        payload = {key: call.kwargs[key] for key in ("children", "after")}
        assert len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 500_000


def test_large_table_creates_first_row_inline_and_appends_remaining_rows(mocker):
    mocker.patch("enex2notion.enex_uploader.MAX_APPEND_BYTES", 280)
    rows = [
        {"type": "table_row", "table_row": {"cells": [[{"type": "text", "text": {"content": str(i) * 42}}]]}}
        for i in range(3)
    ]
    table = {"type": "table", "table": {"table_width": 1, "children": rows}}
    wrapper = Mock()
    wrapper.append_blocks.side_effect = [[{"id": "table"}], [{"id": "row-1"}, {"id": "row-2"}]]

    assert _upload_block_tree(wrapper, "page", [table]) == [{"id": "table"}]
    create, append = [call.kwargs for call in wrapper.append_blocks.call_args_list]
    assert create["children"][0]["table"]["children"] == rows[:1]
    assert append == {"block_id": "table", "children": rows[1:]}


@pytest.mark.parametrize("block_type", [
    "heading_1", "heading_2", "heading_3", "code", "image", "pdf", "file", "audio", "video", "bookmark", "divider",
])
def test_leaf_block_children_are_preserved_as_following_siblings(mocker, block_type):
    parent = NotionTextBlock(text_prop=TextProp("Parent"))
    parent.children.append(NotionTextBlock(text_prop=TextProp("Child")))
    sibling = NotionTextBlock(text_prop=TextProp("After"))
    parent_payload = {"type": block_type, block_type: {}}
    child_payload = {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": "Child"}}]}}
    sibling_payload = {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": "After"}}]}}
    mocker.patch("enex2notion.enex_uploader.convert_block_to_api_format", side_effect=[
        parent_payload, child_payload, sibling_payload,
    ])

    converted = _convert_note_blocks([parent, sibling])

    assert converted == [parent_payload, child_payload, sibling_payload]
    assert "children" not in converted[0][block_type]
    assert len(parent.children) == 1


@pytest.mark.parametrize("level", [1, 2, 3])
def test_parsed_heading_children_upload_as_siblings(parse_html, level):
    parent = parse_note_blocks(parse_html(f"<h{level}>Heading</h{level}>"))[0]
    parent.children.append(NotionTextBlock(text_prop=TextProp("Child")))
    blocks = _convert_note_blocks([parent])
    wrapper = Mock()
    wrapper.append_blocks.return_value = [{"id": "heading"}, {"id": "child"}]

    _upload_block_tree(wrapper, "page", blocks)

    wrapper.append_blocks.assert_called_once()
    call = wrapper.append_blocks.call_args
    assert call.kwargs["block_id"] == "page"
    assert [block["type"] for block in call.kwargs["children"]] == [f"heading_{level}", "paragraph"]
    assert all("children" not in block[block["type"]] for block in call.kwargs["children"])
    assert call.kwargs["children"][1]["paragraph"]["rich_text"][0]["text"]["content"] == "Child"


@pytest.mark.parametrize("block_type", [
    "paragraph", "bulleted_list_item", "numbered_list_item", "to_do", "toggle", "quote", "callout",
    "heading_1", "heading_2", "heading_3",
])
def test_supported_containers_keep_children(mocker, block_type):
    parent = NotionTextBlock(text_prop=TextProp("Parent"))
    parent.children.append(NotionTextBlock(text_prop=TextProp("Child")))
    data = {"is_toggleable": True} if block_type.startswith("heading_") else {}
    parent_payload = {"type": block_type, block_type: data}
    child_payload = {"type": "paragraph", "paragraph": {"rich_text": []}}
    mocker.patch("enex2notion.enex_uploader.convert_block_to_api_format", side_effect=[parent_payload, child_payload])

    converted = _convert_note_blocks([parent])

    assert len(converted) == 1
    assert converted[0][block_type]["children"] == [child_payload]


def test_promoted_heading_children_stay_inside_surrounding_list(parse_html):
    parent = parse_note_blocks(parse_html("<ul><li>List</li></ul>"))[0]
    heading = parse_note_blocks(parse_html("<h1>Heading</h1>"))[0]
    heading.children.append(NotionTextBlock(text_prop=TextProp("Child")))
    parent.children.append(heading)
    blocks = _convert_note_blocks([parent])
    wrapper = Mock()
    wrapper.append_blocks.side_effect = [[{"id": "list"}], [{"id": "heading"}, {"id": "child"}]]

    _upload_block_tree(wrapper, "page", blocks)

    assert [call.kwargs["block_id"] for call in wrapper.append_blocks.call_args_list] == ["page", "list"]
    assert [block["type"] for block in wrapper.append_blocks.call_args.kwargs["children"]] == ["heading_1", "paragraph"]


def test_inserted_batches_advance_anchor(parse_html):
    blocks = _convert_note_blocks(parse_note_blocks(parse_html(
        "".join(f"<div>{index}</div>" for index in range(205))
    )))
    wrapper = Mock()
    wrapper.append_blocks.side_effect = lambda **kwargs: [
        {"id": block["paragraph"]["rich_text"][0]["text"]["content"]}
        for block in kwargs["children"]
    ]
    _upload_block_tree(wrapper, "page", blocks, after="retained")
    assert [call.kwargs["after"] for call in wrapper.append_blocks.call_args_list] == [
        "retained", "99", "199",
    ]


def test_short_upload_response_keeps_returned_ids_and_stops_children():
    wrapper = Mock()
    wrapper.append_blocks.return_value = [{"id": "partial"}]
    blocks = [{"type": "paragraph", "paragraph": {"rich_text": [], "children": [
        {"type": "paragraph", "paragraph": {"rich_text": []}},
    ]}} for _ in range(2)]
    roots = []
    with pytest.raises(RuntimeError, match="expected 2, received 1"):
        _upload_block_tree(wrapper, "page", blocks, uploaded_roots=roots, after="retained")
    assert roots == [{"id": "partial"}]
    wrapper.append_blocks.assert_called_once()


@pytest.mark.parametrize("reason", [
    "File content type image/png does not match extension .jpg",
    "File extension that is not supported",
    "Expected 2 part URLs, got 0",
])
def test_rejected_image_without_disk_fallback_reports_reason(reason):
    resource = Mock(data_bin=b"image", file_name="photo.jpg", mime="image/png")
    block = NotionImageBlock(md5_hash="hash", resource=resource)
    wrapper = Mock()
    wrapper.upload_file.side_effect = ValueError(reason)

    warnings = _process_image_blocks([block], wrapper)

    assert any("photo.jpg" in warning and reason in warning for warning in warnings)
    assert block.attrs["upload_failed"] is True
    assert "file_upload_id" not in block.attrs
    wrapper.upload_file.assert_called_once()


def test_upload_worker_exception_reports_filename(mocker):
    block = NotionImageBlock(md5_hash="hash", resource=Mock(file_name="photo.jpg"))
    mocker.patch("enex2notion.enex_uploader._upload_single_file", side_effect=ValueError("worker failure"))
    warnings = _process_image_blocks([block], Mock())
    assert warnings == ["File upload failed: 'photo.jpg' - worker failure"]
    assert block.attrs["upload_failed"] is True


@pytest.mark.parametrize("saved", [False, True])
def test_rejected_image_fallback_only_suppresses_warning_when_saved(mocker, tmp_path, saved):
    block = NotionImageBlock(md5_hash="hash", resource=Mock(
        data_bin=b"image", file_name="photo.jpg", mime="image/png",
    ))
    wrapper = Mock()
    wrapper.upload_file.side_effect = ValueError("File content type rejected")
    saved_path = tmp_path / "photo.jpg" if saved else None
    save = mocker.patch("enex2notion.image_handler._save_unsupported_file", return_value=saved_path)
    failed_uploads = []
    warnings = _process_image_blocks(
        [block], wrapper, unsupported_dir=tmp_path, failed_uploads_list=failed_uploads,
    )
    save.assert_called_once()
    if saved:
        assert warnings == []
        assert failed_uploads == [{"filename": "photo.jpg", "path": str(saved_path)}]
    else:
        assert any("photo.jpg" in warning and "File content type rejected" in warning for warning in warnings)
        assert failed_uploads == []


@pytest.mark.parametrize("missing_resource", [False, True])
def test_missing_image_data_reports_warning_without_upload(missing_resource):
    resource = None if missing_resource else Mock(data_bin=b"", file_name="empty.png")
    block = NotionImageBlock(md5_hash="hash", resource=resource)
    wrapper = Mock()
    warnings = _process_image_blocks([block], wrapper)
    assert any("cannot upload" in warning for warning in warnings)
    if not missing_resource:
        assert any("empty.png" in warning for warning in warnings)
    wrapper.upload_file.assert_not_called()


def test_missing_upload_id_reports_filename():
    block = NotionImageBlock(md5_hash="hash", resource=Mock(
        data_bin=b"image", file_name="photo.png", mime="image/png",
    ))
    wrapper = Mock()
    wrapper.upload_file.return_value = None
    warnings = _process_image_blocks([block], wrapper)
    assert any("photo.png" in warning and "no file upload ID" in warning for warning in warnings)
    wrapper.upload_file.assert_called_once()
