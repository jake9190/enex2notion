import logging

from enex2notion.notion_api_wrapper import create_notebook_database_schema
from enex2notion.utils_exceptions import NoteUploadFailException

logger = logging.getLogger(__name__)


def get_notebook_page(wrapper, root_page_id, title):
    """Get or create notebook page.

    Args:
        wrapper: NotionAPIWrapper instance
        root_page_id: Parent page ID
        title: Notebook title

    Returns:
        Page ID string
    """
    try:
        return _get_notebook_page(wrapper, root_page_id, title)
    except Exception as e:
        raise NoteUploadFailException from e


def _get_notebook_page(wrapper, root_page_id, title):
    """Internal: Get or create notebook page."""
    pages = wrapper.find_children(root_page_id, title, "page")
    if len(pages) > 1:
        raise ValueError(f"Multiple pages named {title!r} exist under the import root")
    if pages:
        return pages[0]["id"]

    # Create new page
    logger.info(f"Creating new notebook page: {title}")
    page = wrapper.create_page(parent_id=root_page_id, title=title)
    return page["id"]


def get_notebook_database(wrapper, root_page_id, title):
    """Get or create notebook database.

    Args:
        wrapper: NotionAPIWrapper instance
        root_page_id: Parent page ID
        title: Database title

    Returns:
        Tuple of (database_id, database_schema)
    """
    try:
        return _get_notebook_database(wrapper, root_page_id, title)
    except Exception as e:
        raise NoteUploadFailException from e


def _get_notebook_database(wrapper, root_page_id, title):
    """Internal: Get or create notebook database."""
    databases = wrapper.find_children(root_page_id, title, "database")
    if len(databases) > 1:
        raise ValueError(f"Multiple databases named {title!r} exist under the import root")
    if databases:
        database_id = databases[0]["id"]
        database = wrapper.get_database(database_id)
        logger.info(f"Using existing notebook database: {title}")
        return database_id, database["properties"]

    schema = create_notebook_database_schema()
    database = wrapper.create_database(parent_id=root_page_id, title=title, properties_schema=schema)
    logger.info(f"Created notebook database: {title}")
    return database["id"], schema
