# --- diagnostics bootstrap: install crash/exception logging before app code ---
import os as _diag_os
import sys as _diag_sys

_diag_dir = _diag_os.path.dirname(_diag_os.path.abspath(__file__))
if _diag_dir not in _diag_sys.path:
    _diag_sys.path.insert(0, _diag_dir)
import app_diagnostics  # noqa: E402

app_diagnostics.install_diagnostics()
# --- end diagnostics bootstrap ---

import logging
import math
import os

from dotenv import load_dotenv

load_dotenv(os.path.join(_diag_dir, ".env"))

import dash_bootstrap_components as dbc
import msal
import pyodbc
import requests
from dash import Dash, Input, Output, State, ctx, dash_table, dcc, html, no_update
from flask import has_request_context, session

import identity
import security
import tag_store

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

dash_app = Dash(
    __name__, external_stylesheets=[dbc.themes.BOOTSTRAP],
    title="PI Tag Registry", update_title="Working...", suppress_callback_exceptions=True,
)
server = dash_app.server
identity.init_app(server)

SAMPLE_ROWS = [
    dict(zip(tag_store.COLUMNS, values))
    for values in [
        ("AVG_DAILY", "DEMO.FLOW.001", "demo-pi", "TimeWeighted", None,
         "m3/h", "Example feed flow (sample only)", None, True, None, None, None),
        ("AVG_DAILY", "DEMO.TEMP.002", "demo-pi", "EventWeighted", None,
         "degC", "Example temperature (sample only)", None, True, None, None, None),
        ("COMP_EVENT", "DEMO.STATE.003", "demo-pi", None, None,
         None, "Example equipment status (sample only)", None, True, None, None, None),
    ]
]
TABLE_STYLE = dict(
    style_table={"overflowX": "auto"},
    style_cell={
        "fontFamily": "inherit", "fontSize": 13, "textAlign": "left",
        "padding": "13px 15px", "minWidth": 130, "maxWidth": 350,
        "overflow": "hidden", "textOverflow": "ellipsis",
        "color": "var(--ink)", "backgroundColor": "var(--surface)",
        "border": "none", "borderBottom": "1px solid var(--line)",
    },
    style_header={
        "backgroundColor": "var(--blue-soft)", "fontWeight": 600,
        "color": "var(--ink)", "borderBottom": "1px solid var(--line)",
    },
    style_data_conditional=[{
        "if": {"state": "selected"}, "backgroundColor": "var(--blue)",
        "border": "1px solid var(--accent)",
    }],
)


def blank_rows():
    return [{column: "" for column in tag_store.EDITABLE_COLUMNS} for _ in range(5)]


def options(values):
    return [{"label": value, "value": value} for value in values]


def notice(message, color="info"):
    return dbc.Alert(message, color=color, class_name="notice", dismissable=False)


SAMPLE_CHOICES = [
    {"choice_type": kind, "choice_value": value, "is_active": True, "updated_by": "Example admin", "updated_at": None}
    for kind, values in [
        ("pipeline", ["AVG_DAILY", "COMP_EVENT"]),
        ("pi_server", ["demo-pi"]),
        ("calc_basis", ["TimeWeighted", "EventWeighted"]),
    ] for value in values
]
SAMPLE_REQUESTS = [
    {
        **{key: None for key in tag_store.REQUEST_COLUMNS},
        "request_id": f"00000000-0000-0000-0000-{index:012d}",
        "id": f"00000000-0000-0000-0000-{index:012d}",
        "batch_id": "00000000-0000-0000-0000-000000000010",
        "pipeline_id": "AVG_DAILY", "pi_server": "demo-pi",
        "tag_name": f"EXAMPLE.REQUEST.{index:03d}", "calc_basis": "TimeWeighted",
        "description": "Illustrative request - not stored in Azure SQL",
        "status": status, "submitted_by": "Example requester",
        "review_reason": "Example: use the maintained replacement tag." if status == "Rejected" else None,
    }
    for index, status in enumerate(["Pending", "Approved", "Rejected"], 1)
]


