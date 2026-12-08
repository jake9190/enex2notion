from itertools import groupby

from bs4 import Tag

from enex2notion.note_parser.string_extractor import extract_string
from enex2notion.notion_blocks.table import NotionTableBlock
from enex2notion.notion_blocks.text import TextProp


def parse_table(element, is_email=False):
    rows = _convert_table_into_rows(element)
    if not rows or not rows[0]:
        return None

    table = NotionTableBlock(columns=len(rows[0]))
    for row in rows:
        table.add_row(row)
    return table


def _convert_table_into_rows(table: Tag):
    source_rows = (row for row in table.find_all("tr") if row.find_parent("table") is table)
    rows = []
    width = 0

    for _, group in groupby(source_rows, key=lambda row: id(row.parent)):
        group_rows = list(group)
        occupied_until = {}
        for index, row in enumerate(group_rows):
            cells = {}
            column = 0
            for cell in row.find_all(["td", "th"]):
                if cell.find_parent("tr") is not row:
                    continue
                colspan = max(1, _cell_span(cell, "colspan", 1000))
                rowspan = _cell_span(cell, "rowspan", len(group_rows) - index)
                rowspan = rowspan or len(group_rows) - index

                while any(occupied_until.get(slot, 0) > index for slot in range(column, column + colspan)):
                    column += 1

                cells[column] = extract_string(cell)
                for slot in range(column, column + colspan):
                    occupied_until[slot] = index + rowspan
                column += colspan

            width = max(width, column)
            rows.append(cells)

    # Notion tables use a rectangular grid. Store merged text in the leading cell.
    return [[cells.get(column) or TextProp("") for column in range(width)] for cells in rows]


def _cell_span(cell, name, limit):
    try:
        count = int(cell.get(name, "1"))
    except ValueError:
        return 1
    return min(count, limit) if count >= 0 else 1
