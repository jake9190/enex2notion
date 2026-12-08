import copy
import hashlib
import json
from datetime import UTC, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from notion_client.errors import APIResponseError

from enex2notion.cli_args import parse_args
from enex2notion.cli_reimport import (
    AttachmentPreparationError, Reimporter, canonical, preview_blocks, reimport_command, state_directory,
)
from enex2notion.cli_upload import EnexUploader
from enex2notion.enex_types import EvernoteNote
from enex2notion.enex_types import EvernoteResource
from enex2notion.enex_uploader import INVALID_IMAGE_URL_WARNING, _collect_uploadable_blocks
from enex2notion.import_state import ImportRemote, edit_signature, latest_edit
from enex2notion.notion_api_wrapper import NotionAPIWrapper
from enex2notion.notion_blocks.embeddable import NotionImageEmbedBlock
from enex2notion.notion_blocks.text import NotionTextBlock, TextProp
from enex2notion.notion_blocks.uploadable import NotionAudioBlock, NotionImageBlock, NotionVideoBlock
from enex2notion.utils_static import Rules
from enex2notion.reimport_attachments import hosted_digest


def test_reimport_options():
    args = parse_args([
        "--token", "test-token", "--reimport", "--whatif", "5",
        "--skip-edited-after", "2026-09-01T10:00:00Z",
        "--skip-changed-since-import", "notes.enex",
    ])
    assert args.whatif == 5
    assert args.skip_edited_after == datetime(2026, 9, 1, 10, tzinfo=timezone.utc)
    assert args.skip_changed_since_import


@pytest.mark.parametrize("options", [
    ["--whatif", "2"],
    ["--reimport", "--whatif", "0"],
    ["--reimport", "--whatif", "-1"],
    ["--reimport", "--skip-edited-after", "2026-09-01"],
    ["--reimport", "--skip-edited-after", "bad-date"],
    ["--skip-changed-since-import"],
    ["--reimport", "--resolve-links"],
    ["--reimport", "--dry-run"],
])
def test_invalid_reimport_options(options):
    with pytest.raises(SystemExit):
        parse_args(["--token", "test-token", *options, "notes.enex"])


def test_nested_edits_are_detected():
    snapshot = {
        "page": {"id": "page", "last_edited_time": "2026-09-01T00:00:00Z"},
        "blocks": [{"id": "parent", "last_edited_time": "2026-09-01T00:00:00Z", "_children": [
            {"id": "child", "last_edited_time": "2026-09-02T00:00:00Z"},
        ]}],
    }
    before = edit_signature(snapshot)
    snapshot["blocks"][0]["_children"][0]["last_edited_time"] = "2026-09-03T00:00:00Z"
    assert edit_signature(snapshot) != before
    assert latest_edit(snapshot) == datetime(2026, 9, 3, tzinfo=timezone.utc)


def test_read_pagination(mocker):
    wrapper = NotionAPIWrapper("test-token")
    wrapper._rate_limit_delay = 0
    operation = mocker.patch.object(wrapper.client.blocks.children, "list", side_effect=[
        {"results": [1], "has_more": True, "next_cursor": "next"},
        {"results": [2], "has_more": False},
    ])
    assert ImportRemote(wrapper).children("page") == [1, 2]
    assert operation.call_args.kwargs["start_cursor"] == "next"


def make_note(title="Note", content="<div>Replacement</div>"):
    return EvernoteNote(
        title=title, created=datetime(2026, 1, 1, tzinfo=timezone.utc),
        updated=datetime(2026, 1, 2, tzinfo=timezone.utc),
        content=f"<en-note>{content}</en-note>", tags=[], author="", url="",
        is_webclip=False, is_email=False, resources=[],
    )


def make_snapshot(text="Original", edited="2026-09-01T00:00:00Z"):
    return {
        "page": {
            "id": "page", "last_edited_time": edited, "parent": {"page_id": "notebook"},
            "properties": {"title": {"type": "title", "title": [
                {"type": "text", "plain_text": "Note", "text": {"content": "Note"}},
            ]}},
        },
        "blocks": [{
            "id": "old", "last_edited_time": edited, "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]},
        }],
    }


@pytest.fixture()
def importer(tmp_path, mocker):
    args = parse_args(["--token", "test-token", "--reimport", "--mode", "PAGE", "notes.enex"])
    instance = Reimporter(mocker.Mock(), args, tmp_path, output=mocker.Mock())
    instance.remote = mocker.Mock()
    instance.remote.snapshot.return_value = make_snapshot()
    return instance


def make_plan(importer, note=None):
    return importer.plan(note or make_note(), "notebook", [make_snapshot()["page"]], None)


@pytest.mark.parametrize("page_count", [0, 2])
def test_missing_or_ambiguous_matches_are_skipped(importer, page_count):
    plan = importer.plan(make_note(), "notebook", [make_snapshot()["page"]] * page_count, None)
    assert plan["action"] == "skip"
    importer.remote.snapshot.assert_not_called()
    assert importer.wrapper.mock_calls == []


def test_matching_is_scoped_to_notebook(importer):
    page = make_snapshot()["page"]
    page["parent"] = {"page_id": "other"}
    assert importer.plan(make_note(), "notebook", [page], None)["action"] == "skip"


@pytest.mark.parametrize("cutoff,expected", [
    ("2026-08-31T23:59:59+00:00", "skip"),
    ("2026-09-01T00:00:00+00:00", "replace"),
    ("2026-08-31T20:00:00-04:00", "replace"),
])
def test_cutoff_is_strict_and_timezone_aware(importer, cutoff, expected):
    importer.args.skip_edited_after = datetime.fromisoformat(cutoff)
    assert make_plan(importer)["action"] == expected
    assert importer.wrapper.mock_calls == []


def test_since_import_skips_unknown_baseline(importer):
    importer.args.skip_changed_since_import = True
    plan = make_plan(importer)
    assert plan["action"] == "skip"
    assert "no recorded import baseline" in plan["reason"]


def test_since_import_detects_changes_and_uses_recorded_id(importer):
    note = make_note()
    importer.state.record("notebook", note, make_snapshot())
    importer.args.skip_changed_since_import = True
    page = make_snapshot()["page"]
    assert importer.plan(note, "notebook", [page, {**page, "id": "duplicate"}], None)["action"] == "replace"
    importer.remote.snapshot.return_value = make_snapshot(edited="2026-09-02T00:00:00Z")
    assert make_plan(importer)["action"] == "skip"


def test_unchanged_content_is_not_replaced(importer):
    importer.remote.snapshot.return_value = make_snapshot(text="Replacement")
    assert make_plan(importer)["action"] == "unchanged"


@pytest.mark.parametrize(("fragment", "message", "visible_text"), [
    ('<div style="--en-richlink:true;">Saved card label</div>', "Rich link missing URL", "Saved card label"),
    ('<ul><li>List label<img src="data:image/png" alt="Saved alt"></li></ul>', "Malformed media", "Saved alt"),
    ('<en-media hash="123"/>', "Malformed media", "Image or attachment unavailable"),
])
def test_reimport_recovers_from_an_individual_malformed_element(importer, fragment, message, visible_text):
    note = make_note(content=f"<div>Before</div>{fragment}<div>After</div>")
    snapshot = importer.remote.snapshot.return_value
    schema = {"title": {"type": "title"}, "Partial Import": {"type": "checkbox"}}

    plan = importer.plan(note, "notebook", [snapshot["page"]], schema)

    assert plan["action"] == "replace"
    assert any(message in failure for failure in plan["failures"])
    assert plan["properties"] == {"Partial Import": {"checkbox": True}}
    rendered = json.dumps(plan["proposed"])
    assert all(text in rendered for text in ("Before", visible_text, "After"))