def request_table(table_id, admin=False):
    display_columns = [
        "status", "tag_name", "pipeline_id", "pi_server", "calc_basis", "unit",
        "submitted_by", "submitted_at", "reviewed_by", "reviewed_at", "review_reason",
        "description", "remarks", "request_id", "batch_id",
    ]
    return dash_table.DataTable(
        id=table_id, data=[],
        columns=[{"name": key.replace("_", " ").title(), "id": key} for key in display_columns],
        editable=False, page_action="custom", page_current=0, page_size=25, page_count=0,
        row_selectable="single" if admin else False, selected_row_ids=[],
        style_data_conditional=TABLE_STYLE["style_data_conditional"] + [
            {"if": {"filter_query": '{status} = "' + status + '"', "column_id": "status"},
             "color": color, "backgroundColor": background, "fontWeight": 600}
            for status, color, background in [
                ("Pending", "#64573d", "#f8efd9"),
                ("Approved", "#285f4b", "#e7f2eb"),
                ("Rejected", "#8b3e3e", "#f9ece9"),
            ]
        ],
        **{key: value for key, value in TABLE_STYLE.items() if key != "style_data_conditional"},
    )


def status_filter(component_id, default=""):
    return dcc.Dropdown(
        id=component_id, options=[{"label": "All statuses", "value": ""}] + options(["Pending", "Approved", "Rejected"]),
        value=default, clearable=False, optionHeight=44,
    )


def registration_panel(can_submit):
    return html.Div([
        html.Section([
            html.Div([
                html.Div([html.Span("01", className="step"), html.H2("Choose a destination")], className="section-title"),
                html.Button("Refresh choices", id="refresh-choices", className="button secondary"),
            ], className="section-heading"),
            html.P("Only active choices supplied by an administrator can be selected.", className="muted small"),
            html.Div([
                html.Div([
                    html.Label(label, htmlFor=component_id),
                    dcc.Dropdown(
                        id=component_id, options=[], value=None, placeholder=f"Select {label.lower()}",
                        clearable=False, optionHeight=44,
                    ),
                    html.Div(id="basis-help", className="field-help") if kind == "calc_basis" else None,
                ])
                for label, component_id, kind in [
                    ("Pipeline", "pipeline", "pipeline"), ("PI server", "pi-server", "pi_server"),
                    ("Calculation basis", "calc-basis", "calc_basis"),
                ]
            ], className="selector-grid"),
            html.Div(id="choices-status"),
        ], className="card-panel"),
        html.Section([
            html.Div([
                html.Div([html.Span("02", className="step"), html.H2("Prepare your request")], className="section-title"),
                html.Span("Each tag is reviewed individually", className="muted small"),
            ], className="section-heading"),
            html.P(
                "Paste from Excel: tag name, unit, description, remarks. Empty trailing rows are ignored. "
                "Up to 500 tags per submission.", className="muted small",
            ),
            dash_table.DataTable(
                id="tag-grid", data=blank_rows(),
                columns=[{"name": name.replace("_", " ").title() + (" *" if name == "tag_name" else ""), "id": name, "type": "text"} for name in tag_store.EDITABLE_COLUMNS],
                editable=True, row_deletable=True, cell_selectable=True, **TABLE_STYLE,
            ),
            html.Div([
                html.Div([
                    html.Button("+ Add 5 rows", id="add-rows", className="button secondary"),
                    html.Button("Clear grid", id="clear-grid", className="button text-button"),
                ], className="button-group"),
                html.Div([
                    html.Button("Validate batch", id="validate-tags", className="button secondary"),
                    html.Button("Submit for approval", id="submit-tags", className="button primary", disabled=not can_submit),
                ], className="button-group"),
            ], className="grid-toolbar"),
            html.Div(id="registration-status", role="status"),
            html.Div([
                html.Strong("Submit now, register after approval. "),
                "Tags stay pending until an administrator approves or rejects each one. "
                "Only approved tags enter the master and become available to SSIS.",
            ], className="footnote"),
        ], className="card-panel"),
    ], id="submission-panel")


