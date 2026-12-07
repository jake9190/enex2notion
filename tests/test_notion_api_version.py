import json

import httpx
import pytest
from notion_client import Client

from enex2notion.cli_notion import get_import_root
from enex2notion.enex_types import EvernoteResource
from enex2notion.enex_uploader import _process_image_blocks, _upload_block_tree
from enex2notion.notion_api_wrapper import NOTION_API_VERSION, NotionAPIWrapper
from enex2notion.notion_blocks.uploadable import NotionFileBlock


@pytest.mark.parametrize("method", ["_upload_file_singlepart", "_upload_file_multipart"])
@pytest.mark.parametrize("creation_fields,source_type,expected_type", [
    ({"content_type": "image/png"}, "application/octet-stream", "image/png"),
    ({"content_type": "image/png"}, "image/jpeg", "image/png"),
    ({"content_type": "application/octet-stream"}, "image/png", "application/octet-stream"),
    ({"content_type": None}, "application/pdf", "application/pdf"),
    ({"content_type": ""}, "application/pdf", "application/pdf"),
    ({}, "application/pdf", "application/pdf"),
])
def test_file_send_uses_content_type_from_creation(mocker, method, creation_fields, source_type, expected_type):
    file_data = b"\x89PNG\r\n\x1a\nimage bytes"
    sends = []

    def post(url, **options):
        if url.endswith("/file_uploads"):
            return httpx.Response(200, json={
                "id": "upload", "upload_url": "https://api.notion.com/v1/file_uploads/upload/send", **creation_fields,
            })
        if url.endswith("/send"):
            if method == "_upload_file_multipart":
                assert options["data"] == {"part_number": "1"}
                assert "json" not in options
            sends.append(options["files"]["file"])
            if options["files"]["file"][2] != expected_type:
                return httpx.Response(400, json={"message": f"Current file content type does not match {expected_type}"})
        return httpx.Response(200, json={"id": "upload", "status": "uploaded"})

    mocker.patch("enex2notion.notion_api_wrapper.requests.post", side_effect=post)
    wrapper = NotionAPIWrapper("test-token")
    wrapper._rate_limit_delay = 0
    result = getattr(wrapper, method)(file_data, "photo.png", source_type)

    assert result == "upload"
    assert sends == [("photo.png", file_data, expected_type)]


@pytest.mark.parametrize("rate_limited_stage", ["create", "send"])
@pytest.mark.parametrize("status", [429, 529])
def test_singlepart_upload_honors_retry_after(mocker, rate_limited_stage, status):
    calls = []
    sleeps = []
    rate_limit_returned = False

    def sleep(seconds):
        sleeps.append(seconds)

    mocker.patch("enex2notion.notion_api_wrapper.time.monotonic", side_effect=lambda: sum(sleeps))

    def post(url, **options):
        nonlocal rate_limit_returned
        stage = "send" if url.endswith("/send") else "create"
        calls.append(stage)
        if stage == rate_limited_stage and not rate_limit_returned:
            rate_limit_returned = True
            return httpx.Response(
                status,
                json={"message": "You have been rate limited."},
                headers={"Retry-After": "2"},
            )
        if stage == "create":
            return httpx.Response(200, json={"id": "upload"})
        return httpx.Response(200, json={"status": "uploaded"})

    mocker.patch("enex2notion.notion_api_wrapper.requests.post", side_effect=post)
    mocker.patch("enex2notion.notion_api_wrapper.time.sleep", side_effect=sleep)
    wrapper = NotionAPIWrapper("test-token")
    wrapper._rate_limit_delay = 0

    assert wrapper._upload_file_singlepart(b"image", "photo.png", "image/png") == "upload"
    assert calls.count(rate_limited_stage) == 2
    assert sleeps == [2]


def test_multipart_upload_sends_all_parts_before_completion(mocker):
    calls = []

    def post(url, **options):
        calls.append((url, options))
        if url.endswith("/file_uploads"):
            return httpx.Response(200, json={"id": "upload", "status": "pending"})
        status = "uploaded" if url.endswith("/complete") else "pending"
        return httpx.Response(200, json={"status": status})

    mocker.patch("enex2notion.notion_api_wrapper.requests.post", side_effect=post)
    wrapper = NotionAPIWrapper("test-token")
    wrapper._rate_limit_delay = 0
    chunk_size = 10 * 1024 * 1024
    data = b"x" * (2 * chunk_size) + b"final part"
    assert wrapper.upload_file(data, "archive.zip", "application/zip") == "upload"
    assert calls[0][1]["json"]["number_of_parts"] == 3
    assert [options["data"]["part_number"] for _, options in calls[1:-1]] == ["1", "2", "3"]
    assert [len(options["files"]["file"][1]) for _, options in calls[1:-1]] == [chunk_size, chunk_size, 10]
    assert calls[-1][0].endswith("/upload/complete")


