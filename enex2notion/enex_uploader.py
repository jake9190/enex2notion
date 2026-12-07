import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace

from notion_client.errors import APIResponseError
from tqdm import tqdm

from enex2notion.enex_types import EvernoteNote
from enex2notion.image_handler import upload_image_to_notion
from enex2notion.notion_block_converter import (
    INVALID_SOURCE_URL_WARNING, MAX_NOTION_URL_LENGTH, convert_block_to_api_format,
)
from enex2notion.notion_api_wrapper import note_to_database_properties
from enex2notion.notion_blocks.uploadable import NotionUploadableBlock
from enex2notion.parse_warnings import init_warnings, get_warnings, clear_warnings
from enex2notion.partial_import_handler import create_error_summary_block, create_source_bookmark
from enex2notion.utils_exceptions import NoteUploadFailException

logger = logging.getLogger(__name__)

PROGRESS_BAR_WIDTH = 80
MAX_APPEND_BYTES = 500_000
MAX_APPEND_BLOCKS = 100
MAX_APPEND_ELEMENTS = 1000
INVALID_IMAGE_URL_WARNING = "Image omitted because Notion rejected its URL."


def upload_note(wrapper, root_id, note: EvernoteNote, note_blocks, errors, is_database=False, database_schema=None, rejected_tracker=None, notebook_name="", unsupported_dir=None):
    """Upload note to Notion using official API.

    Args:
        wrapper: NotionAPIWrapper instance
        root_id: Parent page/database ID
        note: EvernoteNote object
        note_blocks: List of block objects
        errors: List of error messages from parsing
        is_database: True if uploading to database, False for page
        database_schema: Database schema dict for adapting properties
        rejected_tracker: RejectedFilesTracker instance (optional)
        notebook_name: Name of notebook for tracking rejected files
        unsupported_dir: Directory to save unsupported files (optional)
    
    Returns:
        Tuple of (page_id, had_errors, errors) where:
        - page_id: Notion page ID
        - had_errors: True if partial import
        - errors: Updated list of all errors/warnings
    """
    try:
        return _upload_note(wrapper, root_id, note, note_blocks, errors, is_database, database_schema, rejected_tracker, notebook_name, unsupported_dir)
    except Exception as e:
        error_msg = str(e).lower()
        if "is not a property that exists" in error_msg:
            logger.error("")
            logger.error("✗ DATABASE SCHEMA MISMATCH")
            logger.error("  The database exists but has the wrong properties.")
            logger.error("")
            logger.error("SOLUTION: Delete the existing database and retry")
            logger.error("  1. Open Notion")
            logger.error("  2. Find and delete the database under 'Evernote ENEX Import'")
            logger.error("  3. Run this command again")
            logger.error("")
        elif "could not find" in error_msg or "make sure the relevant" in error_msg:
            logger.error("")
            logger.error("✗ DATABASE ACCESS ERROR")
            logger.error("  The database was created but the Integration doesn't have access.")
            logger.error("")
            logger.error("SOLUTION: The database should inherit permissions from the root page.")
            logger.error("  If this persists:")
            logger.error("  1. Open the database in Notion")
            logger.error("  2. Click '...' → 'Add connections'")
            logger.error("  3. Select your Integration")
            logger.error("  4. Or delete the database and let it be recreated")
            logger.error("")
        raise NoteUploadFailException from e


def _collect_uploadable_blocks(blocks, uploadable_list):
    """Recursively collect all uploadable blocks (images, PDFs, files).
    
    Args:
        blocks: List of blocks to scan
        uploadable_list: Output list to append uploadable blocks to
    """
    for block in blocks:
        if isinstance(block, NotionUploadableBlock):
            uploadable_list.append(block)
        
        # Process children recursively
        if hasattr(block, "children") and block.children:
            _collect_uploadable_blocks(block.children, uploadable_list)


def _upload_single_file(block, notion_api, rejected_tracker, notebook_name, note_title, unsupported_dir, failed_uploads_list):
    """Upload a single file block to Notion.
    
    Args:
        block: Block to upload (Image, PDF, or File)
        notion_api: NotionAPIWrapper instance
        rejected_tracker: RejectedFilesTracker instance (optional)
        notebook_name: Name of notebook for tracking
        note_title: Title of note for tracking
        unsupported_dir: Directory to save unsupported files (optional)
        failed_uploads_list: List to collect failed upload info
        
    Returns:
        Tuple of (block, upload_id, warnings) where upload_id is None if failed,
        and warnings is a list of warning messages from this upload
    """
    # Initialize warnings for this thread
    from enex2notion.parse_warnings import init_warnings, get_warnings, clear_warnings
    clear_warnings()
    init_warnings()
    
    upload_id = upload_image_to_notion(
        block.resource, notion_api, rejected_tracker, notebook_name, note_title, unsupported_dir, failed_uploads_list
    )
    
    # Collect warnings from this thread
    warnings = get_warnings()
    
    return (block, upload_id, warnings)