def master_panel(preview):
    return html.Section([
        html.Div([
            html.Div([
                html.H2("Current tag master"),
                html.P("Illustrative records - not connected to Azure SQL." if preview else "Approved tags only. Read-only view queried directly from Azure SQL.", className="muted small"),
            ]),
            html.Button("Refresh table", id="refresh-master", className="button secondary"),
        ], className="section-heading"),
        dcc.Input(id="master-search", type="search", debounce=True, placeholder="Search tags, pipelines, servers or descriptions...", className="text-input search-input"),
        dcc.Loading([
            html.Div(id="master-status", role="status"),
            dash_table.DataTable(
                id="master-table", columns=[{"name": name.replace("_", " ").title(), "id": name} for name in tag_store.COLUMNS],
                data=[], editable=False, page_action="custom", page_current=0,
                page_size=25, page_count=0, sort_action="custom", sort_mode="multi", sort_by=[], **TABLE_STYLE,
            ),
        ], type="dot", color="#75a8c8"),
    ], id="master-panel", className="card-panel", style={"display": "none"})


def requests_panel():
    return html.Section([
        html.Div([
            html.Div([
                html.H2("My requests"),
                html.P("Track each submitted tag, reviewer and rejection reason. Refresh for the latest decisions.", className="muted small"),
            ]),
            html.Button("Refresh requests", id="refresh-requests", className="button secondary"),
        ], className="section-heading"),
        html.Div(status_filter("my-request-status"), className="selector-grid filter-bar"),
        html.Div(id="my-requests-message", role="status"),
        request_table("my-requests"),
    ], id="requests-panel", className="card-panel", style={"display": "none"})


def admin_panel(can_admin, preview):
    return html.Div([
        notice("Admin preview - illustrative queue and choices only. All admin actions are disabled.", "warning") if preview else None,
        html.Section([
            html.Div([
                html.Div([
                    html.H2("Review tag requests"),
                    html.P("Select one tag below. Approve it for registration or reject it with a reason.", className="muted small"),
                ]),
                html.Button("Refresh queue", id="refresh-admin", className="button secondary"),
            ], className="section-heading"),
            html.Div(status_filter("admin-request-status", "Pending"), className="selector-grid filter-bar"),
            html.Div(id="admin-queue-message", role="status"),
            request_table("admin-queue", admin=True),
            html.Div(id="selected-request-details", className="review-detail"),
            html.Label("Review note (required when rejecting)", htmlFor="review-reason"),
            dcc.Textarea(id="review-reason", value="", placeholder="Explain why this tag is being approved or rejected...", maxLength=1000, className="text-input review-reason"),
            html.Div([
                html.Button("Approve selected tag", id="approve-tag", className="button primary", disabled=not can_admin),
                html.Button("Reject selected tag", id="reject-tag", className="button secondary", disabled=not can_admin),
            ], className="button-group review-actions"),
            html.Div(id="admin-review-message", role="status"),
        ], className="card-panel"),
        html.Section([
            html.H2("Manage fixed choices"),
            html.P("Add an allowed value, or select an existing row to activate/deactivate it. Users cannot add their own values.", className="muted small"),
            html.Div(id="admin-choices-message", role="status"),
            dash_table.DataTable(
                id="admin-choices", data=[],
                columns=[{"name": name.replace("_", " ").title(), "id": name} for name in ["choice_type", "choice_value", "is_active", "updated_by", "updated_at"]],
                editable=False, row_selectable="single", selected_row_ids=[],
                page_size=10, sort_action="native", filter_action="native", **TABLE_STYLE,
            ),
            html.Div([
                html.Div([
                    html.Label("Choice type"),
                    dcc.Dropdown(id="choice-kind", options=options(["pipeline", "pi_server", "calc_basis"]), value="pipeline", clearable=False, optionHeight=44),
                ]),
                html.Div([
                    html.Label("Allowed value", htmlFor="choice-value"),
                    dcc.Input(id="choice-value", value="", maxLength=255, placeholder="Value provided by admin", className="text-input"),
                ]),
                html.Div([
                    html.Label("Availability"),
                    dcc.Checklist(id="choice-active", options=[{"label": " Active - users can select this", "value": "active"}], value=["active"]),
                ]),
            ], className="selector-grid choice-editor"),
            html.Button("Save choice", id="save-choice", className="button primary", disabled=not can_admin),
            html.Div(id="choice-save-message", role="status"),
        ], className="card-panel"),
    ], id="admin-panel", style={"display": "none"})


