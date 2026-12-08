"""Convert internal block representations to official Notion API format."""
import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit

from enex2notion.notion_blocks.text import NotionTextBlock, TextProp
from enex2notion.parse_warnings import add_warning

logger = logging.getLogger(__name__)
MAX_NOTION_URL_LENGTH = 2000
INVALID_SOURCE_URL_WARNING = "Invalid source URL: exceeds Notion's 2,000-character limit."
OVERLONG_EVERNOTE_LINK_WARNING = "Evernote link URL was too long to keep a resolvable reference; preserved the URL as text."


def is_link_warning(message):
    return message in {INVALID_SOURCE_URL_WARNING, OVERLONG_EVERNOTE_LINK_WARNING} or message.startswith((
        "Invalid URL marked with broken-link icon:", "Invalid bookmark URL:",
    ))


def _is_valid_url(url: str) -> bool:
    """Check if URL is valid for Notion API.
    
    Args:
        url: URL string to validate
        
    Returns:
        True if URL is valid, False otherwise
    """
    if not isinstance(url, str) or not url or len(url) > MAX_NOTION_URL_LENGTH:
        return False
    
    # Must start with http:// or https://
    if not url.startswith(("http://", "https://")):
        return False
    
    # Basic URL structure validation
    # Allow any characters after protocol - Notion will do final validation
    url_pattern = re.compile(
        r'^https?://'  # http:// or https://
        r'[^\s/$.?#]+'  # domain (at least one char, no spaces/special)
        r'.*$',  # anything else
        re.IGNORECASE
    )
    
    return bool(url_pattern.match(url)) and _is_notion_compatible_url(url)


def _get_resource_filename(notion_block) -> str:
    """Extract filename from a resource block.
    
    Args:
        notion_block: NotionUploadableBlock with a resource attribute
        
    Returns:
        Filename string, or "unknown file" if not found
    """
    if hasattr(notion_block, "resource") and notion_block.resource:
        resource = notion_block.resource
        if hasattr(resource, "file_name") and resource.file_name:
            return resource.file_name
        # Fall back to hash if available
        if hasattr(resource, "md5") and resource.md5:
            return f"{resource.md5} (unnamed)"
    return "unknown file"


def _get_download_location(notion_block) -> str:
    """Extract download location from a resource block.
    
    Args:
        notion_block: NotionUploadableBlock with a resource attribute
        
    Returns:
        Download location string, or None if not found
    """
    if hasattr(notion_block, "resource") and notion_block.resource:
        resource = notion_block.resource
        if hasattr(resource, "attrs") and isinstance(resource.attrs, dict):
            return resource.attrs.get("download_location")
    return None


def _create_failed_upload_placeholder(filename: str, file_type: str, download_location: str = None) -> dict[str, Any]:
    """Create a visible placeholder for a failed file upload.
    
    This creates a distinctive marker that users can search for.
    
    Args:
        filename: Name of the file that failed to upload
        file_type: Type of file ("image", "PDF", "file")
        download_location: Optional path where file was saved to disk
        
    Returns:
        Callout block dict in API format
    """
    # Build message
    if download_location:
        message = f"📎 USER ACTION REQUIRED: File saved to disk\n"
        message += f"File: {filename}\n"
        message += f"Location: {download_location}\n"
        message += "Action: Upload manually from the file location above"
    else:
        message = f"⚠️ USER ACTION REQUIRED: File upload failed\n"
        message += f"File: {filename}\n"
        message += "Action: Check logs for error details"
    
    # Create callout marker
    callout = {
        "type": "callout",
        "callout": {
            "rich_text": [
                {
                    "type": "text",
                    "text": {"content": message},
                    "annotations": {
                        "bold": True,
                        "italic": False,
                        "strikethrough": False,
                        "underline": False,
                        "code": False,
                        "color": "default"
                    }
                }
            ],
            "icon": {"type": "emoji", "emoji": "🔧"},
            "color": "red_background"
        }
    }
    
    return callout