def _process_image_blocks(blocks, notion_api, rejected_tracker=None, notebook_name="", note_title="", unsupported_dir=None, failed_uploads_list=None):
    """Process uploadable blocks: upload to Notion concurrently and set file_upload IDs.
    
    Handles images, PDFs, and generic files with concurrent uploads (max 3 workers
    to respect Notion's ~3 req/s rate limit).
    
    Returns:
        List of warnings collected from all file uploads
    
    Args:
        blocks: List of blocks to process
        notion_api: NotionAPIWrapper instance for uploading
        rejected_tracker: RejectedFilesTracker instance (optional)
        notebook_name: Name of notebook for tracking rejected files
        note_title: Title of note for tracking rejected files
        unsupported_dir: Directory to save unsupported files (optional)
        failed_uploads_list: List to collect failed upload info (filename, path)
    """
    from enex2notion.parse_warnings import add_warning
    
    # Collect all uploadable blocks
    uploadable_blocks = []
    _collect_uploadable_blocks(blocks, uploadable_blocks)
    
    if not uploadable_blocks:
        return []
    
    # Upload files concurrently with thread pool (max 3 workers for rate limiting)
    logger.debug(f"Uploading {len(uploadable_blocks)} files concurrently...")
    
    all_warnings = []
    
    with ThreadPoolExecutor(max_workers=3) as executor:
        # Submit all upload tasks
        future_to_block = {
            executor.submit(
                _upload_single_file, block, notion_api, rejected_tracker, notebook_name, note_title, unsupported_dir, failed_uploads_list
            ): block
            for block in uploadable_blocks
        }
        
        # Collect results as they complete
        for future in as_completed(future_to_block):
            try:
                block, upload_id, warnings = future.result()
                
                # Collect warnings from worker thread
                if warnings:
                    all_warnings.extend(warnings)
                    # Also add to main thread's warning context
                    for warning in warnings:
                        add_warning(warning)
                
                if upload_id:
                    block.attrs["file_upload_id"] = upload_id
                    block_type = block.__class__.__name__
                    logger.debug(f"Uploaded {block_type}, file_upload ID: {upload_id}")
                else:
                    # Mark block as failed so we can add a placeholder
                    block.attrs["upload_failed"] = True
                    block_type = block.__class__.__name__
                    # Check if this file was saved to disk (appears in failed_uploads_list)
                    # If file is in failed_uploads_list, it was successfully saved to disk
                    was_saved_to_disk = False
                    if failed_uploads_list and hasattr(block, 'resource') and block.resource:
                        # Check if this resource's file appears in failed_uploads by filename
                        resource_filename = getattr(block.resource, 'file_name', None)
                        if resource_filename:
                            for failed_file in failed_uploads_list:
                                if failed_file.get('filename') == resource_filename:
                                    was_saved_to_disk = True
                                    logger.debug(f"{block_type} saved to disk: {failed_file.get('path')}")
                                    break
                    
                    if not was_saved_to_disk:
                        # Actual upload failure - this is unexpected
                        logger.warning(f"Failed to upload {block_type}")
            except Exception as e:
                block = future_to_block[future]
                block.attrs["upload_failed"] = True
                filename = getattr(block.resource, "file_name", None) or "[unnamed]"
                warning = f"File upload failed: {filename!r} - {e}"
                all_warnings.append(warning)
                add_warning(warning)
                logger.error(warning)
    
    return all_warnings