def layout():
    preview = bool(identity.missing_settings())
    actor = identity.current_user() if has_request_context() else None
    can_admin = identity.is_admin() if has_request_context() else False
    auth_error = session.get("auth_error") if has_request_context() else None
    status = "Preview mode" if preview else ("Administrator" if can_admin else ("Signed in" if actor else "Sign-in required"))
    tabs = [("Submit tags", "submit"), ("My requests", "requests"), ("Current master", "master")]
    if preview or can_admin:
        tabs.append(("Admin preview" if preview else "Administration", "admin"))
    auth_action = (
        html.Form(html.Button("Sign out", className="button secondary"), action="/auth/logout", method="post")
        if actor else html.A("Sign in with Microsoft", href="/auth/login", className="button secondary" + (" disabled-link" if preview else ""), **{"aria-disabled": "true" if preview else "false"})
    )
    return html.Div([
        dcc.Store(id="master-revision", data=0), dcc.Store(id="review-revision", data=0), dcc.Store(id="choice-revision", data=0),
        html.Header([
            html.Div([html.Span("PI", className="brand-mark"), html.Div([
                html.Div("TAG REGISTRY", className="brand-name"), html.Div("Data operations workspace", className="muted small"),
            ])], className="brand"),
            html.Div([html.Span(status, className="status-pill"), auth_action], className="header-actions"),
        ], className="topbar"),
        html.Main([
            html.Div([
                html.Div([
                    html.Div("OPERATIONS / PI DATA", className="eyebrow"),
                    html.H1("Good data starts with the right tags."),
                    html.P("Submit a tag. Get it reviewed. Keep your pipelines moving.", className="subtitle"),
                ]),
                html.Div([
                    html.Div("DESTINATION", className="eyebrow"), html.Strong(os.getenv("SQL_DATABASE", "CHEMTRNDB")),
                    html.Div("datafactory.CHEMBI_MST_pi_tag_master", className="destination-table"),
                ], className="destination"),
            ], className="hero"),
            notice([
                html.Strong("Preview - sample data only. "),
                "Explore submission, request tracking and the admin interface. All database writes and admin actions "
                "are disabled until Microsoft sign-in and the SQL workflow are configured.",
                html.Details([
                    html.Summary("Connection setup"),
                    html.P("Set these environment variables: " + ", ".join(identity.missing_settings())),
                    html.P("Run setup_workflow.sql in CHEMTRNDB and configure Entra admin role PI.TagAdmin. See the app README."),
                ]),
            ], "warning") if preview else notice(
                f"Signed in as {actor}. Requests await admin approval before registration." if actor
                else "Sign in with Microsoft to submit tags and track approvals.", "success" if actor else "info",
            ),
            notice(auth_error, "danger") if auth_error else None,
            html.Div([
                html.Span("01  Submit request"), html.Span("02  Admin reviews each tag"), html.Span("03  Approved tags enter master"),
            ], className="approval-strip"),
            dcc.Tabs(id="workspace-tabs", value="submit", children=[
                dcc.Tab(label=label, value=value, className="tab", selected_className="tab selected-tab") for label, value in tabs
            ], className="workspace-tabs"),
            registration_panel(bool(actor) and not preview),
            requests_panel(), master_panel(preview), admin_panel(can_admin and not preview, preview),
            html.Footer([
                html.Span("PI TAG REGISTRY"),
                html.Span("Preview - no database connection" if preview else os.getenv("SQL_SERVER", "azchemedpsrv81.database.windows.net")),
            ]),
        ], className="workspace"),
    ])


dash_app.layout = layout


@dash_app.callback(
    Output("submission-panel", "style"), Output("requests-panel", "style"),
    Output("master-panel", "style"), Output("admin-panel", "style"),
    Input("workspace-tabs", "value"),
)
def show_panel(tab):
    can_view_admin = bool(identity.missing_settings()) or identity.is_admin()
    return tuple(
        {} if tab == name and (name != "admin" or can_view_admin) else {"display": "none"}
        for name in ("submit", "requests", "master", "admin")
    )