def test_preview_has_no_writes(importer, tmp_path):
    importer.args.whatif = 2
    plan = make_plan(importer)
    importer.display("Note", plan)
    assert plan["action"] == "replace"
    rendered = "\n".join(call.args[0] for call in importer.output.call_args_list)
    assert "Original" in rendered and "Replacement" in rendered
    assert list(tmp_path.iterdir()) == []
    assert importer.wrapper.mock_calls == []
    with pytest.raises(RuntimeError, match="Preview cannot"):
        importer.execute(plan)


def test_canonical_attachment_reference_keeps_identity():
    assert canonical({"file_upload": {"id": "ENEX:hash:file.png"}}) == {
        "file_upload": {"id": "ENEX:hash:file.png"},
    }


def test_numbered_list_defaults_compare_equal_without_hiding_custom_numbering():
    base = {"type": "numbered_list_item", "numbered_list_item": {"color": "default"}}
    assert canonical(base) == canonical({
        **base, "numbered_list_item": {"list_start_index": 1, "list_format": "numbers"},
    })
    assert canonical(base) != canonical({
        **base, "numbered_list_item": {"list_start_index": 5},
    })


@pytest.mark.parametrize("heading_type", ["heading_1", "heading_2", "heading_3"])
def test_default_heading_toggle_compares_equal(heading_type):
    proposed = {"type": heading_type, heading_type: {"rich_text": [
        {"type": "text", "text": {"content": "Heading"}},
    ]}}
    existing = copy.deepcopy(proposed)
    existing[heading_type]["is_toggleable"] = False
    assert canonical(existing) == canonical(proposed)
    existing[heading_type]["is_toggleable"] = True
    assert canonical(existing) != canonical(proposed)


def test_empty_paragraph_representations_compare_equal():
    empty = {"type": "paragraph", "paragraph": {"rich_text": []}}
    explicit = {"type": "paragraph", "paragraph": {"rich_text": [
        {"type": "text", "text": {"content": ""}},
    ]}}
    assert canonical(empty) == canonical(explicit)
    assert canonical([empty, explicit]) != canonical([empty])
    for content in (" ", "\n", "text"):
        nonempty = copy.deepcopy(explicit)
        nonempty["paragraph"]["rich_text"][0]["text"]["content"] = content
        assert canonical(empty) != canonical(nonempty)
    with_children = copy.deepcopy(explicit)
    with_children["paragraph"]["children"] = [empty]
    assert canonical(empty) != canonical(with_children)


@pytest.mark.parametrize("level", [1, 2, 3])
def test_default_heading_toggle_does_not_replace_heading(importer, level):
    snapshot = make_snapshot(text="Heading")
    heading = snapshot["blocks"][0]
    heading["type"] = f"heading_{level}"
    heading[heading["type"]] = heading.pop("paragraph")
    heading[heading["type"]]["is_toggleable"] = False
    importer.remote.snapshot.return_value = snapshot
    plan = make_plan(importer, make_note(content=f"<h{level}>Heading</h{level}>"))
    assert plan["action"] == "unchanged"
    assert plan["retained"][0]["id"] == "old"


def test_empty_paragraph_is_retained_during_reimport(importer):
    snapshot = make_snapshot()
    snapshot["blocks"][0]["paragraph"]["rich_text"] = []
    importer.remote.snapshot.return_value = snapshot
    plan = make_plan(importer, make_note(content="<div><br/></div>"))
    assert plan["action"] == "unchanged"
    assert plan["retained"][0]["id"] == "old"
    importer.wrapper.append_blocks.assert_not_called()


def test_empty_paragraph_with_date_changes_only_updates_metadata(importer, tmp_path):
    note = make_note(content="<div><br/></div>")
    snapshot = make_snapshot()
    snapshot["blocks"][0]["paragraph"]["rich_text"] = []
    snapshot["page"]["properties"].update({
        "Created": {"date": {"start": note.created.isoformat()}},
        "Updated": {"date": {"start": note.updated.isoformat()}},
    })
    note.created = note.created.replace(minute=1, second=27)
    note.updated = note.updated.replace(minute=1, second=47)
    importer.remote.snapshot.return_value = snapshot
    schema = {"title": {"title": {}}, "Created": {"date": {}}, "Updated": {"date": {}}}
    plan = importer.plan(note, "notebook", [snapshot["page"]], schema)
    assert plan["action"] == "replace"
    assert plan["retained"][0]["id"] == "old"
    assert set(plan["properties"]) == {"Created", "Updated"}
    importer.execute(plan)
    importer.wrapper.append_blocks.assert_not_called()
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_called_once_with("page", plan["properties"])
    journal = json.loads(next((tmp_path / "reimport-backups").glob("*.json")).read_text())
    assert journal["status"] == "complete"
    assert journal["new_root_ids"] == journal["archived_ids"] == []


@pytest.mark.parametrize("created_second,updated_second", [(1, 56), (5, 50), (3, 54), (7, 44)])
@pytest.mark.parametrize("url_changed", [False, True])
def test_imported_dates_ignore_seconds_in_plan_and_preview(importer, created_second, updated_second, url_changed):
    note = make_note()
    snapshot = make_snapshot(text="Replacement")
    snapshot["page"]["properties"].update({
        "Created": {"date": {"start": note.created.isoformat()}},
        "Updated": {"date": {"start": note.updated.isoformat()}},
    })
    note.created = note.created.replace(second=created_second, microsecond=123000)
    note.updated = note.updated.replace(second=updated_second)
    if url_changed:
        note.url = "https://example.com/changed"
    importer.remote.snapshot.return_value = snapshot
    schema = {"title": {"title": {}}, "Created": {"date": {}}, "Updated": {"date": {}}, "URL": {"url": {}}}

    plan = importer.plan(note, "notebook", [snapshot["page"]], schema)

    assert plan["action"] == ("replace" if url_changed else "unchanged")
    assert plan["properties"] == ({"URL": {"url": note.url}} if url_changed else {})
    assert plan["before"]["properties"]["Created"] == plan["after"]["properties"]["Created"]
    assert plan["before"]["properties"]["Updated"] == plan["after"]["properties"]["Updated"]
    assert note.created.second == created_second
    assert note.updated.second == updated_second
    importer.display(note.title, plan)
    if not url_changed:
        assert plan["before"] == plan["after"]
        importer.output.assert_called_once_with("UNCHANGED: Note")
    assert importer.wrapper.mock_calls == []


@pytest.mark.parametrize("existing,source,expected", [
    ("2023-04-02T17:13:00Z", "2023-04-02T13:13:59-04:00", "unchanged"),
    ("2023-04-02T17:13:59Z", "2023-04-02T17:14:00Z", "replace"),
    ("2023-04-02", "2023-04-02T00:00:00Z", "replace"),
    (None, "2023-04-02T17:13:00Z", "replace"),
])
def test_imported_date_minute_boundaries_and_missing_values(importer, existing, source, expected):
    note = make_note()
    note.created = datetime.fromisoformat(source)
    snapshot = make_snapshot(text="Replacement")
    snapshot["page"]["properties"]["Created"] = {"date": {"start": existing} if existing else None}
    importer.remote.snapshot.return_value = snapshot
    plan = importer.plan(note, "notebook", [snapshot["page"]], {"title": {"title": {}}, "Created": {"date": {}}})
    assert plan["action"] == expected
    if expected == "replace":
        assert plan["properties"]["Created"]["date"]["start"] == note.created.isoformat()