def _convert_note_blocks(note_blocks):
    api_blocks = []
    for block in note_blocks:
        converted = convert_block_to_api_format(block)
        if not converted:
            continue
        converted_blocks = converted if isinstance(converted, list) else [converted]
        if block.__class__.__name__ != "NotionTableBlock" and block.children:
            parent = converted_blocks[-1]
            parent_type = parent["type"]
            child_blocks = _convert_note_blocks(block.children)
            if parent_type in {"paragraph", "bulleted_list_item", "numbered_list_item", "to_do", "toggle", "quote", "callout"} or (
                parent_type in {"heading_1", "heading_2", "heading_3"} and parent[parent_type].get("is_toggleable")
            ):
                parent[parent_type].setdefault("children", []).extend(child_blocks)
            else:
                converted_blocks.extend(child_blocks)
        api_blocks.extend(converted_blocks)
    return api_blocks


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _upload_block_tree(wrapper, parent_id, api_blocks, uploaded_roots=None, after=None, errors=None):
    """Append each level separately; tables must retain their initial row payload."""
    if errors is None:
        errors = []

    def append(payload, anchor):
        options = {"after": anchor} if anchor is not None else {}
        try:
            result = wrapper.append_blocks(block_id=parent_id, children=payload, **options)
        except APIResponseError as error:
            lines = str(error).strip().lower().splitlines()
            if lines and lines[0] == "content creation failed. fix the following:":
                lines = lines[1:]
            if (
                error.status != 400
                or not lines
                or any(line.strip().rstrip(".") != "invalid image url" for line in lines)
                or not any(block["type"] == "image" for block in payload)
            ):
                raise
            # Notion reports the invalid URLs without identifying the affected blocks.
            if len(payload) > 1:
                midpoint = len(payload) // 2
                first = append(payload[:midpoint], anchor)
                next_anchor = first[-1]["id"] if anchor is not None else None
                return first + append(payload[midpoint:], next_anchor)
            errors.append(INVALID_IMAGE_URL_WARNING)
            logger.warning("%s Parent block: %s", INVALID_IMAGE_URL_WARNING, parent_id)
            result = wrapper.append_blocks(block_id=parent_id, children=[{
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": INVALID_IMAGE_URL_WARNING}}]},
            }], **options)
        if uploaded_roots is not None:
            uploaded_roots.extend(result)
        if len(result) != len(payload):
            raise RuntimeError(
                f"Notion returned an unexpected number of uploaded blocks: expected {len(payload)}, "
                f"received {len(result)} (parent={parent_id}, after={anchor}). "
                "The request may have created blocks; inspect the page before retrying."
            )
        return result

    uploaded_blocks = []
    envelope = {"children": []}
    if after is not None:
        envelope["after"] = max((after, "0" * 36), key=len)
    overhead = _json_size(envelope)

    def upload(payload, children, anchor):
        result = append(payload, anchor)
        uploaded_blocks.extend(result)
        for source_block, uploaded_block, child_blocks in zip(payload, result, children):
            if child_blocks:
                try:
                    _upload_block_tree(wrapper, uploaded_block["id"], child_blocks, errors=errors)
                except Exception as error:
                    raise RuntimeError(
                        f"Cannot append children to {source_block['type']} block {uploaded_block['id']}: {error}"
                    ) from error
        return result[-1]["id"] if anchor is not None else None

    payload, children = [], []
    size, elements = overhead, 0
    for block in api_blocks:
        kind = block["type"]
        data = dict(block[kind])
        child_blocks = data.pop("children", [])
        item = {**block, kind: data}
        item_elements = 1
        if kind == "table":
            data["children"] = child_blocks
            child_blocks = []
            item_elements += len(data["children"])
            if item_elements > MAX_APPEND_ELEMENTS or _json_size(item) + overhead > MAX_APPEND_BYTES:
                # Notion requires the first row inline when creating a table.
                child_blocks = data["children"][1:]
                data["children"] = data["children"][:1]
                item_elements = 1 + len(data["children"])
        item_size = _json_size(item)
        if overhead + item_size > MAX_APPEND_BYTES:
            raise RuntimeError(f"Single {kind} block exceeds Notion's append request size limit")
        if payload and (
            len(payload) == MAX_APPEND_BLOCKS
            or size + item_size + 1 > MAX_APPEND_BYTES
            or elements + item_elements > MAX_APPEND_ELEMENTS
        ):
            after = upload(payload, children, after)
            payload, children = [], []
            size, elements = overhead, 0
        size += item_size + bool(payload)
        elements += item_elements
        payload.append(item)
        children.append(child_blocks)
    if payload:
        upload(payload, children, after)
    return uploaded_blocks