def _create_inline_warning_marker(message: str) -> dict[str, Any]:
    """Create a compact inline warning paragraph for format transformations.
    
    Args:
        message: Warning message to display
        
    Returns:
        Paragraph block dict in API format
    """
    return {
        "type": "paragraph",
        "paragraph": {
            "rich_text": [
                {
                    "type": "text",
                    "text": {"content": "⚠️ "},
                    "annotations": {
                        "bold": False,
                        "italic": False,
                        "strikethrough": False,
                        "underline": False,
                        "code": False,
                        "color": "orange"
                    }
                },
                {
                    "type": "text",
                    "text": {"content": message},
                    "annotations": {
                        "bold": False,
                        "italic": True,
                        "strikethrough": False,
                        "underline": False,
                        "code": False,
                        "color": "gray"
                    }
                }
            ],
            "color": "default"
        }
    }


def convert_block_to_api_format(notion_block) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Convert internal block to official API format.

    Args:
        notion_block: Internal NotionBaseBlock instance

    Returns:
        Block dict in official API format, list of blocks (for split tables), or None if unsupported
    """
    # Get the class name of the internal block
    class_name = notion_block.__class__.__name__
    
    # Map class names to conversion functions
    converters = {
        "NotionTextBlock": _convert_text_block,
        "NotionHeaderBlock": lambda b: _convert_heading(b, 1),
        "NotionSubheaderBlock": lambda b: _convert_heading(b, 2),
        "NotionSubsubheaderBlock": lambda b: _convert_heading(b, 3),
        "NotionBulletedListBlock": lambda b: _convert_list_item(b, "bulleted_list_item"),
        "NotionNumberedListBlock": lambda b: _convert_list_item(b, "numbered_list_item"),
        "NotionTodoBlock": _convert_todo,
        "NotionDividerBlock": _convert_divider,
        "NotionBookmarkBlock": _convert_bookmark,
        "NotionCodeBlock": _convert_code,
        "NotionQuoteBlock": _convert_quote,
        "NotionCalloutBlock": _convert_callout,
        "NotionImageBlock": _convert_image,
        "NotionImageEmbedBlock": _convert_image_embed,
        "NotionVideoBlock": _convert_video,
        "NotionAudioBlock": _convert_audio,
        "NotionPDFBlock": _convert_pdf,
        "NotionFileBlock": _convert_file,
        "NotionTableBlock": _convert_table,
    }

    converter = converters.get(class_name)
    
    if converter:
        try:
            result = converter(notion_block)
            # Tables may return a list if they were split
            return result
        except Exception as e:
            logger.error(f"Failed to convert block type {class_name}: {e}")
            return None
    
    logger.warning(f"Unsupported block type: {class_name}")
    return None


def _convert_text_block(notion_block) -> dict[str, Any] | list[dict[str, Any]]:
    """Convert text block to paragraph.
    
    Returns:
        Single paragraph or list of paragraphs if content exceeds 100 rich_text items
    """
    text_prop = getattr(notion_block, "text_prop", None)
    rich_text, overflow = _convert_text_prop_with_overflow(text_prop) if text_prop else ([], [])
    
    blocks = [{
        "type": "paragraph",
        "paragraph": {
            "rich_text": rich_text if rich_text else [],
            "color": "default"
        }
    }]
    
    # Add overflow as additional paragraphs (no warning - this is normal API behavior)
    for overflow_chunk in overflow:
        blocks.append({
            "type": "paragraph",
            "paragraph": {
                "rich_text": overflow_chunk,
                "color": "default"
            }
        })
    
    return blocks if len(blocks) > 1 else blocks[0]


def _convert_rich_text_block(notion_block, block_type: str, **attributes):
    text_prop = getattr(notion_block, "text_prop", None)
    rich_text, overflow = _convert_text_prop_with_overflow(text_prop) if text_prop else ([], [])
    block = {"type": block_type, block_type: {"rich_text": rich_text, **attributes}}
    if not overflow:
        return block

    if block_type in {"bulleted_list_item", "numbered_list_item", "to_do", "callout"}:
        block[block_type]["children"] = [
            {"type": "paragraph", "paragraph": {"rich_text": chunk, "color": "default"}}
            for chunk in overflow
        ]
        return block

    return [block] + [
        {"type": block_type, block_type: {"rich_text": chunk, **attributes}}
        for chunk in overflow
    ]


def _convert_heading(notion_block, level: int) -> dict[str, Any] | list[dict[str, Any]]:
    """Convert heading block."""
    return _convert_rich_text_block(notion_block, f"heading_{level}", color="default")


def _convert_list_item(notion_block, list_type: str) -> dict[str, Any]:
    """Convert list item block."""
    attributes = {"color": "default"}
    if "list_start_index" in notion_block.attrs:
        attributes["list_start_index"] = notion_block.attrs["list_start_index"]
    return _convert_rich_text_block(notion_block, list_type, **attributes)


def _convert_todo(notion_block) -> dict[str, Any]:
    """Convert todo block."""
    checked = notion_block.attrs.get("checked", False)
    return _convert_rich_text_block(notion_block, "to_do", checked=checked, color="default")


def _convert_divider(notion_block) -> dict[str, Any]:
    """Convert divider block."""
    return {"type": "divider", "divider": {}}


def _convert_bookmark(notion_block) -> dict[str, Any] | list[dict[str, Any]]:
    """Convert bookmark block."""
    url = notion_block.attrs.get("link", "").strip()
    
    # Validate URL - Notion requires proper HTTP/HTTPS URLs
    if not url:
        logger.warning("Bookmark block has empty URL - converting to paragraph")
        add_warning("Empty bookmark removed")
        return {
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"type": "text", "text": {"content": "⚠️ [Empty bookmark]"}}],
                "color": "default"
            }
        }
    
    # Ensure URL has proper protocol (http://, https://, or custom schemes like evernote://)
    # Only add https:// if there's no protocol at all (no ://)
    if "://" not in url:
        logger.warning(f"Bookmark URL missing protocol: {url} - adding https://")
        url = f"https://{url}"
    
    # Basic validation - check if URL has valid structure
    if not _is_valid_url(url):
        logger.warning("Invalid bookmark URL: %.80s - converting to paragraph", url)
        add_warning(f"Invalid bookmark URL: {url[:80]}")
        return _convert_text_block(NotionTextBlock(text_prop=TextProp(f"⚠️ [Invalid link: {url}]")))
    
    return _with_caption({"type": "bookmark", "bookmark": {"url": url}}, notion_block)


def _convert_code(notion_block) -> dict[str, Any] | list[dict[str, Any]]:
    """Convert code block."""
    language = notion_block.attrs.get("language", "plain text")
    return _convert_rich_text_block(notion_block, "code", language=language)


def _convert_quote(notion_block) -> dict[str, Any] | list[dict[str, Any]]:
    """Convert quote block."""
    return _convert_rich_text_block(notion_block, "quote", color="default")


def _convert_callout(notion_block) -> dict[str, Any]:
    """Convert callout block."""
    icon = notion_block.attrs.get("icon", "💡")
    return _convert_rich_text_block(
        notion_block, "callout", icon={"type": "emoji", "emoji": icon}, color="default"
    )


def _convert_image(notion_block) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Convert image block.
    
    Uses file_upload type with the uploaded file ID.
    If upload failed, creates a visible placeholder.
    """
    # Get file_upload ID from block attributes
    # The ID should be set by uploading the image before conversion
    file_upload_id = notion_block.attrs.get("file_upload_id")
    upload_failed = notion_block.attrs.get("upload_failed", False)
    
    if not file_upload_id:
        if upload_failed:
            # Create a visible placeholder (single callout block)
            filename = _get_resource_filename(notion_block)
            download_loc = _get_download_location(notion_block)
            return _create_failed_upload_placeholder(filename, "image", download_loc)
        logger.warning("Image block has no file_upload_id - skipping")
        return None
    
    return _with_caption({
        "type": "image",
        "image": {
            "type": "file_upload",
            "file_upload": {
                "id": file_upload_id
            }
        }
    }, notion_block)