@pytest.mark.parametrize("protection", ["cutoff", "baseline"])
def test_edit_protection_preserves_seconds(importer, protection):
    if protection == "cutoff":
        importer.args.skip_edited_after = datetime.fromisoformat("2026-09-01T00:00:00Z")
    else:
        importer.state.record("notebook", make_note(), make_snapshot())
        importer.args.skip_changed_since_import = True
    importer.remote.snapshot.return_value = make_snapshot(edited="2026-09-01T00:00:01Z")
    assert make_plan(importer)["action"] == "skip"
    assert importer.wrapper.mock_calls == []


def test_equivalent_url_and_date_representations_compare_equal():
    before = {
        "URL": {"url": "https://example.com/path#:~:text=dogs%20who%27ve"},
        "Created": {"date": {"start": "2026-02-26T21:32:00.000+00:00", "end": None, "time_zone": None}},
    }
    after = {
        "URL": {"url": "https://example.com/path#:~:text=dogs%20who've"},
        "Created": {"date": {"start": "2026-02-26T16:32:00-05:00"}},
    }
    assert canonical(before) == canonical(after)


def test_real_date_and_reserved_url_differences_are_preserved():
    assert canonical({"date": {"start": "2026-02-26T21:32:00Z"}}) != canonical(
        {"date": {"start": "2026-02-26T21:32:10Z"}}
    )
    assert canonical({"url": "https://example.com/a%2Fb?x=a%26b"}) != canonical(
        {"url": "https://example.com/a/b?x=a&b"}
    )


def configure_success(importer, mocker):
    original = make_snapshot()
    completed = make_snapshot(text="Replacement", edited="2026-09-02T00:00:00Z")
    completed["blocks"][0]["id"] = "new"
    staged = copy.deepcopy(original)
    staged["blocks"].extend(completed["blocks"])
    staged["page"]["last_edited_time"] = completed["page"]["last_edited_time"]
    importer.remote.snapshot.side_effect = [original, original, staged, completed]
    mocker.patch("enex2notion.cli_reimport._process_image_blocks", return_value=[])
    importer.wrapper.append_blocks.return_value = [{"id": "new"}]
    return original, staged, completed


def test_replacement_keeps_page_id_and_archives_only_after_upload(importer, mocker, tmp_path):
    plan = make_plan(importer)
    configure_success(importer, mocker)

    def archive(block_id):
        importer.wrapper.append_blocks.assert_called_once()
        assert block_id == "old"

    importer.remote.archive.side_effect = archive
    importer.execute(plan)
    assert importer.wrapper.append_blocks.call_args.kwargs["block_id"] == "page"
    importer.wrapper.create_page.assert_not_called()
    importer.remote.update_properties.assert_not_called()
    record = importer.state.get("notebook", make_note())
    assert record["page_id"] == "page"
    journal = json.loads(next((tmp_path / "reimport-backups").glob("*.json")).read_text())
    assert journal["status"] == "complete"
    assert journal["original"]["blocks"][0]["id"] == "old"


def test_reimport_preserves_promoted_children_and_preview_counts(importer, mocker, parse_html):
    from enex2notion.note_parser.blocks import parse_note_blocks

    parent = parse_note_blocks(parse_html("<h1>Heading</h1>"))[0]
    parent.children.append(NotionTextBlock(text_prop=TextProp("Child")))
    mocker.patch("enex2notion.cli_reimport.parse_note", return_value=([parent], []))
    plan = make_plan(importer)
    assert [block["type"] for block in plan["proposed"]] == ["heading_1", "paragraph"]
    original = make_snapshot()
    added = [
        {**copy.deepcopy(block), "id": f"new-{index}", "last_edited_time": "2026-09-01T00:00:00Z"}
        for index, block in enumerate(plan["proposed"])
    ]
    staged = copy.deepcopy(original)
    staged["blocks"].extend(added)
    completed = copy.deepcopy(original)
    completed["blocks"] = added
    importer.remote.snapshot.side_effect = [original, original, staged, completed]
    importer.wrapper.append_blocks.return_value = added

    importer.execute(plan)

    importer.wrapper.append_blocks.assert_called_once()
    assert importer.wrapper.append_blocks.call_args.kwargs["children"] == plan["proposed"]
    importer.remote.archive.assert_called_once_with("old")


def test_upload_failure_leaves_original_blocks_and_no_baseline(importer, mocker, tmp_path):
    plan = make_plan(importer)
    configure_success(importer, mocker)
    importer.wrapper.append_blocks.side_effect = RuntimeError("invalid block")
    with pytest.raises(RuntimeError, match="recovery record"):
        importer.execute(plan)
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_not_called()
    assert not (tmp_path / "import-state.json").exists()
    importer.remote.snapshot.side_effect = None
    assert "unresolved recovery" in make_plan(importer)["reason"]


@pytest.mark.parametrize("caption", ["", "Image description"])
def test_invalid_image_url_completes_reimport_with_recorded_failure(importer, mocker, tmp_path, caption):
    original = make_snapshot()
    original["page"]["properties"]["Partial Import"] = {"type": "checkbox", "checkbox": False}
    schema = {"title": {"type": "title"}, "Partial Import": {"type": "checkbox"}}
    importer.remote.snapshot.return_value = original
    image = NotionImageEmbedBlock(url="https://example.com/bad.png")
    if caption:
        image.attrs["caption"] = caption
    mocker.patch("enex2notion.cli_reimport.parse_note", return_value=([
        NotionTextBlock(text_prop=TextProp("Original")),
        image,
        NotionTextBlock(text_prop=TextProp("After images")),
    ], []))
    note = make_note()
    plan = importer.plan(note, "notebook", [original["page"]], schema)
    assert list(plan["retained"]) == [0]
    staged = copy.deepcopy(original)
    importer.remote.snapshot.side_effect = [original, original, staged, staged]
    anchors = []

    def append(*, block_id, children, after):
        assert block_id == "page"
        if any(block["type"] == "image" for block in children):
            raise APIResponseError("validation_error", 400, "Invalid image url.", {}, "")
        anchors.append(after)
        added = [
            {**block, "id": f"new-{len(staged['blocks']) + index}",
             "last_edited_time": original["page"]["last_edited_time"]}
            for index, block in enumerate(children)
        ]
        staged["blocks"].extend(added)
        return added

    importer.wrapper.append_blocks.side_effect = append
    importer.execute(plan)

    assert anchors == ["old", "new-1"]
    assert [
        "".join(run["text"]["content"] for run in block["paragraph"]["rich_text"])
        for block in staged["blocks"]
    ] == [
        "Original", INVALID_IMAGE_URL_WARNING + (f"\n{caption}" if caption else ""), "After images",
    ]
    importer.remote.update_properties.assert_called_once_with("page", {"Partial Import": {"checkbox": True}})
    importer.remote.archive.assert_not_called()
    assert importer.state.get("notebook", note)["failures"] == [INVALID_IMAGE_URL_WARNING]
    journal = json.loads(next((tmp_path / "reimport-backups").glob("*.json")).read_text())
    assert journal["status"] == "complete"
    assert journal["failures"] == [INVALID_IMAGE_URL_WARNING]
    assert journal["new_root_ids"] == ["new-1", "new-2"]
    importer.remote.snapshot.side_effect = None
    importer.remote.snapshot.return_value = staged
    importer.args.skip_changed_since_import = True
    assert importer.plan(note, "notebook", [staged["page"]], schema)["action"] == "replace"


def test_edit_between_plan_and_update_prevents_writes(importer, tmp_path):
    plan = make_plan(importer)
    importer.remote.snapshot.return_value = make_snapshot(edited="2026-09-02T00:00:00Z")
    with pytest.raises(RuntimeError, match="changed after planning"):
        importer.execute(plan)
    assert importer.wrapper.mock_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("returned_ids", [[], ["new", "extra"]])