def _upload_note(wrapper, root_id, note: EvernoteNote, note_blocks, errors, is_database, database_schema, rejected_tracker, notebook_name, unsupported_dir=None):
    """Internal: Upload note with partial import support.
    
    Note: Failed pages are always kept (marked as partial imports) - no deletion on error.
    """
    # Initialize warnings for conversion phase
    clear_warnings()
    init_warnings()
    
    # CRITICAL: Ensure title is never blank/None to prevent orphaned pages
    if not note.title or not note.title.strip():
        note.title = "[Untitled Note]"
        logger.warning(f"Note had blank title - assigned default: {note.title}")
        if not errors:
            errors = []
        if "Note had no title" not in str(errors):
            errors.append("Note had no title in Evernote - assigned default title")
    
    logger.debug(f"Creating new page for note '{note.title}'")
    logger.debug(f"  Parent ID: {root_id}")
    logger.debug(f"  Is database: {is_database}")
    logger.debug(f"  Database schema received: {database_schema}")
    logger.debug(f"  Errors: {len(errors)} errors" if errors else "  No errors")
    
    property_note = note
    if is_database and note.url and len(note.url) > MAX_NOTION_URL_LENGTH:
        property_note = replace(note, url="")
        errors = [*(errors or []), INVALID_SOURCE_URL_WARNING]

    # Determine if this is a partial import
    has_errors = bool(errors)
    
    # Prepend error summary and source bookmark if there are errors
    if has_errors:
        # Create error summary block
        error_block = create_error_summary_block(errors)
        if error_block:
            note_blocks.insert(0, error_block)
        
        # Add source bookmark if webclip with URL
        if note.url:
            bookmark_block = create_source_bookmark(note.url)
            if bookmark_block:
                # Insert after error summary
                insert_pos = 1 if error_block else 0
                note_blocks.insert(insert_pos, bookmark_block)

    # Create page
    if is_database:
        properties = note_to_database_properties(property_note, database_schema, partial_import=has_errors)
        logger.debug(f"  Generated properties: {properties}")
        new_page = wrapper.create_page(parent_id=root_id, title=note.title, properties=properties)
    else:
        new_page = wrapper.create_page(parent_id=root_id, title=note.title)

    page_id = new_page["id"]

    # Process uploadable blocks (images, PDFs, files): upload to Notion and set file_upload IDs
    failed_uploads = []  # Track failed uploads for database entry
    file_upload_warnings = _process_image_blocks(note_blocks, wrapper, rejected_tracker, notebook_name, note.title, unsupported_dir, failed_uploads)
    
    # Merge file upload warnings with errors
    if file_upload_warnings:
        errors = list(errors) if errors else []
        errors.extend(file_upload_warnings)
        has_errors = True

    # Convert blocks to API format
    api_blocks = _convert_note_blocks(note_blocks)
    
    # Collect any warnings from conversion phase
    conversion_warnings = get_warnings()
    if conversion_warnings:
        # Merge with existing errors
        errors = list(errors) if errors else []
        errors.extend(conversion_warnings)
        # Update has_errors flag
        has_errors = bool(errors)
        
    # Update page properties and error summary if we have any errors
    if has_errors:
        # Update database properties to set partial import flag
        if is_database:
            logger.debug("  Updating page to mark as partial import")
            try:
                properties = note_to_database_properties(property_note, database_schema, partial_import=True)
                wrapper.client.pages.update(page_id=page_id, properties=properties)
            except Exception as e:
                logger.warning(f"Failed to update partial import flag: {e}")
        
        # Remove old error block if it exists
        if api_blocks and api_blocks[0].get("type") == "callout":
            api_blocks.pop(0)
        
        # Create updated error block with all errors
        error_block = create_error_summary_block(errors)
        if error_block:
            error_block_api = convert_block_to_api_format(error_block)
            if error_block_api:
                api_blocks.insert(0, error_block_api)

    # Upload blocks in batches and track user action marker block IDs
    progress_iter = tqdm(
        iterable=range(0, len(api_blocks), 100),
        total=(len(api_blocks) + 99) // 100,
        unit="batch",
        leave=False,
        ncols=PROGRESS_BAR_WIDTH,
    )

    block_upload_error = None
    block_warnings = []
    uploaded_blocks = []  # Store all uploaded block objects with IDs
    
    try:
        for start_idx in progress_iter:
            batch = api_blocks[start_idx : start_idx + 100]
            uploaded_blocks.extend(_upload_block_tree(wrapper, page_id, batch, errors=block_warnings))
    except Exception as e:
        # Block upload failed - keep page as partial import
        block_upload_error = str(e)
        logger.warning(f"Block upload failed after retries: {block_upload_error}")
        
        block_warnings.append(f"Failed to upload blocks: {block_upload_error}")

    if block_warnings:
        errors = list(errors or []) + block_warnings
        if is_database and not has_errors:
            try:
                properties = note_to_database_properties(property_note, database_schema, partial_import=True)
                wrapper.client.pages.update(page_id=page_id, properties=properties)
                logger.debug("  Marked page as partial import due to block upload warnings")
            except Exception as update_err:
                logger.warning(f"Failed to update partial import flag: {update_err}")
        has_errors = True

    if block_warnings:
        logger.warning(f"Note '{note.title}' uploaded with errors (page created but some blocks failed)")
    else:
        logger.debug(f"Successfully uploaded note '{note.title}' with {len(api_blocks)} blocks")
    
    # Map user action marker blocks to their block IDs
    # This allows us to create direct block links in the exception database
    user_action_blocks = {}  # Maps block index to block ID
    for idx, uploaded_block in enumerate(uploaded_blocks):
        # Check if this is a user action marker (callout with wrench emoji)
        block_type = uploaded_block.get("type")
        if block_type == "callout":
            callout_data = uploaded_block.get("callout", {})
            icon = callout_data.get("icon", {})
            # Check for wrench emoji in icon
            if icon.get("type") == "emoji" and icon.get("emoji") == "🔧":
                user_action_blocks[idx] = uploaded_block["id"]
    
    return (page_id, has_errors, errors, failed_uploads, user_action_blocks)