def _convert_image_embed(notion_block) -> dict[str, Any] | list[dict[str, Any]]:
    """Convert external image embed block.
    
    Uses external type with the source URL.
    Let Notion's API validate the URL.
    """
    # Get source URL from block attributes
    source_url = notion_block.attrs.get("source") or notion_block.attrs.get("display_source")
    
    if not source_url:
        logger.warning("Image embed block has no source URL - skipping")
        add_warning("Image embed missing source URL - needs manual review")
        
        # Create user action required marker (single callout block)
        callout = {
            "type": "callout",
            "callout": {
                "rich_text": [
                    {
                        "type": "text",
                        "text": {"content": "🖼️ USER ACTION REQUIRED: Image embed missing URL\nAction: Add the image URL or upload the image manually"},
                        "annotations": {
                            "bold": True,
                            "italic": False,
                            "strikethrough": False,
                            "underline": False,
                            "code": False,
                            "color": "default"
                        }
                    }
                ],
                "icon": {"type": "emoji", "emoji": "🔧"},
                "color": "orange_background"
            }
        }
        
        return callout
    
    logger.debug(f"Creating external image embed with URL: {source_url}")
    
    return _with_caption({
        "type": "image",
        "image": {
            "type": "external",
            "external": {
                "url": source_url
            }
        }
    }, notion_block)