def test_unexpected_upload_count_records_response_and_preserves_original(importer, mocker, tmp_path, returned_ids):
    plan = make_plan(importer)
    configure_success(importer, mocker)
    importer.wrapper.append_blocks.return_value = [{"id": block_id} for block_id in returned_ids]
    with pytest.raises(RuntimeError, match=f"expected 1, received {len(returned_ids)}"):
        importer.execute(plan)
    importer.wrapper.append_blocks.assert_called_once()
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_not_called()
    journal = json.loads(next((tmp_path / "reimport-backups").glob("*.json")).read_text())
    assert journal["status"] == "incomplete"
    assert journal["new_root_ids"] == returned_ids
    assert journal["archived_ids"] == []
    assert not (tmp_path / "import-state.json").exists()


def test_edit_during_upload_prevents_archiving(importer, mocker):
    plan = make_plan(importer)
    original, staged, _ = configure_success(importer, mocker)
    staged["blocks"][0]["last_edited_time"] = "2026-09-03T00:00:00Z"
    importer.remote.snapshot.side_effect = [original, original, staged]
    with pytest.raises(RuntimeError, match="Original content changed"):
        importer.execute(plan)
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_not_called()


@pytest.mark.parametrize("returned_ids", [["old"], ["old", "new"]])
def test_recovery_never_labels_original_blocks_as_new(importer, mocker, tmp_path, returned_ids):
    plan = make_plan(importer)
    configure_success(importer, mocker)
    importer.wrapper.append_blocks.return_value = [{"id": block_id} for block_id in returned_ids]
    with pytest.raises(RuntimeError, match="recovery record"):
        importer.execute(plan)
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_not_called()
    journal = json.loads(next((tmp_path / "reimport-backups").glob("*.json")).read_text())
    assert journal["status"] == "incomplete"
    assert journal["new_root_ids"] == [block_id for block_id in returned_ids if block_id != "old"]


def test_database_properties_leave_custom_fields_alone(importer):
    schema = {
        "Name": {"type": "title"}, "Tags": {"type": "multi_select"},
        "URL": {"type": "url"}, "Personal URL": {"type": "url"},
        "Workflow": {"type": "multi_select"}, "Review date": {"type": "date"},
    }
    plan = importer.plan(make_note(), "notebook", [make_snapshot()["page"]], schema)
    assert set(plan["properties"]) == {"Name"}


@pytest.mark.parametrize("content_changed", [False, True])
def test_matching_tags_ignore_option_metadata_and_order(importer, content_changed):
    note = make_note()
    note.tags = ["Favorites", "Breakfast"]
    snapshot = make_snapshot(text="Original" if content_changed else "Replacement")
    options = [
        {"name": "Breakfast", "id": "breakfast", "color": "red"},
        {"name": "Favorites", "id": "favorites", "color": "green"},
    ]
    snapshot["page"]["properties"]["Tags"] = {"multi_select": options}
    importer.remote.snapshot.return_value = snapshot
    schema = {"title": {"type": "title"}, "Tags": {"type": "multi_select"}}

    plan = importer.plan(note, "notebook", [snapshot["page"]], schema)

    assert plan["action"] == ("replace" if content_changed else "unchanged")
    assert plan["properties"] == {}
    assert plan["before"]["properties"]["Tags"] == plan["after"]["properties"]["Tags"]
    importer.display(note.title, plan)
    diff_lines = [call.args[0] for call in importer.output.call_args_list if call.args[0].startswith(("+", "-"))]
    assert all(not any(tag in line for tag in note.tags) for line in diff_lines)
    assert options[0]["color"] == "red"


@pytest.mark.parametrize("tags", [["Breakfast", "Dinner"], []])
def test_changed_tag_membership_is_planned_for_update(importer, tags):
    note = make_note()
    note.tags = tags
    snapshot = make_snapshot(text="Replacement")
    snapshot["page"]["properties"]["Tags"] = {"multi_select": [
        {"name": "Breakfast", "id": "breakfast", "color": "red"},
        {"name": "Favorites", "id": "favorites", "color": "green"},
    ]}
    importer.remote.snapshot.return_value = snapshot
    schema = {"title": {"type": "title"}, "Tags": {"type": "multi_select"}}

    plan = importer.plan(note, "notebook", [snapshot["page"]], schema)

    assert plan["action"] == "replace"
    assert plan["properties"] == {"Tags": {"multi_select": [{"name": tag} for tag in tags]}}


@pytest.mark.parametrize("tags,reason", [
    ([str(index) for index in range(101)], "100 multi-select options"),
    (["tag, with comma"], "containing a comma"),
])
def test_reimport_rejects_invalid_tags_before_writes(importer, tags, reason):
    note = make_note()
    note.tags = tags
    schema = {"Name": {"type": "title"}, "Tags": {"type": "multi_select"}}
    plan = importer.plan(note, "notebook", [make_snapshot()["page"]], schema)
    assert plan["action"] == "skip"
    assert reason in plan["reason"]
    importer.wrapper.append_blocks.assert_not_called()
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_not_called()


def test_reimport_records_overlong_links_with_readable_text(importer, mocker):
    url = "https://example.com/" + "x" * 2000
    note = make_note(content=f'<div><a href="{url}">Readable label</a></div>')
    plan = make_plan(importer, note)
    assert plan["action"] == "replace"
    assert len(plan["failures"]) == 1
    configure_success(importer, mocker)

    importer.execute(plan)

    block = importer.wrapper.append_blocks.call_args.kwargs["children"][0]
    text = block["paragraph"]["rich_text"][0]["text"]
    assert text["content"].endswith("Readable label")
    assert "link" not in text
    assert importer.state.get("notebook", note)["failures"] == plan["failures"]


def test_command_whatif_limit_is_global_and_read_only(tmp_path, mocker, capsys):
    args = parse_args([
        "--token", "test-token", "--reimport", "--whatif", "1", "--mode", "PAGE",
        "--operations-dir", str(tmp_path / "not-created"), "first.enex", "second.enex",
    ])
    wrapper = mocker.Mock()
    mocker.patch("enex2notion.cli_reimport.get_notion_wrapper", return_value=wrapper)
    remote = mocker.Mock()
    mocker.patch("enex2notion.cli_reimport.ImportRemote", return_value=remote)
    remote.search.return_value = [{"id": "root", "object": "page"}]
    wrapper.find_children.return_value = [{"id": "notebook", "object": "page", "parent": {"page_id": "root"}}]
    remote.notebook_pages.return_value = [make_snapshot()["page"]]
    remote.snapshot.return_value = make_snapshot()
    parse = mocker.patch("enex2notion.cli_reimport.parse_all_notes", return_value=SimpleNamespace(results=[
        SimpleNamespace(note=make_note(), failed=False),
        SimpleNamespace(note=make_note(title="Second"), failed=False),
    ]))
    reimport_command(args)
    assert "WHATIF: 1 notes examined" in capsys.readouterr().out
    parse.assert_called_once()
    assert wrapper.mock_calls == [mocker.call.find_children("root", "first", "page")]
    remote.archive.assert_not_called()
    remote.update_properties.assert_not_called()
    assert not (tmp_path / "not-created").exists()


