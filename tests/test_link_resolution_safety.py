import json

import pytest

from enex2notion.cli_args import parse_args
from enex2notion.cli_resolve_links import resolve_links_command
from enex2notion.link_resolver import _split_all_oversized_elements


@pytest.mark.parametrize(("has_link", "dry_run"), [(False, False), (True, True), (True, False)])
def test_resolve_links_leaves_long_paragraph_in_place(tmp_path, mocker, has_link, dry_run):
    (tmp_path / "canonical.json").write_text(json.dumps({"source-page": "Source", "target-page": "Target"}))
    wrapper = mocker.Mock()
    wrapper.get_page.return_value = {}
    mocker.patch("enex2notion.review_tracker.ReviewTracker")
    body = ["A" * 1500, "B" * 600]
    text = body + (["[Target](evernote://example)"] if has_link else [])
    block = {
        "id": "text-block",
        "parent": {"page_id": "source-page"},
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "text": {"content": part}} for part in text]},
    }
    wrapper.get_blocks.return_value = [block]
    wrapper.get_block.return_value = block
    args = parse_args([
        "--token", "test-token", "--resolve-links", "--page-id", "source-page",
        "--queue-directory", str(tmp_path), "--workers", "1", *(["--dry-run"] if dry_run else []),
    ])

    resolve_links_command(wrapper, "root", args)

    wrapper.get_blocks.assert_called_once_with("source-page")
    wrapper.append_blocks.assert_not_called()
    if not has_link or dry_run:
        wrapper.update_block.assert_not_called()
        return
    wrapper.update_block.assert_called_once()
    block_id, update = wrapper.update_block.call_args.args
    assert block_id == "text-block"
    runs = update["paragraph"]["rich_text"]
    assert [item["text"]["content"] for item in runs if item["type"] == "text"] == body
    assert runs[-1]["mention"]["page"]["id"] == "target-page"


def test_splitting_oversized_linked_text_preserves_every_character_and_the_url():
    content = " " + "a" * 4100 + "  end "
    url = "https://example.com"
    annotations = {"bold": True}
    item = {"type": "text", "text": {"content": content, "link": {"url": url}}, "annotations": annotations}
    runs = _split_all_oversized_elements([item])

    assert "".join(run["text"]["content"] for run in runs) == content
    assert all(len(run["text"]["content"]) <= 2000 for run in runs)
    assert all(run["text"]["link"] == {"url": url} and run["annotations"] == annotations for run in runs)