def _with_caption(payload, notion_block):
    caption = notion_block.attrs.get("caption")
    if not caption:
        return payload

    rich_text, overflow = _convert_text_prop_with_overflow(TextProp(caption))
    payload[payload["type"]]["caption"] = rich_text
    if not overflow:
        return payload
    return [payload, *(
        {"type": "paragraph", "paragraph": {"rich_text": chunk, "color": "default"}}
        for chunk in overflow
    )]


def _convert_text_prop_with_overflow(text_prop) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """Convert text property to rich_text array with overflow handling.

    Args:
        text_prop: TextProp object with text and properties

    Returns:
        Tuple of (main_rich_text, overflow_chunks)
        - main_rich_text: First 100 items
        - overflow_chunks: List of 100-item chunks for additional blocks
    """
    if not text_prop or not hasattr(text_prop, "properties"):
        return [], []
    
    rich_text_items = list(_rich_text_items(text_prop.properties))
    
    if not rich_text_items:
        return [{"type": "text", "text": {"content": ""}}], []
    
    chunks = [[]]
    size = 0
    for item in rich_text_items:
        item_size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
        # Leave room for the enclosing block and request metadata.
        if len(chunks[-1]) == 100 or size + item_size > 490_000:
            chunks.append([])
            size = 0
        chunks[-1].append(item)
        size += item_size
    return chunks[0], chunks[1:]


def _convert_text_prop(text_prop, max_items: int = 100) -> list[dict[str, Any]]:
    """Convert text property to rich_text array (legacy, truncates overflow).

    Args:
        text_prop: TextProp object with text and properties
        max_items: Maximum number of rich_text items (Notion API limit is 100)

    Returns:
        List of rich_text objects (limited to max_items)
    """
    main_text, _ = _convert_text_prop_with_overflow(text_prop)
    return main_text[:max_items] if main_text else [{"type": "text", "text": {"content": ""}}]


def _rich_text_items(properties):
    text_limit = 2000
    for prop in properties:
        if not prop or not prop[0]:
            continue
        label = prop[0]
        item = _create_rich_text_object(label, prop[1:])
        text = item["text"]
        content = text["content"]
        parts = [content]
        if len(content) > text_limit and content.startswith(f"[{label}]("):
            # The resolver needs a complete Evernote Markdown link in one item.
            url = content[len(label) + 3:-1]
            reference = f" [Evernote link]({url})"
            if len(reference) > text_limit:
                add_warning(OVERLONG_EVERNOTE_LINK_WARNING)
                reference = f" ({url})"
            parts = [label, reference]
        for part in parts:
            for start in range(0, len(part), text_limit):
                yield {**item, "text": {**text, "content": part[start:start + text_limit]}}