def test_reimport_continues_after_attachment_preparation_failure(tmp_path, mocker, capsys):
    args = parse_args([
        "--token", "test-token", "--reimport", "--mode", "PAGE",
        "--operations-dir", str(tmp_path), "notes.enex",
    ])
    wrapper = mocker.patch("enex2notion.cli_reimport.get_notion_wrapper").return_value
    remote = mocker.patch("enex2notion.cli_reimport.ImportRemote").return_value
    remote.search.return_value = [{"id": "root", "object": "page"}]
    wrapper.find_children.return_value = [{"id": "notebook", "object": "page", "parent": {"page_id": "root"}}]
    notes = [make_note(title="Attachment failed"), make_note(title="Next note")]
    mocker.patch("enex2notion.cli_reimport.parse_all_notes", return_value=SimpleNamespace(
        results=[SimpleNamespace(note=note, failed=False) for note in notes],
    ))
    mocker.patch.object(Reimporter, "plan", side_effect=[
        {"action": "replace", "note": note} for note in notes
    ])
    mocker.patch.object(Reimporter, "display")
    execute = mocker.patch.object(Reimporter, "execute", side_effect=[
        AttachmentPreparationError("File content type rejected"), None,
    ])

    reimport_command(args)

    assert [call.args[0]["note"] for call in execute.call_args_list] == notes
    output = capsys.readouterr().out
    assert "FAILED: Attachment failed (File content type rejected)" in output
    assert "1 replaced, 0 unchanged, 0 skipped, 1 failed" in output


@pytest.mark.parametrize("block_class", [NotionImageBlock, NotionAudioBlock, NotionVideoBlock])
def test_attachment_preview_does_not_upload_or_mutate(block_class):
    resource = EvernoteResource(b"content", 7, "hash", "application/octet-stream", "attachment.bin")
    block = block_class(md5_hash="hash", resource=resource)
    payload = preview_blocks([block])
    assert payload[0][payload[0]["type"]]["file_upload"]["id"] == "ENEX:hash:attachment.bin"
    assert "file_upload_id" not in block.attrs
    found = []
    _collect_uploadable_blocks([block], found)
    assert found == [block]


@pytest.mark.parametrize("errors", [[], [INVALID_IMAGE_URL_WARNING]])
def test_successful_import_records_baseline(tmp_path, mocker, errors):
    wrapper = mocker.Mock()
    mocker.patch("enex2notion.cli_upload.ExceptionTracker")
    remote = mocker.patch("enex2notion.cli_upload.ImportRemote").return_value
    remote.snapshot.return_value = make_snapshot()
    uploader = EnexUploader(wrapper, "root", "PAGE", None, Rules(False, False, False, None), working_dir=tmp_path)
    uploader.notebook_root = "notebook"
    mocker.patch.object(uploader, "_parse_note", return_value=([NotionTextBlock(text_prop=TextProp("text"))], []))
    mocker.patch.object(uploader, "_upload_note", return_value=("page", bool(errors), errors, [], {}))
    assert uploader._upload_single_note(make_note(), 1, 1, "notebook", None) == ("success", None)
    record = uploader.import_state.get("notebook", make_note())
    assert record["signature"] == edit_signature(make_snapshot())
    assert record.get("failures", []) == errors
    assert (tmp_path / "import-state.json").exists()


def test_reimport_uses_the_shared_database_query(mocker):
    wrapper = mocker.Mock()
    wrapper.list_database_pages.return_value = [{"id": "first"}, {"id": "second"}]
    assert ImportRemote(wrapper).notebook_pages("notebook", "DB") == [{"id": "first"}, {"id": "second"}]
    wrapper.list_database_pages.assert_called_once_with("notebook")


def test_preview_cli_does_not_open_log_file(mocker):
    from enex2notion.cli import cli

    logging = mocker.patch("enex2notion.cli.setup_logging")
    for name in ("validate_python_version", "validate_requirements", "check_optional_tools", "_upload_cli"):
        mocker.patch(f"enex2notion.cli.{name}")
    cli(["--token", "test-token", "--reimport", "--whatif", "1", "--log", "not-written.log", "notes.enex"])
    logging.assert_called_once_with(False, None)


def test_state_directory_matches_regular_import_priority(tmp_path):
    args = parse_args(["--token", "test-token", "--reimport", "notes.enex"])
    assert state_directory(args) == Path.cwd()
    args.done_file = Path("relative/progress.txt")
    assert state_directory(args) == Path.cwd()
    args.unsupported_files = tmp_path / "unsupported"
    assert state_directory(args) == tmp_path
    args.done_file = tmp_path / "progress" / "done.txt"
    assert state_directory(args) == tmp_path / "progress"
    args.operations_dir = tmp_path / "operations"
    assert state_directory(args) == tmp_path / "operations"


def test_reimport_root_search_uses_the_shared_search(mocker):
    wrapper = mocker.Mock()
    wrapper.search_pages.return_value = [{"id": "root", "object": "page"}]
    assert ImportRemote(wrapper).search("Root") == [{"id": "root", "object": "page"}]
    wrapper.search_pages.assert_called_once_with("Root", include_databases=True)


def test_last_editor_fallback_requires_every_block(importer):
    importer.args.skip_changed_since_import = True
    importer.args.allow_importer_last_edit = True
    importer.importer_id = "importer-bot"
    snapshot = make_snapshot()
    snapshot["page"]["last_edited_by"] = {"id": "importer-bot"}
    snapshot["blocks"][0]["last_edited_by"] = {"id": "importer-bot"}
    snapshot["blocks"][0]["_children"] = [{
        "id": "child", "type": "paragraph", "last_edited_time": "2026-09-01T00:00:00Z",
        "last_edited_by": {"id": "importer-bot"}, "paragraph": {"rich_text": []},
    }]
    importer.remote.snapshot.return_value = snapshot
    assert make_plan(importer)["action"] == "replace"
    assert make_plan(importer)["editor_fallback"] is True
    snapshot["blocks"][0]["_children"][0]["last_edited_by"] = {"id": "human"}
    assert make_plan(importer)["action"] == "skip"
    snapshot["blocks"][0]["_children"][0].pop("last_edited_by")
    assert make_plan(importer)["action"] == "skip"


def test_last_editor_fallback_never_overrides_baseline_or_cutoff(importer):
    importer.args.skip_changed_since_import = True
    importer.args.allow_importer_last_edit = True
    importer.importer_id = "importer-bot"
    snapshot = make_snapshot()
    for value in [snapshot["page"], *snapshot["blocks"]]:
        value["last_edited_by"] = {"id": "importer-bot"}
    importer.remote.snapshot.return_value = snapshot
    importer.args.skip_edited_after = datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert make_plan(importer)["action"] == "skip"
    importer.args.skip_edited_after = None
    importer.state.record("notebook", make_note(), make_snapshot(edited="2026-08-01T00:00:00Z"))
    assert make_plan(importer)["action"] == "skip"


def test_fallback_verifies_integration_id_not_display_name(importer):
    importer.args.skip_changed_since_import = True
    importer.args.allow_importer_last_edit = True
    importer.remote.call.return_value = {"id": "real-bot", "type": "bot", "name": "enex2notion"}
    snapshot = make_snapshot()
    for value in [snapshot["page"], *snapshot["blocks"]]:
        value["last_edited_by"] = {"id": "different-bot", "name": "enex2notion"}
    importer.remote.snapshot.return_value = snapshot
    assert make_plan(importer)["action"] == "skip"
    assert importer.importer_id == "real-bot"


@pytest.mark.parametrize(
    "edited,expected",
    [
        ("2026-09-01T00:00:00Z", "replace"),
        ("2026-09-01T00:00:05Z", "replace"),
        ("2026-08-31T20:00:05-04:00", "replace"),
        ("2026-09-01T00:00:05.001Z", "skip"),
        ("2026-09-01T00:01:00Z", "skip"),
    ],
)
def test_initial_edit_window(importer, edited, expected):
    importer.args.skip_changed_since_import = True
    importer.args.allow_initial_edit_window = 5
    snapshot = make_snapshot(edited=edited)
    snapshot["page"]["created_time"] = "2026-09-01T00:00:00Z"
    importer.remote.snapshot.return_value = snapshot
    plan = make_plan(importer)
    assert plan["action"] == expected
    if expected == "replace":
        assert plan["initial_window_fallback"] is True
        importer.display("Note", plan)
        assert any("within 5s" in call.args[0] for call in importer.output.call_args_list)
    importer.remote.call.assert_not_called()