@dash_app.callback(
    Output("calc-basis", "disabled"), Output("basis-help", "children"),
    Input("pipeline", "value"),
)
def destination_fields(pipeline):
    is_event = pipeline == "COMP_EVENT"
    return is_event, "COMP_EVENT saves NULL for calculation basis." if is_event else "How PI values are aggregated."


DB_FAILURES = (pyodbc.Error, msal.exceptions.MsalServiceError, requests.RequestException)
WORKFLOW_ERRORS = (tag_store.ValidationError, identity.SignInRequired, identity.PermissionDenied)


def database_error(exc):
    logger.error("Azure SQL operation failed (%s)", type(exc).__name__)
    if isinstance(exc, pyodbc.Error) and exc.args and exc.args[0] == "28000":
        return "Azure SQL rejected your identity. Check the tenant and your CHEMTRNDB database permissions."
    return (
        "Azure SQL could not complete the request. Check the ODBC Driver 18 installation, "
        "network access, database permissions, table schema and setup_workflow.sql. "
        "No success is confirmed; refresh requests and the master before retrying."
    )


@dash_app.callback(
    Output("pipeline", "options"), Output("pi-server", "options"), Output("calc-basis", "options"),
    Output("choices-status", "children"),
    Input("choice-revision", "data"), Input("refresh-choices", "n_clicks"),
)
def load_choices(_revision, _refresh):
    try:
        choices = SAMPLE_CHOICES if identity.missing_settings() else tag_store.read_choices(identity.access_token())
        groups = [options([row["choice_value"] for row in choices if row["choice_type"] == kind and row["is_active"]]) for kind in ("pipeline", "pi_server", "calc_basis")]
        return *groups, (None if choices else notice("No choices are available. Ask an administrator to configure them.", "warning"))
    except WORKFLOW_ERRORS as exc:
        return [], [], [], notice(str(exc), "warning")
    except DB_FAILURES as exc:
        return [], [], [], notice(database_error(exc), "danger")


@dash_app.callback(
    Output("tag-grid", "data"), Output("registration-status", "children"),
    Output("master-revision", "data"),
    Input("add-rows", "n_clicks"), Input("clear-grid", "n_clicks"),
    Input("validate-tags", "n_clicks"), Input("submit-tags", "n_clicks"),
    State("tag-grid", "data"), State("pipeline", "value"),
    State("pi-server", "value"), State("calc-basis", "value"),
    State("master-revision", "data"),
    prevent_initial_call=True,
    running=[
        (Output("validate-tags", "disabled"), True, False),
        (Output("tag-grid", "editable"), False, True),
    ],
)
def edit_batch(_add, _clear, _validate, _submit, rows, pipeline, pi_server, basis, revision):
    trigger = ctx.triggered_id
    if trigger == "add-rows":
        if len(rows) + 5 > tag_store.MAX_BATCH:
            return no_update, notice("The grid is limited to 500 rows.", "warning"), no_update
        return rows + blank_rows(), None, no_update
    if trigger == "clear-grid":
        return blank_rows(), None, no_update
    try:
        pipeline, pi_server, basis, cleaned = tag_store.validate_batch(pipeline, pi_server, basis, rows)
        if trigger == "validate-tags":
            choices = SAMPLE_CHOICES if identity.missing_settings() else tag_store.read_choices(identity.access_token())
            allowed = {(row["choice_type"], row["choice_value"]) for row in choices if row["is_active"]}
            required = [("pipeline", pipeline), ("pi_server", pi_server)]
            if pipeline != "COMP_EVENT":
                required.append(("calc_basis", basis))
            if not all(item in allowed for item in required):
                raise tag_store.ValidationError("Select active choices supplied by an administrator. Refresh choices.")
            return no_update, notice(
                f"{len(cleaned)} tag(s) pass input validation. Nothing saved. "
                "Existing-tag and pending-request checks run when submitting.", "success",
            ), no_update
        token = identity.access_token()
        result = tag_store.submit_tags(token, pipeline, pi_server, basis, rows)
        return blank_rows(), notice(
            f"Submitted {result['submitted']} tag(s) for individual admin approval. "
            f"Batch: {result['batch_id']}. Nothing has been added to the master. Track progress in My requests.", "success",
        ), revision + 1
    except WORKFLOW_ERRORS as exc:
        return no_update, notice(str(exc), "warning"), no_update
    except DB_FAILURES as exc:
        return no_update, notice(database_error(exc), "danger"), no_update


