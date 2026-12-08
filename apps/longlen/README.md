# PI Tag Registry

A Dash app for submitting PI tags, reviewing individual requests, and browsing
`CHEMTRNDB.datafactory.CHEMBI_MST_pi_tag_master`. Only approved tags enter the master.
The existing Databricks entrypoint remains `python app.py`.

## Try it now

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -r apps/longlen/requirements.txt
.venv/bin/python apps/longlen/app.py
```

Open <http://localhost:8000>. Without Microsoft configuration the app explicitly
shows **Preview - sample data only**. You can edit/paste tags and validate input.
Submission and admin actions are disabled; no database connections are made.
The master, requests and admin tabs contain synthetic examples, not live data.
There is no preview role switch or way to grant yourself live admin access.

## Connect Microsoft Entra ID and Azure SQL

1. Register a single-tenant **web** application in Entra ID. Add Azure SQL
   Database's delegated `user_impersonation` permission and obtain any required
   administrator consent. Create a client secret.
2. Set these server environment variables. Locally, copy
   [.env.example](.env.example) to `.env` in this directory. For Databricks,
   configure environment variables in [app.yaml](app.yaml); use Databricks
   secret resources with `valueFrom` for the client secret and session key.
   Never commit their values.

   | Variable | Value |
   | --- | --- |
   | `AZURE_TENANT_ID` | Organization's tenant ID |
   | `AZURE_CLIENT_ID` | Registered application's client ID |
   | `AZURE_CLIENT_SECRET` | Client secret, from a secret resource |
   | `AZURE_REDIRECT_URI` | `https://<deployed-app-host>/auth/callback` |
   | `FLASK_SECRET_KEY` | Random session signing key, from a secret resource |
   | `SQL_SERVER` | Defaults to `azchemedpsrv81.database.windows.net` |
   | `SQL_DATABASE` | Defaults to `CHEMTRNDB` |
   | `SQL_ODBC_DRIVER` | Defaults to `ODBC Driver 18 for SQL Server` |

   For local sign-in register and use
   `http://localhost:8000/auth/callback`. Generate a session key with
   `python3 -c "import secrets; print(secrets.token_hex(32))"`.
   All five authentication settings must be present to leave preview mode.

3. Ensure **Microsoft ODBC Driver 18 for SQL Server** and its ODBC runtime are
   installed in the hosting environment. The `pyodbc` Python package alone does
   not install the Microsoft driver. Confirm Databricks egress can reach Azure
   SQL and satisfies its firewall/private-network and connection-policy rules.
4. A database owner must review and run [setup_workflow.sql](setup_workflow.sql)
   in **CHEMTRNDB**. The app never applies DDL automatically. The script creates:

   - `datafactory.PI_TagChoice`: admin-managed active/inactive fixed choices.
   - `datafactory.PI_TagRequest`: one persistent record per submitted tag.
   - Stored procedures for choices, submission, request listing and review.
   - `pi_tag_submitter` and `pi_tag_admin` database roles.

   Initial choices are seeded once from existing pipeline, PI server and
   calculation-basis values in the master. Rerunning the script updates the
   procedures without resetting requests or admin-managed choices. It does not
   alter the master table schema or register any tags.

5. Create dedicated Entra groups for this app. An Entra administrator/database
   owner must provision them in **CHEMTRNDB** and assign database roles:

   ```sql
   CREATE USER [PI Tag Requesters] FROM EXTERNAL PROVIDER;
   ALTER ROLE [pi_tag_submitter] ADD MEMBER [PI Tag Requesters];

   CREATE USER [PI Tag Administrators] FROM EXTERNAL PROVIDER;
   ALTER ROLE [pi_tag_admin] ADD MEMBER [PI Tag Administrators];
   ```

   Skip `CREATE USER` if the principal already exists. Members of the admin
   database role can also submit requests and read the master.

   **Permission change from direct registration:** do not grant users direct
   INSERT access to the master. The script denies direct writes to the master
   and direct access to workflow tables for these app roles, including access
   inherited through `db_datareader` or `db_datawriter`. Use dedicated groups
   so these restrictions do not unexpectedly affect other applications.
   Same-owner stored procedures perform the permitted operations through SQL
   ownership chaining. Ensure these procedures and tables share the same owner.
   Database owners retain their inherent administrative powers.