@pytest.mark.parametrize("created", [None, "invalid", "2026-09-01T00:00:00"])
def test_initial_edit_window_requires_valid_creation_time(importer, created):
    importer.args.skip_changed_since_import = True
    importer.args.allow_initial_edit_window = 5
    snapshot = make_snapshot()
    if created is not None:
        snapshot["page"]["created_time"] = created
    importer.remote.snapshot.return_value = snapshot
    assert make_plan(importer)["action"] == "skip"


def test_initial_edit_window_checks_nested_edits_and_preserves_safeguards(importer):
    importer.args.skip_changed_since_import = True
    importer.args.allow_initial_edit_window = 5
    snapshot = make_snapshot()
    snapshot["page"]["created_time"] = "2026-09-01T00:00:00Z"
    snapshot["blocks"][0]["_children"] = [
        {
            "id": "child",
            "type": "paragraph",
            "last_edited_time": "2026-09-01T00:00:06Z",
            "paragraph": {"rich_text": []},
        }
    ]
    importer.remote.snapshot.return_value = snapshot
    assert make_plan(importer)["action"] == "skip"
    snapshot["blocks"][0]["_children"][0]["last_edited_time"] = "2026-09-01T00:00:05Z"
    assert make_plan(importer)["action"] == "replace"
    importer.args.skip_edited_after = datetime(2026, 9, 1, tzinfo=UTC)
    assert make_plan(importer)["action"] == "skip"
    importer.args.skip_edited_after = None
    importer.state.record("notebook", make_note(), make_snapshot(edited="2026-08-01T00:00:00Z"))
    assert make_plan(importer)["action"] == "skip"


def test_named_editor_fallback_resolves_old_integration_and_caches(importer):
    importer.args.skip_changed_since_import = True
    importer.args.allow_last_editor = ["enex2notion", "Trusted editor"]
    importer.args.allow_importer_last_edit = True
    snapshot = make_snapshot()
    for value in [snapshot["page"], *snapshot["blocks"]]:
        value["last_edited_by"] = {"id": "old-bot"}
    snapshot["blocks"][0]["_children"] = [
        {
            "id": "child",
            "type": "paragraph",
            "last_edited_time": "2026-09-01T00:00:00Z",
            "last_edited_by": {"id": "trusted-user"},
            "paragraph": {"rich_text": []},
        }
    ]
    importer.remote.snapshot.return_value = snapshot
    importer.remote.call.side_effect = lambda function, user_id: {
        "id": user_id,
        "name": "enex2notion" if user_id == "old-bot" else "Trusted editor",
    }
    plan = make_plan(importer)
    assert plan["action"] == "replace"
    assert plan["named_editor_fallback"] is True
    assert plan["editor_fallback"] is False
    assert importer.importer_id is None
    assert make_plan(importer)["action"] == "replace"
    assert importer.remote.call.call_count == 2
    importer.display("Note", plan)
    assert any("names are not unique" in call.args[0] for call in importer.output.call_args_list)
    importer.args.skip_edited_after = datetime(2026, 8, 1, tzinfo=UTC)
    assert make_plan(importer)["action"] == "skip"
    importer.args.skip_edited_after = None
    importer.state.record("notebook", make_note(), make_snapshot(edited="2026-08-01T00:00:00Z"))
    assert make_plan(importer)["action"] == "skip"


@pytest.mark.parametrize(
    "user",
    [
        {"id": "old-bot", "name": "Enex2notion"},
        {"id": "different-bot", "name": "enex2notion"},
        {"id": "old-bot"},
        RuntimeError("User unavailable"),
    ],
)
def test_named_editor_fallback_rejects_unverified_names(importer, user):
    importer.args.skip_changed_since_import = True
    importer.args.allow_last_editor = ["enex2notion"]
    snapshot = make_snapshot()
    for value in [snapshot["page"], *snapshot["blocks"]]:
        value["last_edited_by"] = {"id": "old-bot", "name": "enex2notion"}
    importer.remote.snapshot.return_value = snapshot
    if isinstance(user, Exception):
        importer.remote.call.side_effect = user
    else:
        importer.remote.call.return_value = user
    assert make_plan(importer)["action"] == "skip"


def test_named_editor_fallback_requires_every_nested_editor(importer):
    importer.args.skip_changed_since_import = True
    importer.args.allow_last_editor = ["enex2notion"]
    snapshot = make_snapshot()
    for value in [snapshot["page"], *snapshot["blocks"]]:
        value["last_edited_by"] = {"id": "old-bot"}
    child = {
        "id": "child",
        "type": "paragraph",
        "last_edited_time": "2026-09-01T00:00:00Z",
        "paragraph": {"rich_text": []},
    }
    snapshot["blocks"][0]["_children"] = [child]
    importer.remote.snapshot.return_value = snapshot
    importer.remote.call.side_effect = lambda function, user_id: {
        "id": user_id,
        "name": "enex2notion" if user_id == "old-bot" else "Other editor",
    }
    assert make_plan(importer)["action"] == "skip"
    child["last_edited_by"] = {"id": "human"}
    assert make_plan(importer)["action"] == "skip"


def test_initial_window_does_not_require_editor_identity(importer):
    importer.args.skip_changed_since_import = True
    importer.args.allow_initial_edit_window = 5
    importer.args.allow_last_editor = ["enex2notion"]
    importer.args.allow_importer_last_edit = True
    snapshot = make_snapshot()
    snapshot["page"]["created_time"] = "2026-09-01T00:00:00Z"
    importer.remote.snapshot.return_value = snapshot
    assert make_plan(importer)["action"] == "replace"
    importer.remote.call.assert_not_called()


def test_editor_id_fallback_without_user_lookup(importer):
    trusted = "3b53f7bc-a447-8135-9613-002700121564"
    other = "3d53f7bc-a447-811c-814e-0027f95492bc"
    importer.args.skip_changed_since_import = True
    importer.args.allow_last_editor_id = [trusted, other]
    importer.args.allow_last_editor = ["enex2notion"]
    importer.args.allow_importer_last_edit = True
    snapshot = make_snapshot()
    for value in [snapshot["page"], *snapshot["blocks"]]:
        value["last_edited_by"] = {"id": trusted.replace("-", "")}
    snapshot["blocks"][0]["_children"] = [
        {
            "id": "child",
            "type": "paragraph",
            "last_edited_time": "2026-09-01T00:00:00Z",
            "last_edited_by": {"id": other},
            "paragraph": {"rich_text": []},
        }
    ]
    importer.remote.snapshot.return_value = snapshot
    importer.remote.call.side_effect = RuntimeError(
        "Personal access tokens can only retrieve their own authorized user."
    )
    plan = make_plan(importer)
    assert plan["action"] == "replace"
    assert plan["id_editor_fallback"] is True
    assert plan["named_editor_fallback"] is False
    assert plan["editor_fallback"] is False
    importer.remote.call.assert_not_called()
    importer.display("Note", plan)
    assert any("editor-ID fallback" in call.args[0] for call in importer.output.call_args_list)
    importer.args.skip_edited_after = datetime(2026, 8, 1, tzinfo=UTC)
    assert make_plan(importer)["action"] == "skip"
    importer.args.skip_edited_after = None
    importer.state.record("notebook", make_note(), make_snapshot(edited="2026-08-01T00:00:00Z"))
    assert make_plan(importer)["action"] == "skip"
    importer.remote.call.assert_not_called()