def test_workspace_file_limit_is_checked_before_upload(mocker):
    post = mocker.patch("enex2notion.notion_api_wrapper.requests.post")
    wrapper = NotionAPIWrapper("test-token")
    wrapper.max_file_upload_size = 5
    with pytest.raises(ValueError, match="Notion upload limit"):
        wrapper.upload_file(b"too large", "photo.png", "image/png")
    post.assert_not_called()


def test_generic_enex_file_gets_upload_id_with_notion_image_content_type(mocker):
    file_data = b"\x89PNG\r\n\x1a\nimage bytes"
    resource = EvernoteResource(file_data, len(file_data), "hash", "application/octet-stream", "photo.png")
    block = NotionFileBlock(md5_hash="hash", resource=resource)

    def post(url, **options):
        if url.endswith("/file_uploads"):
            return httpx.Response(200, json={"id": "upload", "content_type": "image/png"})
        assert options["files"]["file"] == ("photo.png", file_data, "image/png")
        return httpx.Response(200, json={"id": "upload", "status": "uploaded"})

    request = mocker.patch("enex2notion.notion_api_wrapper.requests.post", side_effect=post)
    wrapper = NotionAPIWrapper("test-token")
    wrapper._rate_limit_delay = 0
    warnings = _process_image_blocks([block], wrapper)

    assert warnings == []
    assert block.attrs["file_upload_id"] == "upload"
    assert not block.attrs.get("upload_failed")
    assert resource.mime == "application/octet-stream"
    assert request.call_count == 2


def test_database_schema_query_and_page_create_use_selected_source(mocker):
    calls = []
    schema = {"Name": {"type": "title", "title": {}}, "Updated": {"type": "date", "date": {}}}

    def respond(request):
        calls.append(request)
        path = request.url.path
        if path.endswith("/databases/notebook"):
            return httpx.Response(200, json={
                "object": "database", "id": "notebook", "title": [{"plain_text": "Notebook"}],
                "data_sources": [{"id": "other", "name": "Other"}, {"id": "source", "name": "Notebook"}],
            })
        if path.endswith("/data_sources/source"):
            return httpx.Response(200, json={"object": "data_source", "id": "source", "properties": schema})
        if path.endswith("/data_sources/source/query"):
            if "start_cursor" in json.loads(request.content):
                return httpx.Response(200, json={"results": [{"id": "second"}], "has_more": False})
            return httpx.Response(200, json={
                "results": [{"id": "first"}], "has_more": True, "next_cursor": "cursor",
            })
        assert path.endswith("/pages")
        return httpx.Response(200, json={"id": "new", "object": "page"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        assert wrapper.get_database("notebook")["properties"] == schema
        assert wrapper.list_database_pages("notebook", ("Name", "Updated")) == [{"id": "first"}, {"id": "second"}]
        assert wrapper.create_page("notebook", "Note", {"Name": {"title": []}})["id"] == "new"

    assert all(request.headers["Notion-Version"] == "2026-12-01" for request in calls)
    assert calls[2].url.params.get_list("filter_properties") == ["Name", "Updated"]
    assert json.loads(calls[3].content)["start_cursor"] == "cursor"
    assert json.loads(calls[4].content)["parent"] == {"type": "data_source_id", "data_source_id": "source"}


def test_committed_append_is_retrieved_without_replaying_write(mocker):
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == "PATCH":
            return httpx.Response(503, json={
                "code": "service_unavailable", "message": "The change was saved",
                "additional_data": {"committed_resource_id": "page", "committed_child_ids": ["new"]},
            })
        return httpx.Response(200, json={"id": "new"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        assert wrapper.append_blocks("page", [{"type": "paragraph", "paragraph": {"rich_text": []}}]) == [{"id": "new"}]

    assert calls == [("PATCH", "/v1/blocks/page/children"), ("GET", "/v1/blocks/new")]


def test_search_paginates_and_matches_a_complete_title(mocker):
    wrapper = NotionAPIWrapper("test-token")
    wrapper._rate_limit_delay = 0
    search = mocker.patch.object(wrapper.client, "search", side_effect=[
        {"results": [], "has_more": True, "next_cursor": "cursor"},
        {"results": [{"id": "match", "object": "page", "properties": {"Name": {"title": [
            {"plain_text": "Import"}, {"plain_text": " Root"},
        ]}}}]},
    ])
    mocker.patch.object(wrapper, "get_page", return_value={"id": "match"})
    assert get_import_root(wrapper, "Import Root") == "match"
    assert search.call_args.kwargs["start_cursor"] == "cursor"


def test_internal_connection_requires_page_parent():
    wrapper = NotionAPIWrapper("test-token")
    wrapper.is_internal_connection = True
    with pytest.raises(ValueError, match="requires a shared page"):
        get_import_root(wrapper, "WORKSPACE")


def test_sdk_passes_insertion_anchor_and_advances_batches(mocker):
    bodies = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"results": [{"id": "existing-file"}], "has_more": False})
        body = json.loads(request.content)
        bodies.append(body)
        assert request.headers["Notion-Version"] == NOTION_API_VERSION
        return httpx.Response(200, json={"results": [
            {"id": block["paragraph"]["rich_text"][0]["text"]["content"]}
            for block in body["children"]
        ]})

    blocks = [{"type": "paragraph", "paragraph": {"rich_text": [
        {"type": "text", "text": {"content": str(index)}},
    ]}} for index in range(205)]
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        result = wrapper.append_blocks("page", blocks, after="existing-file")

    assert len(result) == 205
    assert [body["position"]["after_block"]["id"] for body in bodies] == ["existing-file", "99", "199"]


@pytest.mark.parametrize("returned_count", [0, 1, 3])
def test_sdk_unexpected_count_stops_later_batches(mocker, returned_count):
    requests = []
    returned = [{"id": str(index)} for index in range(returned_count)]

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"results": [{"id": "existing"}], "has_more": False})
        requests.append(request)
        return httpx.Response(200, json={"results": returned})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        blocks = [{"type": "paragraph", "paragraph": {"rich_text": []}} for _ in range(4)]
        result = wrapper.append_blocks("page", blocks, max_batch=2, after="existing")

    assert result == returned
    assert len(requests) == 1