def _create_rich_text_object(text: str, formatting: list) -> dict[str, Any]:
    """Create a single rich_text object with formatting.

    Args:
        text: Text content
        formatting: List of formatting instructions

    Returns:
        Rich text object dict
    """
    annotations = {
        "bold": False,
        "italic": False,
        "strikethrough": False,
        "underline": False,
        "code": False,
        "color": "default"
    }
    
    link_url = None
    
    # Parse formatting
    if formatting:
        for fmt in formatting[0] if formatting else []:
            if not isinstance(fmt, list):
                continue
                
            if not fmt:
                continue
                
            fmt_type = fmt[0]
            
            if fmt_type == "b":
                annotations["bold"] = True
            elif fmt_type == "i":
                annotations["italic"] = True
            elif fmt_type == "s":
                annotations["strikethrough"] = True
            elif fmt_type == "_":
                annotations["underline"] = True
            elif fmt_type == "c":
                annotations["code"] = True
            elif fmt_type == "a" and len(fmt) > 1:
                # Store URL for validation before adding to rich_text
                link_url = fmt[1]
            elif fmt_type == "h" and len(fmt) > 1:
                # Color mapping from notion-py to official API
                color_map = {
                    "gray": "gray",
                    "brown": "brown",
                    "orange": "orange",
                    "yellow": "yellow",
                    "green": "green",
                    "blue": "blue",
                    "purple": "purple",
                    "pink": "pink",
                    "red": "red",
                    "gray_background": "gray_background",
                    "brown_background": "brown_background",
                    "orange_background": "orange_background",
                    "yellow_background": "yellow_background",
                    "green_background": "green_background",
                    "blue_background": "blue_background",
                    "purple_background": "purple_background",
                    "pink_background": "pink_background",
                    "red_background": "red_background",
                }
                annotations["color"] = color_map.get(fmt[1], "default")
    
    rich_text_obj = {
        "type": "text",
        "text": {"content": text},
        "annotations": annotations
    }
    
    # Validate URL before adding as link
    # Notion API rejects certain URL schemes (evernote://, malformed mongodb://, etc.)
    if link_url:
        if _is_notion_compatible_url(link_url):
            # Valid URL - add as clickable link
            logger.debug(f"Adding link to text: {link_url}")
            rich_text_obj["text"]["link"] = {"url": link_url.strip()}
        else:
            # Invalid URL for Notion - handle based on scheme
            if link_url.lower().startswith("evernote://"):
                # Evernote internal links: Convert to markdown format for future remapping
                # This is NOT treated as an error - user will handle remapping separately
                # No warning marker needed - link is preserved in markdown format
                rich_text_obj["text"]["content"] = f"[{text}]({link_url})"
                logger.debug(f"Converted evernote:// link to markdown (not an error): {link_url}")
            else:
                # Other invalid URLs: Mark as broken link and add to warnings for tracking
                # Add broken-link marker with error icon next to the link text
                if len(text) <= 1997:
                    rich_text_obj["text"]["content"] = f"🔗❌ {text}"
                # Add to warnings so it gets tracked in the database
                logger.info(f"Invalid URL marked with broken-link icon: {link_url[:100]}")
                add_warning(f"Invalid URL marked with broken-link icon: {link_url[:100]}")
    
    return rich_text_obj


def _is_notion_compatible_url(url: str) -> bool:
    """Check if URL scheme is compatible with Notion API.
    
    Notion API rejects certain URL schemes:
    - evernote:// (internal Evernote links)
    - Malformed URLs (incomplete connection strings, etc.)
    
    Args:
        url: URL string to validate
        
    Returns:
        True if Notion will accept this URL as a link
    """
    if not url or not isinstance(url, str):
        return False
    
    url = url.strip()
    
    if not url or len(url) > MAX_NOTION_URL_LENGTH or any(char.isspace() for char in url):
        return False
    
    # Reject special/internal schemes that Notion's public API doesn't support
    invalid_schemes = {"evernote", "about", "file", "javascript", "data", "vbscript"}
    for invalid_scheme in invalid_schemes:
        if url.lower().startswith(f"{invalid_scheme}:"):
            return False
    
    # Must have a colon to be a URL
    if ":" not in url:
        return False
    
    scheme = url.split(":", 1)[0].lower()
    remainder = url.split(":", 1)[1]
    if scheme in {"http", "https", "ftp", "ftps"}:
        try:
            return bool(urlsplit(url).hostname)
        except ValueError:
            return False
    
    # Common valid schemes that Notion's public API supports
    valid_schemes = {"mailto", "tel"}
    
    if scheme in valid_schemes:
        # Basic check - should have something after the colon
        return len(remainder) > 0
    
    # For other schemes (mongodb, ssh, etc.), check if properly formed
    # Reject obviously broken URLs like "mongodb://llocker" (no domain)
    if scheme and remainder.startswith("//"):
        # Check if there's actually a host/domain after //
        host_part = remainder[2:].split("/")[0].split("?")[0]
        # Must have at least a domain-like structure
        # Reject single words without dots (unless localhost)
        if host_part and (":" in host_part or "." in host_part or host_part == "localhost"):
            return True
        return False
    
    # For non-// schemes (like mailto:), accept if there's content
    return len(remainder) > 0