6. In the Entra web app registration, define an app role with **value**
   `PI.TagAdmin` and allowed member type **Users/Groups**. Assign authorized
   admins through the Enterprise application's **Users and groups** page.
   Sign out and sign in after changing assignments.

   Admins require **both** the verified Entra app role (for the admin interface)
   and membership in the SQL `pi_tag_admin` role (for database operations).
   Neither a hidden tab, a browser-provided role nor a user-supplied email grants
   approval access. Role claims are retained for the session; database role
   checks are performed on every privileged procedure call.

This app does not use a SQL password or `chemexternal`. Databricks login does
not itself supply an Azure SQL token.

Microsoft login uses an authorization-code flow with state/nonce validation.
Tokens and the MSAL cache stay in server-side, private temporary session files,
not browser storage or Dash stores. Sessions expire after eight hours.
The included session backend is for a **single app instance**: restarts require
sign-in again. Use a shared server-side session backend before scaling to
multiple replicas.

## User workflow

- **Submit tags:** choose an admin-provided pipeline, PI server and calculation
  basis. Users cannot add dropdown values. `COMP_EVENT` saves a NULL basis.
  Active choices are loaded from `PI_TagChoice`, not inferred from the master
  on each request. Use **Refresh choices** to pick up other admins' changes.
- Paste Excel cells into the editable grid in this column order:
  `tag_name`, `unit`, `description`, `remarks`. Use **Add 5 rows** as needed.
  Entirely empty rows are ignored; partially filled rows require a tag name.
- **Validate batch** checks input and current allowed choices without saving.
  Quotes, semicolons and commas are rejected in tag names, as are
  case-insensitive duplicates within a batch.
- **Submit for approval** requires Microsoft sign-in. All submitted tags are
  queued as `Pending` in one transaction, with a shared batch ID. SQL validates
  active choices again, including requests made outside the UI. Existing master
  tags and tags with pending requests for the same pipeline/server are rejected.
  No master rows are inserted at submission.
- **My requests:** view your own tags with `Pending`, `Approved` or `Rejected`
  status, reviewer, review time and review reason. Refresh for the latest
  decisions. Ownership is determined by SQL `ORIGINAL_LOGIN()`, never a
  browser-supplied identity. Rejected tags can be corrected and resubmitted.
- **Current master** queries Azure SQL with server-side search, sorting and
  pagination (25 records per page). Pending/rejected requests never appear here.
  Refresh explicitly to pick up approvals from other users' sessions.
- SSIS picks up new tags on its next pipeline run; this app does not start SSIS.

## Administrator workflow

- **Administration / Review tag requests:** filter the queue by status and
  select one tag. Its full description and remarks appear below the table.
- **Approve selected tag** inserts exactly that tag into the master and marks
  its request approved in the **same transaction**. Other tags in its batch
  remain pending. A SQL failure leaves both the master and request unchanged.
  A row lock prevents two reviewers from approving the same request twice.
- **Reject selected tag** requires a reason and does not insert a master row.
  Previously reviewed requests cannot be reviewed again.
- **Manage fixed choices:** add a value, or select an existing row and save it
  active/inactive. Choices are not deleted, preserving historical requests.
  Inactive choices cannot be submitted or approved; pending requests using them
  must be rejected or the choice reactivated. Admins must ensure calculation
  bases and pipeline/server values are supported by the downstream pipelines.
- On approval, `is_active` is true, `updated_at` is `SYSUTCDATETIME()`, and
  `updated_by` is the approving admin's SQL `ORIGINAL_LOGIN()`. Requester and
  reviewer identities/timestamps remain in the request audit record.
  `retrieval_mode` and `no_data_value` are omitted so database defaults apply.

The supplied sample establishes column names but not SQL types or defaults.
Before production use, confirm the actual table accepts the insert columns
above, the omitted columns have defaults or allow NULL, and `updated_by` can
hold the user identity. SQL enforces actual column lengths and constraints;
errors are shown rather than reported as success. A unique index on
`(pipeline_id, tag_name, pi_server)` is recommended as database-wide protection
against duplicates from other writers; the script does not add one automatically.
Request records support pipeline/server/basis/unit values up to 255 UTF-16 code
units and tag names up to 512; actual master column limits still apply at approval.

## Checks

```bash
.venv/bin/python -m unittest discover -s apps/longlen -p 'test_*.py' -v
```

Tests cover input validation, fixed-choice enforcement, server-side admin
authorization, submission/review callbacks, parameterized procedure calls,
error rollback and empty-page counts. Database calls are mocked: these checks
do not apply the setup script or verify live Entra/Azure SQL integration.
Before production rollout, run the script in a test database and verify
submission, per-tag approval/rejection, duplicate/race handling and permissions
with actual requester and administrator identities.