def test_anchored_append_excludes_existing_siblings(mocker):
    requests = []
    original = [{"id": f"old-{index}"} for index in range(10)]
    new_block = {"id": "new", "type": "paragraph", "paragraph": {"rich_text": []}}

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            if request.url.params.get("start_cursor") == "next":
                return httpx.Response(200, json={"results": original[5:], "has_more": False})
            return httpx.Response(200, json={"results": original[:5], "has_more": True, "next_cursor": "next"})
        return httpx.Response(200, json={"results": [new_block, *original[1:]], "has_more": False})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        result = wrapper.append_blocks(
            "page", [{"type": "paragraph", "paragraph": {"rich_text": []}}], after="old-0",
        )

    assert result == [new_block]
    assert [request.method for request in requests] == ["GET", "GET", "PATCH"]


def test_sibling_responses_advance_only_new_anchors(mocker):
    bodies = []
    siblings = [{"id": "anchor"}, {"id": "tail"}]

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"results": list(siblings), "has_more": False})
        body = json.loads(request.content)
        bodies.append(body)
        new = [{"id": block["paragraph"]["rich_text"][0]["text"]["content"]} for block in body["children"]]
        position = next(index for index, block in enumerate(siblings) if block["id"] == body["position"]["after_block"]["id"]) + 1
        siblings[position:position] = new
        return httpx.Response(200, json={"results": list(siblings), "has_more": False})

    blocks = [{"type": "paragraph", "paragraph": {"rich_text": [
        {"type": "text", "text": {"content": str(index)}},
    ]}} for index in range(5)]
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        result = wrapper.append_blocks("page", blocks, max_batch=2, after="anchor")

    assert [block["id"] for block in result] == [str(index) for index in range(5)]
    assert [body["position"]["after_block"]["id"] for body in bodies] == ["anchor", "1", "3"]
    assert [block["id"] for block in siblings] == ["anchor", "0", "1", "2", "3", "4", "tail"]


def test_sibling_response_attaches_children_to_new_parent(mocker):
    paths = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"results": [{"id": "old"}], "has_more": False})
        paths.append(request.url.path)
        if len(paths) == 1:
            return httpx.Response(200, json={"results": [{"id": "old"}, {"id": "new"}]})
        return httpx.Response(200, json={"results": [{"id": "child"}]})

    roots = []
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        _upload_block_tree(wrapper, "page", [{"type": "paragraph", "paragraph": {
            "rich_text": [], "children": [{"type": "paragraph", "paragraph": {"rich_text": []}}],
        }}], uploaded_roots=roots, after="old")

    assert paths == ["/v1/blocks/page/children", "/v1/blocks/new/children"]
    assert roots == [{"id": "new"}]


@pytest.mark.parametrize("new_count", [0, 2])
def test_filtering_siblings_still_rejects_wrong_new_count(mocker, new_count):
    new_blocks = [{"id": f"new-{index}"} for index in range(new_count)]
    writes = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"results": [{"id": "old"}], "has_more": False})
        writes.append(request)
        return httpx.Response(200, json={"results": [{"id": "old"}, *new_blocks]})

    roots = []
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        with pytest.raises(RuntimeError, match=f"expected 1, received {new_count}"):
            _upload_block_tree(wrapper, "page", [
                {"type": "paragraph", "paragraph": {"rich_text": []}},
            ], uploaded_roots=roots, after="old")

    assert roots == new_blocks
    assert len(writes) == 1


def test_incomplete_child_inventory_prevents_append(mocker):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"results": [{"id": "old"}], "has_more": True, "next_cursor": None})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        mocker.patch(
            "enex2notion.notion_api_wrapper.Client",
            side_effect=lambda **options: Client(client=http_client, **options),
        )
        wrapper = NotionAPIWrapper("test-token")
        wrapper._rate_limit_delay = 0
        with pytest.raises(RuntimeError, match="invalid pagination cursor"):
            wrapper.append_blocks("page", [
                {"type": "paragraph", "paragraph": {"rich_text": []}},
            ], after="old")

    assert [request.method for request in requests] == ["GET"]