@pytest.mark.parametrize("location", ["page", "block", "child"])
@pytest.mark.parametrize("editor", [None, "unlisted-user"])
def test_editor_id_fallback_rejects_missing_or_unlisted_editors(importer, location, editor):
    trusted = "3b53f7bc-a447-8135-9613-002700121564"
    importer.args.skip_changed_since_import = True
    importer.args.allow_last_editor_id = [trusted]
    snapshot = make_snapshot()
    child = {
        "id": "child",
        "type": "paragraph",
        "last_edited_time": "2026-09-01T00:00:00Z",
        "paragraph": {"rich_text": []},
    }
    snapshot["blocks"][0]["_children"] = [child]
    values = {"page": snapshot["page"], "block": snapshot["blocks"][0], "child": child}
    for value in values.values():
        value["last_edited_by"] = {"id": trusted}
    values[location]["last_edited_by"] = {"id": editor}
    importer.remote.snapshot.return_value = snapshot
    assert make_plan(importer)["action"] == "skip"
    importer.remote.call.assert_not_called()


def test_editor_id_options_parse():
    trusted = "3b53f7bc-a447-8135-9613-002700121564"
    args = parse_args(
        [
            "--token",
            "test-token",
            "--reimport",
            "--skip-changed-since-import",
            "--allow-last-editor-id",
            trusted.replace("-", ""),
            "--allow-last-editor-id",
            trusted,
            "notes.enex",
        ]
    )
    assert args.allow_last_editor_id == [trusted, trusted]


def test_new_fallback_options_parse():
    args = parse_args(
        [
            "--token",
            "test-token",
            "--reimport",
            "--skip-changed-since-import",
            "--allow-initial-edit-window",
            "5",
            "--allow-last-editor",
            "enex2notion",
            "--allow-last-editor",
            "Trusted editor",
            "notes.enex",
        ]
    )
    assert args.allow_initial_edit_window == 5
    assert args.allow_last_editor == ["enex2notion", "Trusted editor"]


@pytest.mark.parametrize(
    "options",
    [
        ["--allow-importer-last-edit"],
        ["--notebook-id", "db"],
        ["--allow-initial-edit-window", "5"],
        ["--allow-last-editor", "enex2notion"],
        ["--allow-last-editor-id", "3b53f7bc-a447-8135-9613-002700121564"],
        ["--reimport", "--skip-changed-since-import", "--allow-last-editor-id", "invalid"],
        ["--reimport", "--skip-changed-since-import", "--allow-last-editor-id", " "],
        ["--reimport", "--skip-changed-since-import", "--allow-initial-edit-window", "0"],
        ["--reimport", "--skip-changed-since-import", "--allow-initial-edit-window", "-1"],
        ["--reimport", "--skip-changed-since-import", "--allow-initial-edit-window", "5s"],
        ["--reimport", "--skip-changed-since-import", "--allow-last-editor", " "],
    ],
)
def test_new_options_require_explicit_safeguards(options):
    with pytest.raises(SystemExit):
        parse_args(["--token", "test-token", *options, "notes.enex"])


@pytest.mark.parametrize("parent_id,expected", [("root", "would replace"), ("other-root", "0 would replace")])
def test_explicit_notebook_id_remains_root_scoped(tmp_path, mocker, capsys, parent_id, expected):
    args = parse_args(
        [
            "--token",
            "test-token",
            "--reimport",
            "--whatif",
            "1",
            "--mode",
            "PAGE",
            "--notebook-id",
            "notebook",
            "--operations-dir",
            str(tmp_path),
            "renamed-export.enex",
        ]
    )
    wrapper = mocker.Mock()
    mocker.patch("enex2notion.cli_reimport.get_notion_wrapper", return_value=wrapper)
    remote = mocker.patch("enex2notion.cli_reimport.ImportRemote").return_value
    remote.search.return_value = [{"id": "root", "object": "page"}]
    remote.page.return_value = {"id": "notebook", "object": "page", "parent": {"page_id": parent_id}}
    remote.notebook_pages.return_value = [make_snapshot()["page"]]
    remote.snapshot.return_value = make_snapshot()
    mocker.patch(
        "enex2notion.cli_reimport.parse_all_notes",
        return_value=SimpleNamespace(
            results=[
                SimpleNamespace(note=make_note(), failed=False),
            ]
        ),
    )

    reimport_command(args)

    output = capsys.readouterr().out
    assert expected in output
    remote.search.assert_called_once_with(args.root_page)
    remote.page.assert_called_once_with("notebook")
    if parent_id == "other-root":
        remote.notebook_pages.assert_not_called()
        assert "--mode PAGE" in output and "0 matching notebooks" in output
    else:
        assert "1 would replace" in output
    assert wrapper.mock_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "error_type,continues",
    [(AttachmentPreparationError, True), (RuntimeError, False)],
)
def test_reimport_command_continues_only_after_attachment_preparation_failure(
    tmp_path, mocker, capsys, error_type, continues,
):
    args = parse_args([
        "--token", "test-token", "--reimport", "--mode", "PAGE", "--notebook-id", "notebook",
        "--root-page", "WORKSPACE", "--operations-dir", str(tmp_path), "notes.enex",
    ])
    first_note, next_note = make_note("First"), make_note("Next")
    mocker.patch("enex2notion.cli_reimport.get_notion_wrapper")
    importer = mocker.patch("enex2notion.cli_reimport.Reimporter").return_value
    importer.remote.page.return_value = {
        "id": "notebook", "object": "page", "parent": {"type": "workspace", "workspace": True},
    }
    importer.remote.notebook_pages.return_value = []
    importer.plan.return_value = {"action": "replace"}
    importer.execute.side_effect = [error_type("upload failed; original note preserved"), None]
    mocker.patch(
        "enex2notion.cli_reimport.parse_all_notes",
        return_value=SimpleNamespace(results=[
            SimpleNamespace(note=first_note, failed=False),
            SimpleNamespace(note=next_note, failed=False),
        ]),
    )

    if continues:
        reimport_command(args)
        assert importer.execute.call_count == 2
        importer.output.assert_any_call("FAILED: First (upload failed; original note preserved)")
        assert "1 replaced, 0 unchanged, 0 skipped, 1 failed" in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match="upload failed"):
            reimport_command(args)
        assert importer.execute.call_count == 1


def attachment_note_and_snapshot(kind="pdf", mime="application/pdf", suffix="<div>Replacement</div>"):
    data = b"verified file bytes"
    digest = hashlib.md5(data).hexdigest()
    resource = EvernoteResource(data, len(data), digest, mime, "file.bin")
    note = make_note(content=f'<en-media type="{mime}" hash="{digest}"/>{suffix}')
    note.resources = [resource]
    snapshot = make_snapshot()
    snapshot["blocks"].insert(
        0,
        {
            "id": "file-block",
            "type": kind,
            "last_edited_time": "2026-09-01T00:00:00Z",
            kind: {
                "type": "file",
                "file": {"url": "https://prod-files-secure.s3.us-west-2.amazonaws.com/file.bin?signature=temporary"},
            },
        },
    )
    return note, snapshot, (len(data), hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize(
    "kind,mime",
    [
        ("pdf", "application/pdf"),
        ("image", "image/png"),
        ("audio", "audio/mpeg"),
        ("video", "video/mp4"),
        ("file", "application/octet-stream"),
    ],
)
def test_verified_files_are_retained_beside_changed_text(importer, mocker, kind, mime):
    note, snapshot, digest = attachment_note_and_snapshot(kind, mime)
    importer.remote.snapshot.return_value = snapshot
    download = mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=digest)
    plan = make_plan(importer, note)
    assert plan["action"] == "replace"
    assert plan["retained"] == {0: snapshot["blocks"][0]}
    assert plan["before"]["blocks"][0] == plan["after"]["blocks"][0]
    importer.display("Note", plan)
    assert any("upload 0 attachments" in call.args[0] for call in importer.output.call_args_list)
    make_plan(importer, note)
    download.assert_called_once()
    assert importer.wrapper.mock_calls == []


