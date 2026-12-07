"""Notion API operations, pacing, and retries for an import connection."""
import json
import logging
import random
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import PurePath
from threading import Lock
from typing import Any

import requests
from notion_client import Client
from notion_client.errors import APIResponseError, HTTPResponseError, RequestTimeoutError

logger = logging.getLogger(__name__)

NOTION_API_VERSION = "2026-12-01"


class NotionAPIWrapper:
    """Use one request policy for SDK calls and uploads."""

    def __init__(self, auth_token: str):
        self.client = Client(
            auth=auth_token, timeout_ms=600000, notion_version=NOTION_API_VERSION, retry=False,
        )
        self._auth_token = auth_token
        self.max_file_upload_size: int | None = None
        self.is_internal_connection = False
        self._rate_limit_delay = 0.35
        self._request_lock = Lock()
        self._next_request_at = 0.0
        self._retry_at = 0.0
        self._max_retries = 6
        self._max_wait_time = 1500
        self._database_sources: dict[str, str] = {}

    def _pace_request(self, deadline):
        with self._request_lock:
            now = time.monotonic()
            ready_at = max(self._next_request_at, self._retry_at)
            if ready_at > deadline:
                raise TimeoutError("Notion's connection cooldown exceeds the request retry budget")
            if ready_at > now:
                time.sleep(ready_at - now)
            self._next_request_at = time.monotonic() + self._rate_limit_delay

    def _retry_on_rate_limit(self, func, *args, _read=False, **kwargs):
        deadline = time.monotonic() + self._max_wait_time
        for attempt in range(self._max_retries):
            self._pace_request(deadline)
            try:
                return func(*args, **kwargs)
            except (HTTPResponseError, RequestTimeoutError, requests.ConnectionError, requests.Timeout) as error:
                status = getattr(error, "status", None)
                details = getattr(error, "additional_data", None) or {}
                if status == 529 and not details:
                    try:
                        payload = json.loads(error.body)
                    except (TypeError, ValueError):
                        payload = {}
                    if isinstance(payload, dict):
                        details = payload.get("additional_data") or {}
                throttled = status in (429, 529)
                transient_read = _read and status in (None, 500, 502, 503, 504)
                if status == 403 and details.get("block_limit") == "block_creation":
                    logger.error("Notion workspace has reached its block creation limit")
                if details.get("rate_limit_reason") == "public_api_request_blocked" or not (
                    throttled or transient_read
                ):
                    raise
                headers = getattr(error, "headers", {})
                retry_after = headers.get("Retry-After") or details.get("retry_after")
                delay = self._retry_delay(retry_after, attempt)
                retry_at = time.monotonic() + delay
                if throttled:
                    with self._request_lock:
                        self._retry_at = max(self._retry_at, retry_at)
                if attempt + 1 == self._max_retries or retry_at > deadline:
                    raise
                if not throttled:
                    time.sleep(delay)
        raise AssertionError("Retry policy must attempt the request at least once")

    @staticmethod
    def _retry_delay(retry_after, attempt):
        if retry_after is not None:
            try:
                return max(0, int(retry_after))
            except (TypeError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    return max(0, (retry_at - datetime.now(UTC)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
        return min(2 ** attempt, 30) + random.uniform(0, 0.25)

    def _create_or_retrieve(self, create, retrieve, **kwargs):
        try:
            return self._retry_on_rate_limit(create, **kwargs)
        except HTTPResponseError as error:
            committed_id = (error.additional_data or {}).get("committed_resource_id")
            if error.status != 503 or not committed_id:
                raise
            return retrieve(committed_id)

    def get_page(self, page_id):
        return self._retry_on_rate_limit(self.client.pages.retrieve, page_id=page_id, _read=True)

    def update_page_properties(self, page_id, properties):
        validate_page_properties(properties)
        return self._retry_on_rate_limit(self.client.pages.update, page_id=page_id, properties=properties)

    def get_identity(self):
        return self._retry_on_rate_limit(self.client.users.me, _read=True)

    def _paginate(self, endpoint, **kwargs):
        cursor = None
        while True:
            options = {"start_cursor": cursor} if cursor is not None else {}
            response = self._retry_on_rate_limit(endpoint, _read=True, **kwargs, **options)
            if (response.get("request_status") or {}).get("type") == "incomplete":
                raise RuntimeError("Notion capped the query results. Narrow the query before continuing.")
            yield from response["results"]
            if not response.get("has_more"):
                return
            next_cursor = response.get("next_cursor")
            if not next_cursor or next_cursor == cursor:
                raise RuntimeError("Notion pagination did not advance")
            cursor = next_cursor

    def search_pages(self, title: str, include_databases: bool = False) -> list[dict[str, Any]]:
        options = {"query": title, "page_size": 100}
        if not include_databases:
            options["filter"] = {"property": "object", "value": "page"}
        matches = {}
        for item in self._paginate(self.client.search, **options):
            if item.get("object") == "data_source" and include_databases:
                database_id = item["parent"]["database_id"]
                if database_id in matches:
                    continue
                item = self.get_database_container(database_id)
            if item.get("object") in {"page", "database"} and _extract_page_title(item) == title:
                if not any(item.get(field) for field in ("archived", "is_archived", "in_trash")):
                    matches[item["id"]] = item
        return list(matches.values())

    def list_children(self, block_id):
        return self._paginate(self.client.blocks.children.list, block_id=block_id, page_size=100)

    def find_children(self, parent_id, title, kind):
        if parent_id is None:
            return [
                item for item in self.search_pages(title, include_databases=kind == "database")
                if item["object"] == kind and item.get("parent", {}).get("type") == "workspace"
            ]
        block_kind = f"child_{kind}"
        return [
            {"id": block["id"], "object": kind, "parent": {"type": "page_id", "page_id": parent_id},
             "title": [{"plain_text": title}]}
            for block in self.list_children(parent_id)
            if block["type"] == block_kind and block[block_kind].get("title") == title
            and not any(block.get(field) for field in ("archived", "is_archived", "in_trash"))
        ]

    def create_page(self, parent_id: str | None, title: str, properties: dict[str, Any] | None = None) -> dict[str, Any]:
        if properties is not None and parent_id is not None:
            source_id = self.notebook_data_source(parent_id)
            parent = {"type": "data_source_id", "data_source_id": source_id}
        elif parent_id is not None:
            parent = {"type": "page_id", "page_id": parent_id}
        else:
            self.check_workspace_parent()
            parent = {"type": "workspace", "workspace": True}
        if properties is None:
            properties = {"title": {"title": [{"type": "text", "text": {"content": title}}]}}
        validate_page_properties(properties)
        return self._create_or_retrieve(self.client.pages.create, self.get_page, parent=parent, properties=properties)

    def check_workspace_parent(self):
        if self.is_internal_connection:
            raise ValueError("An internal Notion connection requires a shared page as the import root")

    def create_database(
        self, parent_id: str | None, title: str, properties_schema: dict[str, Any],
    ) -> dict[str, Any]:
        if parent_id is None:
            self.check_workspace_parent()
            parent = {"type": "workspace", "workspace": True}
        else:
            parent = {"type": "page_id", "page_id": parent_id}
        database = self._create_or_retrieve(
            self.client.databases.create, self.get_database_container, parent=parent,
            title=[{"type": "text", "text": {"content": title}}],
            initial_data_source={"properties": properties_schema},
        )
        self.notebook_data_source(database["id"], database if "data_sources" in database else None)
        return database

    def append_blocks(
        self, block_id: str, children: list[dict[str, Any]], max_batch: int = 100, after: str | None = None
    ) -> list[dict[str, Any]]:
        """Append blocks to a page/block.

        Official API limit: 100 blocks per request.
        This method handles batching automatically.

        Args:
            block_id: Parent block/page ID
            children: List of block objects
            max_batch: Maximum blocks per request (default: 100)

        Returns:
            List of created block objects
        """
        created_blocks = []
        known_ids = set()
        if after is not None and children:
            params = {"block_id": block_id, "page_size": 100}
            cursors = set()
            while True:
                existing = self._retry_on_rate_limit(self.client.blocks.children.list, _read=True, **params)
                known_ids.update(block["id"].replace("-", "").lower() for block in existing["results"])
                if not existing.get("has_more"):
                    break
                cursor = existing.get("next_cursor")
                if not cursor or cursor in cursors:
                    raise RuntimeError("Cannot establish existing child IDs: invalid pagination cursor")
                cursors.add(cursor)
                params["start_cursor"] = cursor

        for i in range(0, len(children), max_batch):
            batch = children[i : i + max_batch]

            try:
                options = {"position": {"type": "after_block", "after_block": {"id": after}}} if after is not None else {}
                try:
                    response = self._retry_on_rate_limit(
                        self.client.blocks.children.append, block_id=block_id, children=batch, **options
                    )
                except HTTPResponseError as error:
                    child_ids = (error.additional_data or {}).get("committed_child_ids")
                    if error.status != 503 or not child_ids or len(child_ids) != len(batch):
                        raise
                    response = {"results": [self.get_block(child_id) for child_id in child_ids]}
                appended = [
                    block for block in response.get("results", [])
                    if block["id"].replace("-", "").lower() not in known_ids
                ]
                created_blocks.extend(appended)
                if len(appended) != len(batch):
                    return created_blocks
                known_ids.update(block["id"].replace("-", "").lower() for block in appended)
                if after is not None:
                    after = appended[-1]["id"]
                logger.debug(f"Appended {len(batch)} blocks to {block_id}")
            except APIResponseError as e:
                # Rate limit errors are already handled in _retry_on_rate_limit
                # Log as warning for non-rate-limit errors
                error_msg = str(e).lower()
                if "rate limit" in error_msg or "429" in error_msg:
                    logger.warning(f"Failed to append blocks after rate limit retries: {e}")
                else:
                    logger.error(f"Failed to append blocks: {e}")
                raise

        return created_blocks

    def get_block(self, block_id: str) -> dict[str, Any]:
        """Retrieve a block.

        Args:
            block_id: Block ID

        Returns:
            Block object
        """
        return self._retry_on_rate_limit(self.client.blocks.retrieve, block_id=block_id, _read=True)

    def get_database_container(self, database_id):
        return self._retry_on_rate_limit(self.client.databases.retrieve, database_id=database_id, _read=True)

    def notebook_data_source(self, database_id, database=None):
        if database_id not in self._database_sources:
            if database is None:
                database = self.get_database_container(database_id)
            sources = database["data_sources"]
            if len(sources) != 1:
                title = _extract_page_title(database)
                sources = [source for source in sources if source["name"] == title]
            if len(sources) != 1:
                raise ValueError(
                    f"Cannot identify the import data source for database {database_id}. "
                    "Give the intended data source the same unique name as its database."
                )
            self._database_sources[database_id] = sources[0]["id"]
        return self._database_sources[database_id]

    def get_database(self, database_id: str, *, data_source_id=None) -> dict[str, Any]:
        """Return the database and the schema of its selected import data source."""
        database = self.get_database_container(database_id)
        if data_source_id is not None:
            if not any(source["id"] == data_source_id for source in database["data_sources"]):
                raise ValueError(f"Data source {data_source_id} no longer belongs to database {database_id}")
            self._database_sources[database_id] = data_source_id
        source_id = self.notebook_data_source(database_id, database)
        source = self.get_data_source(source_id)
        return {**database, "data_source_id": source_id, "properties": source["properties"]}

    def get_data_source(self, source_id):
        return self._retry_on_rate_limit(self.client.data_sources.retrieve, data_source_id=source_id, _read=True)

    def get_parent_database_id(self, parent):
        if database_id := parent.get("database_id"):
            return database_id
        return self.get_data_source(parent["data_source_id"])["parent"]["database_id"]

    def iter_data_source_pages(self, source_id, property_names=()):
        options = {"filter_properties": list(property_names)} if property_names else {}
        return self._paginate(
            self.client.data_sources.query, data_source_id=source_id, result_type="page", page_size=100, **options,
        )

    def list_database_pages(self, database_id: str, property_names=()) -> list[dict[str, Any]]:
        """List pages in the data source selected for an imported notebook."""
        return list(self.iter_data_source_pages(self.notebook_data_source(database_id), property_names))

    def iter_database_pages(self, database_id):
        """List rows from every data source for workspace inventory and link resolution."""
        for source in self.get_database_container(database_id)["data_sources"]:
            yield from self.iter_data_source_pages(source["id"])

    def get_blocks(self, block_id: str, page_size: int = 100) -> list[dict[str, Any]]:
        """Retrieve all blocks from a page/block with pagination.

        Args:
            block_id: Parent block/page ID
            page_size: Number of blocks per page (max 100)

        Returns:
            List of all block objects (recursively includes nested children)
        """
        blocks = list(self._paginate(
            self.client.blocks.children.list, block_id=block_id, page_size=min(page_size, 100),
        ))
        for block in blocks:
            if not block.get("has_children"):
                continue
            try:
                block["_children"] = self.get_blocks(block["id"], page_size)
            except APIResponseError as error:
                if "not supported via the api" not in str(error).lower():
                    raise
                logger.warning("Skipping unsupported %s block %s: %s", block["type"], block["id"], error)
                block["_unsupported"] = True
                block["_children"] = []
        return blocks

    def update_block(self, block_id: str, block_data: dict[str, Any]) -> dict[str, Any]:
        """Update an existing block.

        Args:
            block_id: Block ID to update
            block_data: Block data to update (e.g., {'paragraph': {'rich_text': [...]}})

        Returns:
            Updated block object
        """

        try:
            return self._retry_on_rate_limit(self.client.blocks.update, block_id=block_id, **block_data)
        except APIResponseError as e:
            logger.error(f"Failed to update block {block_id}: {e}")
            raise

    def delete_block(self, block_id: str) -> dict[str, Any]:
        """Archive (delete) a block or page by ID."""
        try:
            return self._retry_on_rate_limit(self.client.blocks.delete, block_id=block_id, _read=True)
        except APIResponseError as e:
            logger.error(f"Failed to delete block {block_id}: {e}")
            raise

    def list_all_pages_recursive(
        self, root_id: str, title_map: dict[str, str] | None = None
    ) -> dict[str, str]:
        """Recursively collect all pages and database records under a root page.

        Args:
            root_id: Root page ID to start traversal
            title_map: Existing title map to add to (for recursion)

        Returns:
            Dictionary mapping page title to page ID: {"Page Title": "page_id"}
        """
        if title_map is None:
            title_map = {}

        try:
            # Get the root page itself
            root_page = self._retry_on_rate_limit(self.client.pages.retrieve, page_id=root_id, _read=True)
            root_title = _extract_page_title(root_page)
            if root_title:
                title_map[root_title] = root_id

            # Get all child blocks/pages
            blocks = self.get_blocks(root_id)

            for block in blocks:
                block_type = block.get("type")

                # Check if this block is a child page
                if block_type == "child_page":
                    child_id = block["id"]
                    child_title = block.get("child_page", {}).get("title", "")
                    if child_title:
                        title_map[child_title] = child_id
                    # Recurse into child page
                    self.list_all_pages_recursive(child_id, title_map)

                # Check if this block is a child database
                elif block_type == "child_database":
                    db_id = block["id"]
                    db_title = block.get("child_database", {}).get("title", "")
                    if db_title:
                        title_map[db_title] = db_id
                    # Get all pages (records) in the database
                    self._list_database_pages(db_id, title_map)

        except APIResponseError as e:
            logger.warning(f"Failed to traverse page {root_id}: {e}")

        return title_map
    
    def list_all_pages_batched(
        self, root_id: str, batch_size: int = 500, batch_callback=None, exclude_db_titles=None, exclude_page_titles=None
    ) -> dict[str, str]:
        """Recursively collect all pages with batched callbacks.
        
        Args:
            root_id: Root page ID to start traversal
            batch_size: Number of pages per batch before calling callback
            batch_callback: Optional callback function(batch_map) called every batch_size pages
            exclude_db_titles: Optional set of database titles to skip expanding
            exclude_page_titles: Optional set of page titles to skip (and all their children)
        
        Returns:
            Complete dictionary mapping page title to page ID
        """
        all_pages: dict[str, str] = {}  # id -> title
        batch: dict[str, str] = {}      # id -> title
        
        def _collect_with_batching(page_id: str):
            nonlocal batch
            
            try:
                # Get the page itself
                page = self._retry_on_rate_limit(self.client.pages.retrieve, page_id=page_id, _read=True)
                page_title = _extract_page_title(page) or ""
                all_pages[page_id] = page_title
                batch[page_id] = page_title
                
                # Check if batch is full
                if len(batch) >= batch_size and batch_callback:
                    batch_callback(batch.copy())
                    batch.clear()
                
                # Get child blocks/pages
                blocks = self.get_blocks(page_id)
                
                for block in blocks:
                    block_type = block.get("type")
                    
                    if block_type == "child_page":
                        child_id = block["id"]
                        # Get page title to check if it should be excluded
                        child_title = block.get("child_page", {}).get("title", "")
                        
                        if exclude_page_titles and child_title in exclude_page_titles:
                            print(f"  ⊗ Skipping page and all its children: {child_title}")
                            logger.info(f"Skipping page (and children): {child_title}")
                            # Don't add to results, don't recurse
                            continue
                        
                        _collect_with_batching(child_id)
                    
                    elif block_type == "child_database":
                        db_id = block["id"]
                        db_title = block.get("child_database", {}).get("title", "")
                        
                        # Check if this database should be excluded
                        if exclude_db_titles and db_title in exclude_db_titles:
                            print(f"  ⊗ Skipping maintenance database: {db_title}")
                            logger.info(f"Skipping maintenance database: {db_title}")
                            all_pages[db_id] = db_title
                            batch[db_id] = db_title
                        else:
                            all_pages[db_id] = db_title
                            batch[db_id] = db_title
                            
                            if len(batch) >= batch_size and batch_callback:
                                batch_callback(batch.copy())
                                batch.clear()
                            
                            self._list_database_pages_batched(db_id, all_pages, batch, batch_size, batch_callback, exclude_db_titles)
            
            except APIResponseError as e:
                logger.warning(f"Failed to traverse page {page_id}: {e}")
        
        # Start collection
        _collect_with_batching(root_id)
        
        # Send final batch if any remaining
        if batch and batch_callback:
            batch_callback(batch.copy())
        
        return all_pages
    
    def list_all_accessible_pages_batched(
        self, batch_size: int = 500, batch_callback=None, exclude_db_titles=None
    ) -> dict[str, str]:
        """List pages that Search discovers, plus rows of discovered databases."""
        all_pages: dict[str, str] = {}
        batch: dict[str, str] = {}
        for item in self._paginate(self.client.search, page_size=100):
            if any(item.get(field) for field in ("archived", "is_archived", "in_trash")):
                continue
            if item["object"] == "page":
                page_id = item["id"]
                if page_id in all_pages:
                    continue
                title = _extract_page_title(item)
                all_pages[page_id] = batch[page_id] = title
                if title == "Exceptions":
                    self._collect_pages_recursive_batched(
                        page_id, all_pages, batch, batch_size, batch_callback, exclude_db_titles,
                    )
            elif item["object"] == "data_source":
                database_id = item["parent"]["database_id"]
                if database_id in all_pages:
                    continue
                database = self.get_database_container(database_id)
                title = _extract_page_title(database)
                all_pages[database_id] = batch[database_id] = title
                if not exclude_db_titles or title not in exclude_db_titles:
                    self._list_database_pages_batched(
                        database_id, all_pages, batch, batch_size, batch_callback, exclude_db_titles,
                    )
            if len(batch) >= batch_size and batch_callback:
                batch_callback(batch.copy())
                batch.clear()
        if batch and batch_callback:
            batch_callback(batch.copy())
        return all_pages

    def _list_database_pages_batched(
        self, database_id: str, all_pages: dict, batch: dict, batch_size: int, batch_callback, exclude_db_titles=None
    ):
        for page in self.iter_database_pages(database_id):
            page_id = page["id"]
            title = _extract_page_title(page) or ""
            all_pages[page_id] = title
            batch[page_id] = title
            if len(batch) >= batch_size and batch_callback:
                batch_callback(batch.copy())
                batch.clear()
            self._collect_pages_recursive_batched(page_id, all_pages, batch, batch_size, batch_callback, exclude_db_titles)

    def _collect_pages_recursive_batched(
        self, page_id: str, all_pages: dict, batch: dict, batch_size: int, batch_callback, exclude_db_titles=None
    ):
        """Helper for recursive batched collection."""
        try:
            blocks = self.get_blocks(page_id)
            
            for block in blocks:
                block_type = block.get("type")
                
                if block_type == "child_page":
                    child_id = block["id"]
                    child_title = block.get("child_page", {}).get("title", "")
                    all_pages[child_id] = child_title
                    batch[child_id] = child_title
                    
                    if len(batch) >= batch_size and batch_callback:
                        batch_callback(batch.copy())
                        batch.clear()
                    
                    self._collect_pages_recursive_batched(child_id, all_pages, batch, batch_size, batch_callback, exclude_db_titles)
                
                elif block_type == "child_database":
                    db_id = block["id"]
                    db_title = block.get("child_database", {}).get("title", "")
                    
                    # Check if this database should be excluded
                    if exclude_db_titles and db_title in exclude_db_titles:
                        print(f"  ⊗ Skipping maintenance database: {db_title}")
                        logger.info(f"Skipping maintenance database: {db_title}")
                        # Still add the database itself, but don't expand its children
                        all_pages[db_id] = db_title
                        batch[db_id] = db_title
                    else:
                        all_pages[db_id] = db_title
                        batch[db_id] = db_title
                        
                        if len(batch) >= batch_size and batch_callback:
                            batch_callback(batch.copy())
                            batch.clear()
                        
                        self._list_database_pages_batched(db_id, all_pages, batch, batch_size, batch_callback, exclude_db_titles)
        
        except APIResponseError as e:
            logger.warning(f"Failed to traverse page {page_id}: {e}")

    def _list_database_pages(self, database_id: str, title_map: dict[str, str]):
        for page in self.iter_database_pages(database_id):
            title = _extract_page_title(page)
            if title:
                title_map[title] = page["id"]
            self.list_all_pages_recursive(page["id"], title_map)

    def _file_upload_post(self, path, **kwargs):
        headers = {
            "Authorization": f"Bearer {self._auth_token}",
            "Notion-Version": NOTION_API_VERSION,
        }

        def send():
            response = requests.post(
                f"https://api.notion.com/v1/file_uploads{path}", headers=headers, allow_redirects=False, **kwargs,
            )
            try:
                data = response.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            if response.status_code != 200:
                raise APIResponseError(
                    data.get("code", "http_error"), response.status_code,
                    data.get("message") or f"Notion file upload failed (HTTP {response.status_code})",
                    response.headers, response.text, data.get("additional_data"), data.get("request_id"),
                )
            return data

        return self._retry_on_rate_limit(send)

    def upload_file(self, file_data: bytes, filename: str, mime_type: str) -> str:
        """Upload file to Notion using Direct Upload API.

        Uses multi-part upload above the single-part limit of 20 MiB.

        Args:
            file_data: File binary data
            filename: File name
            mime_type: MIME type (e.g. 'image/png', 'application/pdf')

        Returns:
            File upload ID (to be used with type: file_upload)

        Raises:
            Exception: If upload fails or file type is not supported by Notion
        """
        file_size_bytes = len(file_data)
        if len(filename.encode("utf-8")) > 900:
            raise ValueError("Notion upload filenames are limited to 900 UTF-8 bytes")
        max_size = self.max_file_upload_size if self.max_file_upload_size is not None else 5 * 1024**3
        if file_size_bytes > max_size:
            raise ValueError(f"File exceeds the Notion upload limit of {max_size} bytes")
        file_size_mb = file_size_bytes / (1024 * 1024)
        
        use_multipart = file_size_bytes > 20 * 1024 * 1024
        
        if use_multipart:
            logger.debug(f"Using multi-part upload for {filename} ({file_size_mb:.1f} MB)")
            return self._upload_file_multipart(file_data, filename, mime_type)
        else:
            logger.debug(f"Using single-part upload for {filename} ({file_size_mb:.1f} MB)")
            return self._upload_file_singlepart(file_data, filename, mime_type)
    
    def _upload_file_singlepart(self, file_data: bytes, filename: str, mime_type: str) -> str:
        upload = self._file_upload_post("", json={"mode": "single_part", "filename": filename}, timeout=30)
        upload_id = upload["id"]
        result = self._file_upload_post(
            f"/{upload_id}/send",
            files={"file": (filename, file_data, upload.get("content_type") or mime_type)},
            timeout=300,
        )
        self._check_uploaded(result)
        return upload_id

    def _upload_file_multipart(self, file_data: bytes, filename: str, mime_type: str) -> str:
        chunk_size = 10 * 1024 * 1024
        part_count = (len(file_data) + chunk_size - 1) // chunk_size
        payload = {"mode": "multi_part", "filename": filename, "number_of_parts": part_count}
        if not PurePath(filename).suffix:
            payload["content_type"] = mime_type
        upload = self._file_upload_post(
            "",
            json=payload,
            timeout=30,
        )
        upload_id = upload["id"]
        mime_type = upload.get("content_type") or mime_type
        for part_number, start in enumerate(range(0, len(file_data), chunk_size), start=1):
            self._file_upload_post(
                f"/{upload_id}/send",
                data={"part_number": str(part_number)},
                files={"file": (filename, file_data[start:start + chunk_size], mime_type)},
                timeout=300,
            )
        result = self._file_upload_post(f"/{upload_id}/complete", json={}, timeout=30)
        self._check_uploaded(result)
        return upload_id

    @staticmethod
    def _check_uploaded(upload):
        if upload.get("status") != "uploaded":
            raise ValueError(f"Notion file upload did not finish (status: {upload.get('status')})")


def validate_page_properties(properties: dict[str, Any]) -> None:
    """Reject source values that exceed Notion's page property write limits."""
    for name, value in properties.items():
        options = value.get("multi_select", [])
        if len(options) > 100:
            raise ValueError(f"{name!r} exceeds Notion's limit of 100 multi-select options")
        if any("," in option.get("name", "") for option in options):
            raise ValueError(f"{name!r} includes a multi-select option name containing a comma")
        if len(value.get("url") or "") > 2000:
            raise ValueError(f"{name!r} exceeds Notion's 2000-character URL limit")
        title = value.get("title", [])
        if len(title) > 100 or any(len(item.get("text", {}).get("content", "")) > 2000 for item in title):
            raise ValueError(f"{name!r} exceeds Notion's title rich text limits")


def create_notebook_database_schema() -> dict[str, Any]:
    """Create schema for notebook database.

    Returns:
        Properties schema dict for database creation
    """
    return {
        "Name": {"title": {}},  # Required: Every database needs a title property
        "Tags": {"multi_select": {}},
        "URL": {"url": {}},
        "Created": {"date": {}},
        "Updated": {"date": {}},
        "Partial Import": {"checkbox": {}},  # Flag for notes with import failures
    }


def note_to_database_properties(note, database_schema: dict[str, Any] | None = None, partial_import: bool = False) -> dict[str, Any]:
    """Convert EvernoteNote to database row properties.

    Args:
        note: EvernoteNote object
        database_schema: Optional existing database schema to adapt to
        partial_import: If True, marks the note as having import failures

    Returns:
        Properties dict for page creation in database
    """
    # If we have the database schema, use its actual property names
    if database_schema:
        return _adapt_to_database_schema(note, database_schema, partial_import)
    
    # Default properties for new database
    props = {
        "Name": {"title": [{"type": "text", "text": {"content": note.title}}]},
        "Created": {"date": {"start": note.created.isoformat()}},
        "Updated": {"date": {"start": note.updated.isoformat()}},
    }

    # Only add optional properties if they have values
    if note.url:
        props["URL"] = {"url": note.url}
    
    if note.tags:
        props["Tags"] = {"multi_select": [{"name": tag} for tag in note.tags]}
    
    # Mark as partial import if there were failures
    if partial_import:
        props["Partial Import"] = {"checkbox": True}

    return props


def _adapt_to_database_schema(note, database_schema: dict[str, Any], partial_import: bool = False) -> dict[str, Any]:
    """Adapt note properties to match existing database schema.

    Args:
        note: EvernoteNote object
        database_schema: Database properties schema from Notion API
                        Format: {"PropertyName": {"title": {}}} or {"PropertyName": {"type": "title", ...}}
        partial_import: If True, marks the note as having import failures

    Returns:
        Properties dict adapted to the database schema
    """
    props = {}
    
    # Find the title property (required)
    # Schema can be in two formats:
    # 1. From database creation: {"Name": {"title": {}}}
    # 2. From API retrieval: {"Name": {"type": "title", "title": {}}}
    title_prop_name = None
    for prop_name, prop_def in database_schema.items():
        # Check both formats
        if "title" in prop_def or prop_def.get("type") == "title":
            title_prop_name = prop_name
            break
    
    if title_prop_name:
        props[title_prop_name] = {"title": [{"type": "text", "text": {"content": note.title}}]}
    
    # Map other properties if they exist
    for prop_name, prop_def in database_schema.items():
        # Determine property type - check both schema formats
        prop_type = prop_def.get("type")
        if not prop_type:
            # Schema format from creation: {"url": {}}, {"multi_select": {}}, etc.
            for key in prop_def.keys():
                if key != "id":  # Skip the id field if present
                    prop_type = key
                    break
        
        if prop_type == "url" and note.url:
            props[prop_name] = {"url": note.url}
        elif prop_type == "date":
            # Map to Created or Updated based on name
            prop_name_lower = prop_name.lower()
            if "create" in prop_name_lower:
                props[prop_name] = {"date": {"start": note.created.isoformat()}}
            elif "update" in prop_name_lower or "edit" in prop_name_lower or "modify" in prop_name_lower:
                props[prop_name] = {"date": {"start": note.updated.isoformat()}}
        elif prop_type == "multi_select" and note.tags:
            props[prop_name] = {"multi_select": [{"name": tag} for tag in note.tags]}
        elif prop_type == "checkbox" and "partial" in prop_name.lower() and "import" in prop_name.lower():
            # Handle Partial Import checkbox
            props[prop_name] = {"checkbox": partial_import}
    
    return props


def _extract_page_title(page: dict[str, Any]) -> str:
    """Extract title from a page object.

    Args:
        page: Page object from Notion API

    Returns:
        Page title string, or empty string if not found
    """
    parts = page.get("title") or next(
        (value["title"] for value in page.get("properties", {}).values() if "title" in value), [],
    )
    return "".join(part.get("plain_text", part.get("text", {}).get("content", "")) for part in parts)
