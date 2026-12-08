import json
import os
import unittest
from unittest.mock import patch

import pyodbc

import identity
import tag_store


class BatchTests(unittest.TestCase):
    def test_normalization_and_comp_event_null_basis(self):
        pipeline, server, basis, rows = tag_store.validate_batch(
            " COMP_EVENT ", " pi01 ", "TimeWeighted",
            [{"tag_name": " TAG.PV ", "unit": " ppm ", "description": "Value"}, {}],
        )
        self.assertEqual((pipeline, server, basis), ("COMP_EVENT", "pi01", None))
        self.assertEqual(rows, [{
            "tag_name": "TAG.PV", "unit": "ppm", "description": "Value", "remarks": None,
        }])

    def test_invalid_batches(self):
        cases = [
            ([{}], "at least one"),
            ([{"unit": "ppm"}], "tag name is required"),
            ([{"tag_name": "TAG"}, {"tag_name": " tag "}], "duplicate tag"),
            ([{"tag_name": "tag"}] * 501, "between 1 and 500"),
            ([{"tag_name": 123}], "must be text"),
        ]
        cases.extend(([{"tag_name": f"tag{char}bad"}], "cannot contain") for char in "'\";,")
        for rows, message in cases:
            with self.subTest(message=message, rows=rows[:2]):
                with self.assertRaisesRegex(tag_store.ValidationError, message):
                    tag_store.validate_batch("AVG_DAILY", "pi01", "TimeWeighted", rows)
        with self.assertRaisesRegex(tag_store.ValidationError, "Choose both"):
            tag_store.validate_batch("", "pi01", "TimeWeighted", [{"tag_name": "T"}])
        with self.assertRaisesRegex(tag_store.ValidationError, "Choose a calculation basis"):
            tag_store.validate_batch("AVG_DAILY", "pi01", None, [{"tag_name": "T"}])


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.connection = patch("tag_store.connection")
        self.conn = self.connection.start().return_value.__enter__.return_value
        self.addCleanup(self.connection.stop)
        self.cursor = self.conn.cursor.return_value
        self.cursor.execute.return_value = self.cursor
        self.cursor.description = [("batch_id",), ("submitted",)]
        self.cursor.fetchall.return_value = [("test-batch", 2)]

    def test_submission_queues_parameterized_json_without_inserting_master(self):
        result = tag_store.submit_tags(
            "token", "COMP_EVENT", "pi01", "TimeWeighted",
            [{"tag_name": "T1", "description": "Operator's note; retained"},
             {"tag_name": "T2"}],
        )
        self.assertEqual(result, {"batch_id": "test-batch", "submitted": 2})
        self.conn.commit.assert_called_once()
        self.conn.rollback.assert_not_called()
        query = self.cursor.execute.call_args.args
        self.assertEqual(query[0], "EXEC [datafactory].[pi_tag_submit] ?, ?, ?, ?")
        self.assertIsNone(query[3])
        self.assertEqual(json.loads(query[4])[0]["description"], "Operator's note; retained")

    def test_disallowed_choice_rolls_back_and_exposes_business_error(self):
        self.cursor.execute.side_effect = pyodbc.ProgrammingError(
            "42000", "[SQL Server]PI_REGISTRY: Select active choices supplied by an administrator. (50001)",
        )
        with self.assertRaisesRegex(tag_store.ValidationError, "^Select active choices supplied by an administrator.$"):
            tag_store.submit_tags(
                "token", "UNAPPROVED", "pi01", "TimeWeighted",
                [{"tag_name": "T1"}, {"tag_name": "T2"}],
            )
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()

    def test_sql_failure_rolls_back(self):
        self.cursor.execute.side_effect = pyodbc.DataError("22001", "Value too long")
        with self.assertRaises(pyodbc.DataError):
            tag_store.submit_tags(
                "token", "AVG_DAILY", "pi01", "TimeWeighted",
                [{"tag_name": "T1"}],
            )
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()

    def test_search_and_sort_are_not_sql_injection(self):
        self.cursor.fetchone.return_value = [0]
        self.cursor.fetchall.return_value = []
        tag_store.read_master(
            "token", 0, 25, "'; DROP TABLE x;",
            [{"column_id": "tag_name", "direction": "desc"},
             {"column_id": "tag_name]; DROP TABLE x", "direction": "asc"}],
        )
        query = self.cursor.execute.call_args.args
        self.assertNotIn("DROP TABLE", query[0])
        self.assertIn("ORDER BY [tag_name] desc, [pipeline_id], [pi_server] OFFSET", query[0])
        self.assertEqual(query[1:5], ("'; DROP TABLE x;",) * 4)
        self.assertEqual(query[-2:], (0, 25))

    def test_approval_is_one_transactional_procedure_and_repeated_review_is_error(self):
        request_id = "00000000-0000-0000-0000-000000000001"
        tag_store.review_tag("token", request_id, "Approved", "Checked")
        self.assertEqual(
            self.cursor.execute.call_args.args,
            ("EXEC [datafactory].[pi_tag_review] ?, ?, ?", request_id, "Approved", "Checked"),
        )
        self.conn.commit.assert_called_once()
        self.conn.reset_mock()
        self.cursor.execute.side_effect = pyodbc.ProgrammingError(
            "42000", "PI_REGISTRY: This request is missing or already reviewed. (50001)",
        )
        with self.assertRaisesRegex(tag_store.ValidationError, "already reviewed"):
            tag_store.review_tag("token", request_id, "Approved", "")
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()

    def test_rejection_requires_reason_before_database_access(self):
        with self.assertRaisesRegex(tag_store.ValidationError, "rejection reason"):
            tag_store.review_tag("token", "00000000-0000-0000-0000-000000000001", "Rejected", " ")
        self.cursor.execute.assert_not_called()

    def test_empty_request_page_preserves_total_count(self):
        self.cursor.description = [(key,) for key in ["total_count"] + tag_store.REQUEST_COLUMNS]
        self.cursor.fetchall.return_value = [(30,) + (None,) * len(tag_store.REQUEST_COLUMNS)]
        rows, total = tag_store.read_requests("token", 2, "Pending")
        self.assertEqual((rows, total), ([], 30))
        self.assertEqual(self.cursor.execute.call_args.args[1:], (False, "Pending", 50, 25))


class AppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(os.environ, {key: "" for key in identity.REQUIRED_SETTINGS})
        cls.environment.start()
        import app
        cls.app_module = app
        cls.server = app.server
        cls.server.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()
        cls.server.extensions["pi_tag_session_directory"].cleanup()

    def setUp(self):
        self.client = self.server.test_client()

    def callback_request(self, output_fragment, inputs, states, trigger):
        callback_map = self.app_module.dash_app.callback_map
        key = next(key for key in callback_map if output_fragment in key)
        outputs = callback_map[key]["output"]
        def output_spec(output):
            return {"id": output.component_id, "property": output.component_property}
        return self.client.post("/_dash-update-component", json={
            "output": key,
            "outputs": [output_spec(output) for output in outputs] if isinstance(outputs, list) else output_spec(outputs),
            "inputs": inputs,
            "state": [{"id": name, "property": prop, "value": value} for name, prop, value in states],
            "changedPropIds": [trigger],
        })

    def batch_request(self, trigger, pipeline="AVG_DAILY"):
        inputs = [
            {"id": name, "property": "n_clicks", "value": int(name == trigger)}
            for name in ("add-rows", "clear-grid", "validate-tags", "submit-tags")
        ]
        states = [
            ("tag-grid", "data", [{"tag_name": "T1"}]),
            ("pipeline", "value", pipeline), ("pi-server", "value", "demo-pi"),
            ("calc-basis", "value", "TimeWeighted"), ("master-revision", "data", 0),
        ]
        return self.callback_request("tag-grid.data", inputs, states, trigger + ".n_clicks")

    def review_request(self, trigger="approve-tag", reason=""):
        return self.callback_request(
            "admin-review-message.children",
            [{"id": name, "property": "n_clicks", "value": int(name == trigger)} for name in ("approve-tag", "reject-tag")],
            [
                ("admin-queue", "selected_row_ids", ["00000000-0000-0000-0000-000000000001"]),
                ("review-reason", "value", reason), ("review-revision", "data", 0),
            ],
            trigger + ".n_clicks",
        )

    def test_preview_layout_and_validation_without_database(self):
        with patch("tag_store.connection") as connection:
            response = self.client.get("/_dash-layout")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Preview - sample data only", response.get_data(as_text=True))
            self.assertNotIn("+ New value", response.get_data(as_text=True))
            self.assertNotIn("new-pipeline", response.get_data(as_text=True))
            response = self.batch_request("validate-tags")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Nothing saved", response.get_data(as_text=True))
            connection.assert_not_called()

    def test_forged_submission_in_preview_is_rejected(self):
        with patch("tag_store.submit_tags") as submit:
            response = self.batch_request("submit-tags")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Sign in with Microsoft", response.get_data(as_text=True))
            submit.assert_not_called()

    def test_submission_stays_pending_and_clears_grid(self):
        with self.client.session_transaction() as browser_session:
            browser_session["user"] = "test-registrar"
        with (
            patch("identity.access_token", return_value="token"),
            patch("tag_store.submit_tags", return_value={"submitted": 1, "batch_id": "test-batch"}) as submit,
        ):
            response = self.batch_request("submit-tags")
        self.assertEqual(response.status_code, 200)
        payload = response.json["response"]
        self.assertEqual(payload["master-revision"]["data"], 1)
        self.assertEqual(payload["tag-grid"]["data"], self.app_module.blank_rows())
        self.assertEqual(submit.call_args.args[1], "AVG_DAILY")
        self.assertIn("Nothing has been added to the master", response.get_data(as_text=True))

    def test_validation_rejects_forged_dropdown_value(self):
        response = self.batch_request("validate-tags", pipeline="UNAPPROVED")
        self.assertIn("Select active choices supplied by an administrator", response.get_data(as_text=True))

    def test_non_admin_cannot_forge_review_or_save_choices(self):
        with self.client.session_transaction() as browser_session:
            browser_session["user"] = "regular-user"
            browser_session["roles"] = []
        with patch("identity.access_token") as token, patch("tag_store.review_tag") as review, patch("tag_store.save_choice") as save:
            response = self.review_request()
            self.assertIn("Administrator access is required", response.get_data(as_text=True))
            response = self.callback_request(
                "choice-save-message.children",
                [{"id": "save-choice", "property": "n_clicks", "value": 1}],
                [("choice-kind", "value", "pipeline"), ("choice-value", "value", "BAD"),
                 ("choice-active", "value", ["active"]), ("choice-revision", "data", 0)],
                "save-choice.n_clicks",
            )
            self.assertIn("Administrator access is required", response.get_data(as_text=True))
            token.assert_not_called()
            review.assert_not_called()
            save.assert_not_called()

    def test_admin_can_approve_one_tag_and_refresh_master(self):
        with self.client.session_transaction() as browser_session:
            browser_session["user"] = "admin-user"
            browser_session["roles"] = [identity.ADMIN_ROLE]
        with patch("identity.access_token", return_value="token"), patch("tag_store.review_tag") as review:
            response = self.review_request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["response"]["review-revision"]["data"], 1)
        review.assert_called_once_with("token", "00000000-0000-0000-0000-000000000001", "Approved", "")

    def test_admin_rejection_without_reason_does_not_save(self):
        with self.client.session_transaction() as browser_session:
            browser_session["user"] = "admin-user"
            browser_session["roles"] = [identity.ADMIN_ROLE]
        with patch("identity.access_token", return_value="token"), patch("tag_store._procedure") as procedure:
            response = self.review_request("reject-tag", " ")
        self.assertIn("rejection reason is required", response.get_data(as_text=True))
        procedure.assert_not_called()

    def test_non_admin_cannot_load_admin_queue_or_show_panel(self):
        with self.client.session_transaction() as browser_session:
            browser_session["user"] = "regular-user"
        with patch("identity.missing_settings", return_value=[]), patch("tag_store.read_requests") as read:
            with self.server.test_request_context():
                from flask import session
                session["user"] = "regular-user"
                rows, _, _, _ = self.app_module.load_admin_requests(0, "Pending", 0, 0, 0)
                self.assertEqual(rows, [])
                self.assertEqual(self.app_module.show_panel("admin")[-1], {"display": "none"})
            read.assert_not_called()

    def test_missing_auth_configuration_and_callback_state(self):
        self.assertEqual(self.client.get("/auth/login").status_code, 503)
        self.client.get("/auth/callback?state=invalid")
        with self.client.session_transaction() as browser_session:
            self.assertNotIn("user", browser_session)
            self.assertIn("missing or expired", browser_session["auth_error"])

    def test_admin_role_comes_from_verified_claims_not_callback_parameters(self):
        for roles in ([], [identity.ADMIN_ROLE]):
            with self.subTest(roles=roles):
                with self.client.session_transaction() as browser_session:
                    browser_session["auth_flow"] = {"state": "expected"}
                with patch("identity.missing_settings", return_value=[]), patch("identity._client") as client:
                    client.return_value.acquire_token_by_auth_code_flow.return_value = {
                        "access_token": "test-token",
                        "id_token_claims": {"preferred_username": "test-user", "roles": roles},
                    }
                    self.client.get("/auth/callback?state=expected&roles=PI.TagAdmin")
                with self.client.session_transaction() as browser_session:
                    self.assertEqual(browser_session["roles"], roles)

    def test_cross_origin_write_is_rejected(self):
        response = self.client.post("/auth/logout", headers={"Origin": "https://untrusted.invalid"})
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