@dash_app.callback(
    Output("master-table", "data"), Output("master-table", "page_count"), Output("master-status", "children"),
    Input("master-table", "page_current"), Input("master-table", "sort_by"),
    Input("master-search", "value"), Input("refresh-master", "n_clicks"),
    Input("master-revision", "data"),
    Input("review-revision", "data"),
)
def load_master(page, sort, search, _refresh, _revision, _reviews):
    if identity.missing_settings():
        rows = [row for row in SAMPLE_ROWS if not search or any(
            search.casefold() in str(row.get(key) or "").casefold()
            for key in ("tag_name", "pipeline_id", "pi_server", "description")
        )]
        for item in reversed(sort or []):
            column = item.get("column_id")
            if column in tag_store.COLUMNS:
                rows.sort(key=lambda row: str(row.get(column) or ""), reverse=item.get("direction") == "desc")
        return rows[page * 25:(page + 1) * 25], math.ceil(len(rows) / 25), notice(f"{len(rows)} sample record(s). Not live data.", "warning")
    try:
        rows, total = tag_store.read_master(identity.access_token(), page, 25, search or "", sort or [])
        return rows, math.ceil(total / 25), html.P(f"{total:,} matching record(s) | 25 per page", className="muted small")
    except WORKFLOW_ERRORS as exc:
        return [], 0, notice(str(exc))
    except DB_FAILURES as exc:
        return [], 0, notice(database_error(exc), "danger")


@dash_app.callback(
    Output("master-table", "page_current"),
    Input("master-search", "value"), Input("master-revision", "data"),
    Input("refresh-master", "n_clicks"),
    Input("review-revision", "data"),
)
def reset_page(_search, _revision, _refresh, _reviews):
    return 0


def request_page(page, status, admin=False):
    if identity.missing_settings():
        rows = [row for row in SAMPLE_REQUESTS if not status or row["status"] == status]
        return rows[page * 25:(page + 1) * 25], math.ceil(len(rows) / 25), notice("Illustrative requests only - no live approval data.", "warning")
    token = identity.admin_token() if admin else identity.access_token()
    rows, total = tag_store.read_requests(token, page, status or "", admin=admin)
    return rows, math.ceil(total / 25), html.P(f"{total:,} matching tag request(s)", className="muted small")


@dash_app.callback(
    Output("my-requests", "data"), Output("my-requests", "page_count"), Output("my-requests-message", "children"),
    Input("my-requests", "page_current"), Input("my-request-status", "value"),
    Input("refresh-requests", "n_clicks"), Input("master-revision", "data"), Input("review-revision", "data"),
)
def load_my_requests(page, status, _refresh, _submission, _review):
    try:
        return request_page(page, status)
    except WORKFLOW_ERRORS as exc:
        return [], 0, notice(str(exc), "warning")
    except DB_FAILURES as exc:
        return [], 0, notice(database_error(exc), "danger")


@dash_app.callback(
    Output("admin-queue", "data"), Output("admin-queue", "page_count"),
    Output("admin-queue-message", "children"), Output("admin-queue", "selected_row_ids"),
    Input("admin-queue", "page_current"), Input("admin-request-status", "value"),
    Input("refresh-admin", "n_clicks"), Input("review-revision", "data"), Input("master-revision", "data"),
)
def load_admin_requests(page, status, _refresh, _review, _submission):
    if not identity.missing_settings() and not identity.is_admin():
        return [], 0, None, []
    try:
        rows, pages, message = request_page(page, status, admin=True)
        return rows, pages, message, []
    except WORKFLOW_ERRORS as exc:
        return [], 0, notice(str(exc), "warning"), []
    except DB_FAILURES as exc:
        return [], 0, notice(database_error(exc), "danger"), []


@dash_app.callback(
    Output("my-requests", "page_current"),
    Input("my-request-status", "value"), Input("master-revision", "data"),
)
def reset_my_requests_page(_status, _revision):
    return 0