def _convert_pdf(notion_block) -> dict[str, Any]:
    """Convert PDF block.
    
    Uses file_upload type with the uploaded file ID.
    If upload failed, creates a visible placeholder.
    """
    # Get file_upload ID from block attributes
    file_upload_id = notion_block.attrs.get("file_upload_id")
    upload_failed = notion_block.attrs.get("upload_failed", False)
    
    if not file_upload_id:
        if upload_failed:
            # Create a visible placeholder (single callout block)
            filename = _get_resource_filename(notion_block)
            download_loc = _get_download_location(notion_block)
            return _create_failed_upload_placeholder(filename, "PDF", download_loc)
        logger.warning("PDF block has no file_upload_id - skipping")
        return None
    
    return {
        "type": "pdf",
        "pdf": {
            "type": "file_upload",
            "file_upload": {
                "id": file_upload_id
            }
        }
    }


def _convert_video(notion_block) -> dict[str, Any]:
    """Convert video block.
    
    Uses file_upload type with the uploaded file ID.
    If upload failed, creates a visible placeholder.
    """
    # Get file_upload ID from block attributes
    file_upload_id = notion_block.attrs.get("file_upload_id")
    upload_failed = notion_block.attrs.get("upload_failed", False)
    
    if not file_upload_id:
        if upload_failed:
            # Create a visible placeholder (single callout block)
            filename = _get_resource_filename(notion_block)
            download_loc = _get_download_location(notion_block)
            return _create_failed_upload_placeholder(filename, "video", download_loc)
        logger.warning("Video block has no file_upload_id - skipping")
        return None
    
    return {
        "type": "video",
        "video": {
            "type": "file_upload",
            "file_upload": {
                "id": file_upload_id
            }
        }
    }


def _convert_audio(notion_block) -> dict[str, Any]:
    """Convert audio block.
    
    Uses file_upload type with the uploaded file ID.
    If upload failed, creates a visible placeholder.
    """
    # Get file_upload ID from block attributes
    file_upload_id = notion_block.attrs.get("file_upload_id")
    upload_failed = notion_block.attrs.get("upload_failed", False)
    
    if not file_upload_id:
        if upload_failed:
            # Create a visible placeholder (single callout block)
            filename = _get_resource_filename(notion_block)
            download_loc = _get_download_location(notion_block)
            return _create_failed_upload_placeholder(filename, "audio", download_loc)
        logger.warning("Audio block has no file_upload_id - skipping")
        return None
    
    return {
        "type": "audio",
        "audio": {
            "type": "file_upload",
            "file_upload": {
                "id": file_upload_id
            }
        }
    }


def _convert_file(notion_block) -> dict[str, Any]:
    """Convert generic file block.
    
    Uses file_upload type with the uploaded file ID.
    If upload failed, creates a visible placeholder.
    """
    # Get file_upload ID from block attributes
    file_upload_id = notion_block.attrs.get("file_upload_id")
    upload_failed = notion_block.attrs.get("upload_failed", False)
    
    if not file_upload_id:
        if upload_failed:
            # Create a visible placeholder (single callout block)
            filename = _get_resource_filename(notion_block)
            download_loc = _get_download_location(notion_block)
            return _create_failed_upload_placeholder(filename, "file", download_loc)
        logger.warning("File block has no file_upload_id - skipping")
        return None
    
    return {
        "type": "file",
        "file": {
            "type": "file_upload",
            "file_upload": {
                "id": file_upload_id
            }
        }
    }


