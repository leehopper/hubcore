"""Copy standing proofs to the status cells of a Google Sheet tracker."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from requests import Response, Session

from hubcore import openlist
from hubcore.settings import load


@contextmanager
def _step(description: str) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        raise ValueError(f"{description}: {error}") from error


def _check_response(response: Response) -> None:
    if not 200 <= response.status_code < 300:
        raise ValueError(f"HTTP {response.status_code}: {response.text[:300]}")


def _column_number(column: str) -> int:
    if not re.fullmatch(r"[A-Za-z]{1,3}", column):
        raise ValueError(f"invalid column letters {column!r}")
    number = 0
    for letter in column.upper():
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _cell(row: list[str | None], offset: int) -> str:
    return (row[offset] or "") if offset < len(row) else ""


def sync(
    *,
    settings: str | Path,
    list_name: str,
    sheet_id: str,
    tab: str,
    id_column: str,
    status_column: str,
    last_status_column: str,
    credentials: str | Path,
    dry_run: bool = False,
    session: Session | None = None,
) -> list[str]:
    """Sync one tracker and return the lines to print, including any preview."""
    with _step("reading the hub"):
        selection = openlist.show(load(Path(settings)), now=datetime.now(UTC), list_name=list_name)
        proofs: dict[str, str] = {}
        for row in openlist.list_rows(selection):
            look = row["look"]
            proofs[row["id"]] = (look["proves"] or look["quote"] or look["rule"]) if look is not None else ""

    with ExitStack() as resources:
        with _step("reading the sheet"):
            id_number, status_number, last_number = map(_column_number, (id_column, status_column, last_status_column))
            if len({id_number, status_number, last_number}) != 3:
                raise ValueError("the three columns must be distinct")
            columns = {
                id_number: id_column.upper(),
                status_number: status_column.upper(),
                last_number: last_status_column.upper(),
            }
            tab = "'" + tab.replace("'", "''") + "'"
            first = min(columns)
            read_range = f"{tab}!{columns[first]}1:{columns[max(columns)]}"
            base_url = f"https://sheets.googleapis.com/v4/spreadsheets/{quote(sheet_id, safe='')}/values/"
            if session is None:
                session = resources.enter_context(AuthorizedSession(Credentials.from_authorized_user_file(credentials)))
            response = session.get(base_url + quote(read_range, safe=""))
            _check_response(response)
            data = response.json()
            rows = data.get("values", []) if isinstance(data, dict) else None
            if not isinstance(rows, list) or any(not isinstance(row, list) for row in rows):
                raise ValueError("sheet returned invalid rows")
            notices = []
            changes: dict[int, str] = {}
            manual = 0
            matched = False
            for row_number, row in enumerate(rows, start=1):
                line_id = _cell(row, id_number - first)
                proof = proofs.get(line_id)
                if proof is None:
                    continue
                matched = True
                if not proof:
                    continue
                status = _cell(row, status_number - first)
                last = _cell(row, last_number - first)
                if status and status != last:
                    manual += 1
                    notices.append(
                        f"left: row {row_number}, line {line_id}: the cell holds text the script did not write"
                    )
                    continue
                if status == last == proof:
                    continue
                changes[row_number] = proof
                if dry_run:
                    notices.append(
                        f"would write: row {row_number}, line {line_id}: {json.dumps(proof, ensure_ascii=False)}"
                    )
            if proofs and not matched:
                raise ValueError(f"no sheet row carries an ID from list {list_name!r} in column {columns[id_number]}")

        if changes and not dry_run:
            with _step("updating the sheet"):
                start, end = min(changes), max(changes)
                left, right = sorted((status_number, last_number))
                write_range = f"{tab}!{columns[left]}{start}:{columns[right]}{end}"
                # A null skips a cell, including cells between the two status columns.
                values: list[list[str | None]] = [[None] * (right - left + 1) for _ in range(start, end + 1)]
                for row_number, proof in changes.items():
                    values[row_number - start][0] = proof
                    values[row_number - start][-1] = proof
                response = session.put(
                    base_url + quote(write_range, safe="") + "?valueInputOption=RAW",
                    json={"values": values},
                )
                _check_response(response)

    written = "Would write" if dry_run else "Wrote"
    notices.append(
        f"{written} {len(changes)} {'row' if len(changes) == 1 else 'rows'}. "
        f"Left {manual} {'row' if manual == 1 else 'rows'} with manual statuses."
    )
    return notices


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", required=True)
    parser.add_argument("--list", dest="list_name", required=True)
    parser.add_argument("--sheet-id", required=True)
    parser.add_argument("--tab", required=True)
    parser.add_argument("--id-column", required=True)
    parser.add_argument("--status-column", required=True)
    parser.add_argument("--last-status-column", required=True)
    parser.add_argument("--credentials", required=True, type=Path, help="path to the Google authorized-user JSON file")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        notices = sync(**vars(args))
    except ValueError as error:
        print(f"list-to-sheet: {error}", file=sys.stderr)
        return 1
    for notice in notices:
        print(notice)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