def test_file_only_note_is_unchanged_after_verification(importer, mocker):
    note, snapshot, digest = attachment_note_and_snapshot(suffix="")
    snapshot["blocks"].pop()
    importer.remote.snapshot.return_value = snapshot
    mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=digest)
    assert make_plan(importer, note)["action"] == "unchanged"


@pytest.mark.parametrize("verified", [None, (19, "different-content")])
def test_same_filename_does_not_prove_file_identity(importer, mocker, verified):
    note, snapshot, _ = attachment_note_and_snapshot()
    importer.remote.snapshot.return_value = snapshot
    mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=verified)
    plan = make_plan(importer, note)
    assert plan["retained"] == {}
    assert "file_upload" in plan["after"]["blocks"][0]["pdf"]
    importer.display("Note", plan)
    rendered = "\n".join(call.args[0] for call in importer.output.call_args_list)
    assert "signature=temporary" not in rendered
    assert "signature=temporary" in plan["snapshot"]["blocks"][0]["pdf"]["file"]["url"]


@pytest.mark.parametrize("failure", ["rejected", "validation"])
def test_attachment_preparation_failure_records_failure_without_blocking_retry(importer, mocker, tmp_path, failure):
    note, original, _ = attachment_note_and_snapshot("image", "image/png")
    importer.remote.snapshot.return_value = original
    mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=None)
    plan = make_plan(importer, note)
    if failure == "rejected":
        importer.wrapper.upload_file.side_effect = ValueError("File content type rejected")
    else:
        mocker.patch("enex2notion.cli_reimport._process_image_blocks", return_value=[])

    with pytest.raises(AttachmentPreparationError, match="original note preserved") as error:
        importer.execute(plan)

    assert note.resources[0].file_name in str(error.value)
    if failure == "rejected":
        assert "File content type rejected" in str(error.value)
    importer.wrapper.append_blocks.assert_not_called()
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_not_called()
    assert not (tmp_path / "reimport-backups").exists()
    assert not (tmp_path / "import-state.json").exists()
    record = json.loads(next((tmp_path / "reimport-failures").glob("*.json")).read_text(encoding="utf-8"))
    assert record["status"] == "attachment_preparation_failed"
    assert note.resources[0].file_name in record["failures"][0]
    assert make_plan(importer, note)["action"] == "replace"


def test_execution_never_uploads_or_archives_retained_file(importer, mocker):
    note, original, digest = attachment_note_and_snapshot()
    importer.remote.snapshot.return_value = original
    mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=digest)
    plan = make_plan(importer, note)
    new = make_snapshot(text="Replacement", edited="2026-09-02T00:00:00Z")["blocks"][0]
    new["id"] = "new"
    staged = copy.deepcopy(original)
    staged["blocks"].insert(1, new)
    completed = copy.deepcopy(staged)
    completed["blocks"].pop()
    importer.remote.snapshot.side_effect = [original, original, staged, completed]
    files = mocker.patch("enex2notion.cli_reimport._process_image_blocks", return_value=[])
    importer.wrapper.append_blocks.return_value = [{"id": "new"}]

    importer.execute(plan)

    assert all(isinstance(block, NotionTextBlock) for block in files.call_args.args[0])
    importer.remote.archive.assert_called_once_with("old")
    assert importer.wrapper.append_blocks.call_args.kwargs["after"] == "file-block"
    assert importer.wrapper.append_blocks.call_args.kwargs["children"][0]["type"] == "paragraph"
    importer.remote.update_properties.assert_not_called()


def test_metadata_only_change_does_not_recreate_files(importer, mocker):
    note, snapshot, digest = attachment_note_and_snapshot(suffix="")
    snapshot["blocks"].pop()
    snapshot["page"]["properties"]["Updated"] = {"date": {"start": "2026-01-01T00:00:00Z"}}
    importer.remote.snapshot.return_value = snapshot
    mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=digest)
    plan = importer.plan(note, "notebook", [snapshot["page"]], {"title": {"type": "title"}, "Updated": {"type": "date"}})
    assert set(plan["properties"]) == {"Updated"}
    assert plan["retained"] == {0: snapshot["blocks"][0]}
    files = mocker.patch("enex2notion.cli_reimport._process_image_blocks", return_value=[])
    importer.execute(plan)
    assert files.call_args.args[0] == []
    importer.wrapper.append_blocks.assert_not_called()
    importer.remote.archive.assert_not_called()
    importer.remote.update_properties.assert_called_once_with("page", plan["properties"])


def test_changed_prefix_is_inserted_before_retained_file(importer, mocker):
    note, original, digest = attachment_note_and_snapshot(suffix="")
    note.content = note.content.replace("<en-note>", "<en-note><div>Replacement</div>")
    original["blocks"].reverse()
    importer.remote.snapshot.return_value = original
    mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=digest)
    plan = make_plan(importer, note)
    assert plan["retained"] == {1: original["blocks"][1]}
    new = make_snapshot(text="Replacement")["blocks"][0]
    new["id"] = "new"
    staged = copy.deepcopy(original)
    staged["blocks"].insert(1, new)
    completed = copy.deepcopy(staged)
    completed["blocks"].pop(0)
    importer.remote.snapshot.side_effect = [original, original, staged, completed]
    mocker.patch("enex2notion.cli_reimport._process_image_blocks", return_value=[])
    importer.wrapper.append_blocks.return_value = [{"id": "new"}]
    importer.execute(plan)
    assert importer.wrapper.append_blocks.call_args.kwargs["after"] == "old"
    importer.remote.archive.assert_called_once_with("old")


def test_nested_file_retained_when_entire_parent_is_unchanged(importer, mocker):
    note, snapshot, digest = attachment_note_and_snapshot(suffix="")
    note.content = note.content.replace("<en-note>", "<en-note><ul><li>Parent").replace("</en-note>", "</li></ul></en-note>")
    snapshot["blocks"] = [{
        "id": "list", "last_edited_time": "2026-09-01T00:00:00Z", "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": "Parent"}}]},
        "_children": [snapshot["blocks"][0]],
    }]
    importer.remote.snapshot.return_value = snapshot
    mocker.patch("enex2notion.reimport_attachments.hosted_digest", return_value=digest)
    assert make_plan(importer, note)["action"] == "unchanged"
    note.content = note.content.replace("Parent", "Changed parent")
    plan = make_plan(importer, note)
    assert plan["retained"] == {}
    assert "file_upload" in plan["after"]["blocks"][0]["bulleted_list_item"]["children"][0]["pdf"]


def test_hosted_file_verification_is_bounded_and_unauthenticated(mocker):
    response = mocker.Mock()
    response.status_code = 200
    response.iter_content.return_value = [b"abc", b"def"]
    context = mocker.MagicMock()
    context.__enter__.return_value = response
    get = mocker.patch("enex2notion.reimport_attachments.requests.get", return_value=context)
    url = "https://prod-files-secure.s3.us-west-2.amazonaws.com/file"
    assert hosted_digest(url, 6) == (6, hashlib.sha256(b"abcdef").hexdigest())
    assert "headers" not in get.call_args.kwargs and "auth" not in get.call_args.kwargs
    assert get.call_args.kwargs["allow_redirects"] is False
    assert hosted_digest(url, 5) is None
    response.status_code = 403
    assert hosted_digest(url, 6) is None
    get.reset_mock()
    assert hosted_digest("https://untrusted.example/file", 6) is None
    get.assert_not_called()