def _convert_table(notion_block) -> dict[str, Any] | list[dict[str, Any]]:
    """Convert table block.
    
    Notion API requires:
    - table block with table_width and has_column_header/has_row_header
    - table_row blocks as children
    - Maximum 100 rows per table
    
    Returns:
        Single table dict or list of table dicts if split required
    """
    # Get number of columns from the table block
    num_columns = len(notion_block._columns) if hasattr(notion_block, "_columns") else 0
    
    if num_columns == 0:
        logger.warning("Table block has no columns - skipping")
        return None
    
    # Build all table rows
    all_table_rows = []
    header_row = None
    
    for idx, row in enumerate(notion_block.children):
        row_cells = []
        continuation_rows_data = []
        
        # Extract cell content from each column
        for col_idx, col_id in enumerate(notion_block._columns):
            cell_prop_key = f"properties.{col_id}"
            cell_properties = row.properties.get(cell_prop_key, [])
            # Convert cell properties to rich_text, returns (main_cell, continuation_chunks)
            cell_text, continuation_chunks = _convert_cell_properties(cell_properties)
            row_cells.append(cell_text)
            
            # Track if any cell needs continuation
            if continuation_chunks:
                # Ensure we have enough continuation rows
                while len(continuation_rows_data) < len(continuation_chunks):
                    continuation_rows_data.append([[] for _ in range(len(notion_block._columns))])
                # Store continuation data for this column
                for chunk_idx, chunk in enumerate(continuation_chunks):
                    continuation_rows_data[chunk_idx][col_idx] = chunk
        
        row_dict = {
            "type": "table_row",
            "table_row": {
                "cells": row_cells
            }
        }
        
        # First row is typically the header
        if idx == 0:
            header_row = row_dict
        else:
            all_table_rows.append(row_dict)

        for continuation_cells in continuation_rows_data:
            all_table_rows.append({
                "type": "table_row",
                "table_row": {
                    "cells": [
                        cell or [{"type": "text", "text": {"content": ""}}]
                        for cell in continuation_cells
                    ]
                }
            })
    
    # Check if we need to split the table (Notion limit: 100 rows including header)
    # If we have a header, max data rows = 99; without header, max = 100
    max_rows_per_table = 99 if header_row else 100
    
    if len(all_table_rows) <= max_rows_per_table:
        # Single table - no split needed
        children = [header_row] + all_table_rows if header_row else all_table_rows
        
        # Validate that we have at least one row
        if not children:
            logger.warning("Table has no rows - skipping")
            return None
        
        return {
            "type": "table",
            "table": {
                "table_width": num_columns,
                "has_column_header": header_row is not None,
                "has_row_header": False,
                "children": children
            }
        }
    
    # Need to split into multiple tables
    num_split_tables = (len(all_table_rows) + max_rows_per_table - 1) // max_rows_per_table
    add_warning(
        f"Table with {len(all_table_rows)} rows split into {num_split_tables} separate tables "
        f"(API limit: {max_rows_per_table} rows per table)"
    )
    logger.warning(
        f"Table has {len(all_table_rows)} rows (limit: {max_rows_per_table}). "
        f"Splitting into multiple tables."
    )
    
    tables = []
    for table_idx, i in enumerate(range(0, len(all_table_rows), max_rows_per_table)):
        chunk = all_table_rows[i:i + max_rows_per_table]
        # Include header in each split table
        children = [header_row] + chunk if header_row else chunk
        
        tables.append({
            "type": "table",
            "table": {
                "table_width": num_columns,
                "has_column_header": header_row is not None,
                "has_row_header": False,
                "children": children
            }
        })
        
        # Add warning marker between split tables (except after the last one)
        if table_idx < num_split_tables - 1:
            tables.append(_create_inline_warning_marker(
                f"Table continuation {table_idx + 2} of {num_split_tables} (API limit: {max_rows_per_table} rows per table)"
            ))
    
    return tables


def _convert_cell_properties(cell_properties: list) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """Convert cell properties to rich_text array.
    
    Cell properties are in notion-py format: [[text]] or [[text, [[formatting]]]]
    Notion API limit: max 100 rich_text items per cell
    
    Returns:
        Tuple of (main_cell_rich_text, continuation_chunks)
        - main_cell_rich_text: First 100 items for the main cell
        - continuation_chunks: List of 100-item chunks for continuation rows
    """
    if not cell_properties:
        return [{"type": "text", "text": {"content": ""}}], []
    
    rich_text_items = list(_rich_text_items(cell_properties))
    
    if not rich_text_items:
        return [{"type": "text", "text": {"content": ""}}], []
    
    # Notion API limit: max 100 rich_text items per table cell
    if len(rich_text_items) > 100:
        num_continuation_rows = (len(rich_text_items) - 100 + 99) // 100
        add_warning(
            f"Table cell content split across {num_continuation_rows + 1} rows "
            f"(API limit: 100 formatting segments per cell, had {len(rich_text_items)})"
        )
        logger.warning(
            f"Table cell has {len(rich_text_items)} rich_text items, splitting into continuation rows. "
            "Content will be preserved across multiple rows."
        )
        # Split into chunks of 100
        main_cell = rich_text_items[:100]
        continuation_chunks = [
            rich_text_items[i:i+100] 
            for i in range(100, len(rich_text_items), 100)
        ]
        return main_cell, continuation_chunks
    
    return rich_text_items, []