@dash_app.callback(
    Output("admin-queue", "page_current"),
    Input("admin-request-status", "value"), Input("review-revision", "data"),
)
def reset_admin_requests_page(_status, _revision):
    return 0


@dash_app.callback(
    Output("selected-request-details", "children"),
    Input("admin-queue", "selected_row_ids"), Input("admin-queue", "data"),
)
def selected_request_details(selected, rows):
    row = next((row for row in rows if row["request_id"] in (selected or [])), None)
    if not row:
        return html.P("Select a tag to see its complete description and remarks.", className="muted small")
    return [
        html.Strong(row["tag_name"]),
        html.P("Description: " + (row.get("description") or "(none)")),
        html.P("Remarks: " + (row.get("remarks") or "(none)")),
        html.P("Submitted by: " + (row.get("submitted_by") or "(unknown)")),
    ]


@dash_app.callback(
    Output("admin-review-message", "children"), Output("review-revision", "data"), Output("review-reason", "value"),
    Input("approve-tag", "n_clicks"), Input("reject-tag", "n_clicks"),
    State("admin-queue", "selected_row_ids"), State("review-reason", "value"), State("review-revision", "data"),
    prevent_initial_call=True,
    running=[
        (Output("admin-queue", "row_selectable"), False, "single"),
    ],
)
def review_request(_approve, _reject, selected, reason, revision):
    try:
        token = identity.admin_token()
        if not selected or len(selected) != 1:
            raise tag_store.ValidationError("Select exactly one tag request to review.")
        decision = "Approved" if ctx.triggered_id == "approve-tag" else "Rejected"
        tag_store.review_tag(token, selected[0], decision, reason)
        message = "Tag approved and registered in the master." if decision == "Approved" else "Tag rejected. The requester can see your reason."
        return notice(message, "success"), revision + 1, ""
    except WORKFLOW_ERRORS as exc:
        return notice(str(exc), "warning"), no_update, no_update
    except DB_FAILURES as exc:
        return notice(database_error(exc), "danger"), no_update, no_update


@dash_app.callback(
    Output("admin-choices", "data"), Output("admin-choices-message", "children"),
    Input("choice-revision", "data"), Input("refresh-admin", "n_clicks"),
)
def load_admin_choices(_revision, _refresh):
    if not identity.missing_settings() and not identity.is_admin():
        return [], None
    try:
        choices = SAMPLE_CHOICES if identity.missing_settings() else tag_store.read_choices(identity.admin_token(), include_inactive=True)
        return [
            {**row, "id": row["choice_type"] + ":" + row["choice_value"]} for row in choices
        ], None
    except WORKFLOW_ERRORS as exc:
        return [], notice(str(exc), "warning")
    except DB_FAILURES as exc:
        return [], notice(database_error(exc), "danger")


@dash_app.callback(
    Output("choice-kind", "value"), Output("choice-value", "value"), Output("choice-active", "value"),
    Input("admin-choices", "selected_row_ids"), State("admin-choices", "data"),
    prevent_initial_call=True,
)
def choose_existing_choice(selected, rows):
    row = next((row for row in rows if row["id"] in (selected or [])), None)
    if not row:
        return no_update, no_update, no_update
    return row["choice_type"], row["choice_value"], ["active"] if row["is_active"] else []


@dash_app.callback(
    Output("choice-save-message", "children"), Output("choice-revision", "data"),
    Input("save-choice", "n_clicks"),
    State("choice-kind", "value"), State("choice-value", "value"),
    State("choice-active", "value"), State("choice-revision", "data"),
    prevent_initial_call=True,
)
def save_fixed_choice(_clicks, kind, value, active, revision):
    try:
        token = identity.admin_token()
        tag_store.save_choice(token, kind, value, "active" in (active or []))
        return notice("Choice saved. User dropdowns have been refreshed.", "success"), revision + 1
    except WORKFLOW_ERRORS as exc:
        return notice(str(exc), "warning"), no_update
    except DB_FAILURES as exc:
        return notice(database_error(exc), "danger"), no_update


security.init_app(server, extra_script_sources=dash_app.csp_hashes())

if __name__ == "__main__":
    dash_app.run(host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")), debug=False)
