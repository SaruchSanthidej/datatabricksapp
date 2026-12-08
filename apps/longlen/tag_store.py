"""Validation and transactional access to the Azure SQL PI tag master."""

import json
import os
import struct
from contextlib import contextmanager
from datetime import date, datetime
from typing import TypedDict
from uuid import UUID

import pyodbc

TABLE = "[datafactory].[CHEMBI_MST_pi_tag_master]"
COLUMNS = [
    "pipeline_id", "tag_name", "pi_server", "calc_basis", "retrieval_mode",
    "unit", "description", "no_data_value", "is_active", "remarks",
    "updated_at", "updated_by",
]
EDITABLE_COLUMNS = ["tag_name", "unit", "description", "remarks"]
MAX_BATCH = 500
REQUEST_COLUMNS = [
    "request_id", "batch_id", "pipeline_id", "tag_name", "pi_server", "calc_basis",
    "unit", "description", "remarks", "status", "submitted_by", "submitted_at",
    "reviewed_by", "reviewed_at", "review_reason",
]
CHOICE_TYPES = {"pipeline", "pi_server", "calc_basis"}


class ValidationError(ValueError):
    pass


class TagRow(TypedDict):
    tag_name: str
    unit: str | None
    description: str | None
    remarks: str | None


def text(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError("Grid values must be text.")
    return value.strip()


def validate_batch(
    pipeline: object, pi_server: object, calc_basis: object, rows: list[dict],
) -> tuple[str, str, str | None, list[TagRow]]:
    pipeline, pi_server = text(pipeline), text(pi_server)
    if not pipeline or not pi_server:
        raise ValidationError("Choose both a pipeline and a PI server.")
    basis = None if pipeline == "COMP_EVENT" else text(calc_basis)
    if pipeline != "COMP_EVENT" and not basis:
        raise ValidationError("Choose a calculation basis.")
    if not rows or len(rows) > MAX_BATCH:
        raise ValidationError(f"Enter between 1 and {MAX_BATCH} rows.")
    cleaned: list[TagRow] = []
    seen = set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValidationError(f"Row {index}: expected a row of text values.")
        values = {column: text(row.get(column)) for column in EDITABLE_COLUMNS}
        if not any(values.values()):
            continue
        tag = values["tag_name"]
        if not tag:
            raise ValidationError(f"Row {index}: tag name is required.")
        if any(char in tag for char in "'\";,"):
            raise ValidationError(f"Row {index}: tag names cannot contain quotes, ; or ,.")
        if tag.casefold() in seen:
            raise ValidationError(f"Row {index}: duplicate tag name in this batch: {tag}.")
        seen.add(tag.casefold())
        cleaned.append(TagRow(
            tag_name=tag, unit=values["unit"] or None,
            description=values["description"] or None, remarks=values["remarks"] or None,
        ))
    if not cleaned:
        raise ValidationError("Enter at least one tag. Empty trailing rows are ignored.")
    return pipeline, pi_server, basis, cleaned


def _odbc_value(value: str) -> str:
    return "{" + value.replace("}", "}}") + "}"


@contextmanager
def connection(token: str):
    token_bytes = token.encode("utf-16-le")
    packed_token = struct.pack("<I", len(token_bytes)) + token_bytes
    connection_string = ";".join([
        "DRIVER=" + _odbc_value(os.getenv("SQL_ODBC_DRIVER", "ODBC Driver 18 for SQL Server")),
        "SERVER=" + _odbc_value("tcp:" + os.getenv(
            "SQL_SERVER", "azchemedpsrv81.database.windows.net"
        ) + ",1433"),
        "DATABASE=" + _odbc_value(os.getenv("SQL_DATABASE", "CHEMTRNDB")),
        "Encrypt=yes", "TrustServerCertificate=no", "Connection Timeout=30",
    ])
    conn = pyodbc.connect(connection_string, attrs_before={1256: packed_token}, autocommit=False)
    conn.timeout = 30
    try:
        yield conn
    finally:
        conn.close()


def _serializable_value(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def read_master(token: str, page: int, page_size: int, search: str, sort: list[dict]):
    page, page_size = max(0, int(page)), min(100, max(1, int(page_size)))
    ordering = []
    ordered_columns = set()
    for item in sort:
        column, direction = item.get("column_id"), item.get("direction")
        if column in COLUMNS and column not in ordered_columns and direction in ("asc", "desc"):
            ordering.append(f"[{column}] {direction}")
            ordered_columns.add(column)
    ordering.extend(f"[{column}]" for column in ("pipeline_id", "tag_name", "pi_server") if column not in ordered_columns)
    where, params = "", []
    if search:
        where = """ WHERE CHARINDEX(?, [tag_name]) > 0
            OR CHARINDEX(?, [pipeline_id]) > 0 OR CHARINDEX(?, [pi_server]) > 0
            OR CHARINDEX(?, [description]) > 0"""
        params = [search] * 4
    with connection(token) as conn:
        cursor = conn.cursor()
        total = cursor.execute(f"SELECT COUNT_BIG(*) FROM {TABLE}" + where, *params).fetchone()[0]
        cursor.execute(
            f"SELECT {', '.join('[' + col + ']' for col in COLUMNS)} FROM {TABLE}"
            + where + " ORDER BY " + ", ".join(ordering)
            + " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY",
            *params, page * page_size, page_size,
        )
        records = [
            {name: _serializable_value(value) for name, value in zip(COLUMNS, row)}
            for row in cursor.fetchall()
        ]
    return records, total


def _procedure(token: str, name: str, params: tuple = (), write: bool = False) -> list[dict]:
    with connection(token) as conn:
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"EXEC [datafactory].[{name}] " + ", ".join("?" for _ in params), *params,
            )
            columns = [column[0] for column in cursor.description]
            records = [
                {key: _serializable_value(value) for key, value in zip(columns, row)}
                for row in cursor.fetchall()
            ]
            if write:
                conn.commit()
        except pyodbc.Error as exc:
            conn.rollback()
            message = str(exc)
            if "PI_REGISTRY:" in message:
                detail = message.split("PI_REGISTRY:", 1)[1].split("(50001)", 1)[0].strip()
                raise ValidationError(detail) from exc
            raise
    return records


def read_choices(token: str, include_inactive: bool = False) -> list[dict]:
    return _procedure(token, "pi_tag_choices", (include_inactive,))


def submit_tags(token: str, pipeline, pi_server, calc_basis, rows) -> dict:
    pipeline, pi_server, basis, batch = validate_batch(pipeline, pi_server, calc_basis, rows)
    return _procedure(
        token, "pi_tag_submit", (pipeline, pi_server, basis, json.dumps(batch)), write=True,
    )[0]


def read_requests(token: str, page: int, status: str, admin: bool = False):
    if status not in ("", "Pending", "Approved", "Rejected"):
        raise ValidationError("Choose a valid request status.")
    records = _procedure(token, "pi_tag_requests", (admin, status or None, max(0, int(page)) * 25, 25))
    total = records[0]["total_count"] if records else 0
    # A count-only row also represents pages beyond the filtered result.
    return [
        {**{key: row[key] for key in REQUEST_COLUMNS}, "id": row["request_id"]}
        for row in records if row["request_id"] is not None
    ], total


def review_tag(token: str, request_id: str, decision: str, reason: str | None) -> None:
    try:
        request_id = str(UUID(text(request_id)))
    except ValueError as exc:
        raise ValidationError("Select one tag request to review.") from exc
    if decision not in ("Approved", "Rejected"):
        raise ValidationError("Choose approve or reject.")
    reason = text(reason)
    if decision == "Rejected" and not reason:
        raise ValidationError("A rejection reason is required.")
    if len(reason) > 1000:
        raise ValidationError("Review reasons are limited to 1,000 characters.")
    _procedure(token, "pi_tag_review", (request_id, decision, reason or None), write=True)


def save_choice(token: str, kind: str, value: str, active: bool) -> None:
    value = text(value)
    if kind not in CHOICE_TYPES or not value or len(value) > 255:
        raise ValidationError("Choose a valid choice type and enter a value of 1-255 characters.")
    _procedure(token, "pi_tag_save_choice", (kind, value, bool(active)), write=True)
