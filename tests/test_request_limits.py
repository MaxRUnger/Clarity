"""Stage 2 request limits, cache headers, and log redaction."""

import gzip
import logging
import os
import unittest
import unittest.mock

from app import create_app
from app.models import Course, Homework
from app.helpers.archive_snapshot import check_snapshot_archive


def _messages(logger_name):
    records = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())
    logger = logging.getLogger(logger_name)
    previous = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    return logger, handler, records, previous


def _stop(logger, handler, previous):
    logger.removeHandler(handler)
    logger.setLevel(previous)


class TestRequestSize(unittest.TestCase):
    def test_api_body_over_the_limit_is_json_413(self):
        from config import Config
        self.assertEqual(Config.MAX_CONTENT_LENGTH, 20 * 1024 * 1024)
        app = create_app()
        app.config["TESTING"] = True
        app.config["MAX_CONTENT_LENGTH"] = 64
        client = app.test_client()
        response = client.post(
            "/api/login",
            data=b"{" + b"x" * 80,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 413)
        body = response.get_json()
        self.assertEqual(body["success"], False)
        self.assertEqual(body["error"], "Request is too large")

    def test_non_api_body_over_the_limit_is_plain_413(self):
        app = create_app()
        app.config["TESTING"] = True
        app.config["MAX_CONTENT_LENGTH"] = 64
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        response = client.post(
            "/class/c1/archive",
            data=b"confirm_name=" + b"x" * 80,
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(response.status_code, 413)
        self.assertIsNone(response.get_json())
        self.assertEqual(response.data, b"")


class TestGzipCap(unittest.TestCase):
    def test_archive_verification_rejects_a_small_patched_cap(self):
        blob = gzip.compress(b"y" * 300)
        with unittest.mock.patch("app.helpers.archive_snapshot.MAX_GZIP_BYTES", 40, create=True):
            try:
                check_snapshot_archive(blob, {})
            except Exception as exc:
                self.assertEqual(type(exc).__name__, "GzipTooLarge")
                return
        self.fail("oversized gzip was accepted")

    def test_restore_rejects_a_small_patched_cap_and_leaves_the_archive(self):
        from app.routes import archives as r
        blob = gzip.compress(b"z" * 400)
        archive_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        row = {
            "id": archive_id,
            "snapshot_path": "inst1/snap.json.gz",
            "storage_path": "inst1/file.zip",
            "restored_at": None,
            "instructor_id": "inst1",
        }
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        with unittest.mock.patch("app.helpers.archive_snapshot.MAX_GZIP_BYTES", 40, create=True), \
                unittest.mock.patch.object(r, "_owned_archive_row", return_value=row), \
                unittest.mock.patch("app.helpers.archive_storage.download_archive", return_value=blob), \
                unittest.mock.patch.object(r.supabase_admin, "rpc") as rpc, \
                unittest.mock.patch.object(r, "_remove_archive_object") as remove:
            response = client.post(
                f"/archived-classes/{archive_id}/restore",
                data={},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(
            response.get_json()["error"],
            "This archive is too large to restore. Nothing was changed.",
        )
        rpc.assert_not_called()
        remove.assert_not_called()


class TestHeavyRouteRateLimits(unittest.TestCase):
    def setUp(self):
        app = create_app()
        app.config["TESTING"] = True
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"

    def _exhausted(self, method, path):
        with unittest.mock.patch("app.helpers.rate_limit._rate_limit", return_value=False):
            if method == "GET":
                return self.client.get(path)
            return self.client.post(
                path, data={}, headers={"X-CSRF-Token": "test-csrf"}
            )

    def test_archive_create_returns_429(self):
        response = self._exhausted("POST", "/class/c1/archive")
        self.assertEqual(response.status_code, 429)
        self.assertIn("Rate limit", response.get_json()["error"])

    def test_archive_download_returns_429(self):
        response = self._exhausted(
            "GET",
            "/archived-classes/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/download",
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            response.get_json()["error"],
            "Rate limit exceeded. Please retry shortly.",
        )

    def test_export_returns_429(self):
        response = self._exhausted("GET", "/class/c1/export-archive")
        self.assertEqual(response.status_code, 429)
        self.assertIn("Rate limit", response.get_json()["error"])

    def test_restore_returns_429(self):
        response = self._exhausted(
            "POST",
            "/archived-classes/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/restore",
        )
        self.assertEqual(response.status_code, 429)
        self.assertIn("Rate limit", response.get_json()["error"])

    def test_revision_send_returns_429(self):
        response = self._exhausted("POST", "/api/class/c1/revision-reminders/send")
        self.assertEqual(response.status_code, 429)
        self.assertIn("Rate limit", response.get_json()["error"])

    def test_canvas_export_returns_429(self):
        response = self._exhausted(
            "GET", "/class/c1/assignments/a1/export-canvas-csv"
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            response.get_json()["error"],
            "Rate limit exceeded. Please retry shortly.",
        )


class TestCacheControl(unittest.TestCase):
    def _session_client(self):
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        return client

    def test_archive_download_and_csv_export_are_no_store(self):
        from app.routes import assignments as r
        from app.routes import archives as archive_routes
        client = self._session_client()
        archive_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        row = {
            "id": archive_id,
            "class_name": "Algebra",
            "storage_path": "inst1/file.zip",
        }
        logger, handler, records, previous = _messages("app.routes")
        try:
            with unittest.mock.patch.object(archive_routes, "_owned_archive_row", return_value=row), \
                    unittest.mock.patch(
                        "app.helpers.archive_storage.download_archive", return_value=b"PK"
                    ):
                download = client.get(f"/archived-classes/{archive_id}/download")
        finally:
            _stop(logger, handler, previous)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.headers.get("Cache-Control"), "no-store")
        download_log = "\n".join(records)
        self.assertIn("user_id=inst1", download_log)
        self.assertIn("archive_id=" + archive_id, download_log)
        self.assertNotIn("@", download_log)

        bundle = (
            {"name": "Quiz", "date_returned": "2026-01-02"},
            [{"id": "s1", "full_name": "Lee, Ana"}],
            [],
            {},
        )
        with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(r, "_gradesheet_export_bundle", return_value=bundle), \
                unittest.mock.patch.object(
                    Homework, "get_assignment_hw_snapshot_map", return_value={}
                ):
            exported = client.get("/class/c1/assignments/a1/export-csv")
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.headers.get("Cache-Control"), "no-store")

    def test_canvas_export_denials_match_the_gradesheet_export(self):
        from app.routes import assignments as r
        client = self._session_client()
        with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=False):
            sibling = client.get("/class/c1/assignments/a1/export-csv")
            canvas = client.get("/class/c1/assignments/a1/export-canvas-csv")
        self.assertEqual(sibling.status_code, 302)
        self.assertTrue(sibling.headers["Location"].endswith("/instructor/dashboard"))
        self.assertEqual(canvas.status_code, sibling.status_code)
        self.assertEqual(canvas.headers["Location"], sibling.headers["Location"])
        with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=False):
            sibling = client.get("/class/c1/assignments/a1/export-csv")
            canvas = client.get("/class/c1/assignments/a1/export-canvas-csv")
        self.assertEqual(sibling.status_code, 302)
        self.assertTrue(sibling.headers["Location"].endswith("/class/c1/reports"))
        self.assertEqual(canvas.status_code, sibling.status_code)
        self.assertEqual(canvas.headers["Location"], sibling.headers["Location"])

    def test_canvas_export_headers_points_and_logs(self):
        from app.routes import assignments as r
        client = self._session_client()
        bundle = (
            {"name": "Quiz 1"},
            [{"id": "stu-secret-99", "full_name": "Zed, Marker"}],
            [{"id": "lo-s1", "vendor_code": "S1"}],
            {},
        )
        grade_map = {
            ("stu-secret-99", "lo-s1"): {"top_score": "M", "counts_for_mastery": True},
        }
        logger, handler, records, previous = _messages("app.routes.assignments")
        lookup_logger, lookup_handler, lookup_records, lookup_previous = _messages(
            "app.helpers.gradesheet_lookup"
        )
        try:
            with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                    unittest.mock.patch.object(r, "_gradesheet_export_bundle", return_value=bundle), \
                    unittest.mock.patch.object(
                        r, "_canvas_grade_map_for_assignment", return_value=grade_map
                    ), \
                    unittest.mock.patch.object(
                        r, "_stored_canvas_letter_points",
                        return_value={"M": 9, "P": 2, "R": 4, "RQ": 3, "X": 1, "A": 1},
                    ), \
                    unittest.mock.patch.object(
                        r, "_report_sender_name", return_value="Last, Instructor"
                    ):
                exported = client.get("/class/c1/assignments/a1/export-canvas-csv")
        finally:
            _stop(logger, handler, previous)
            _stop(lookup_logger, lookup_handler, lookup_previous)
        self.assertEqual(exported.status_code, 200)
        self.assertIn("text/csv", exported.content_type)
        self.assertIn("utf-8", exported.content_type.lower())
        self.assertEqual(exported.headers.get("Cache-Control"), "no-store")
        self.assertIn(
            'filename="Quiz_1_canvas_report.csv"',
            exported.headers.get("Content-Disposition"),
        )
        body = exported.data
        self.assertNotEqual(body[:3], b"\xef\xbb\xbf")
        text = body.decode("utf-8")
        self.assertNotIn("\ufeff", text)
        self.assertIn(",M,9,", text)
        self.assertIn("Zed, Marker", text)
        log_text = "\n".join(records + lookup_records)
        self.assertNotIn("Zed, Marker", log_text)
        self.assertNotIn("stu-secret-99", log_text)
        self.assertNotIn(",M,9,", log_text)

    def test_canvas_lookup_failures_do_not_return_a_csv(self):
        from app.routes import assignments as r
        client = self._session_client()
        bundle = (
            {"name": "Quiz 1"},
            [{"id": "stu-secret-99", "full_name": "Zed, Marker"}],
            [{"id": "lo-s1", "vendor_code": "S1"}],
            {},
        )
        message = "The Canvas report could not be built. Please try again."

        def attempt(points_effect, grades_effect):
            logger, handler, records, previous = _messages("app.routes.assignments")
            lookup_logger, lookup_handler, lookup_records, lookup_previous = _messages(
                "app.helpers.gradesheet_lookup"
            )
            try:
                with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                        unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                        unittest.mock.patch.object(r, "_gradesheet_export_bundle", return_value=bundle), \
                        unittest.mock.patch.object(r, "_report_sender_name", return_value="Last, Instructor"), \
                        unittest.mock.patch(
                            "app.helpers.gradesheet_lookup.fetch_all_rows",
                            side_effect=grades_effect,
                        ), \
                        unittest.mock.patch(
                            "app.helpers.gradesheet_lookup.supabase_admin",
                            points_effect,
                        ):
                    response = client.get("/class/c1/assignments/a1/export-canvas-csv")
            finally:
                _stop(logger, handler, previous)
                _stop(lookup_logger, lookup_handler, lookup_previous)
            log_text = "\n".join(records + lookup_records)
            self.assertNotIn("Zed, Marker", log_text)
            self.assertNotIn("stu-secret-99", log_text)
            return response, log_text

        def points_admin(data=None, error=None):
            admin = unittest.mock.MagicMock()
            execute = admin.table.return_value.select.return_value.eq.return_value.limit.return_value.execute
            if error is not None:
                execute.side_effect = error
            else:
                execute.return_value = unittest.mock.MagicMock(data=data)
            return admin

        def assert_failure(response):
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.headers["Location"].endswith("/class/c1/reports"))
            self.assertNotIn(b"Student Id", response.data)
            with client.session_transaction() as sess:
                flashes = [item[1] for item in sess.get("_flashes", [])]
                sess["_flashes"] = []
            self.assertIn(message, flashes)

        raised = RuntimeError("Zed, Marker stu-secret-99")
        failed, _log = attempt(
            points_admin(data=[{"canvas_letter_points": {"M": 9, "P": 2, "R": 4, "RQ": 3, "X": 1, "A": 0}}]),
            raised,
        )
        assert_failure(failed)
        points_failed, _log = attempt(points_admin(error=raised), lambda *_args, **_kwargs: [])
        assert_failure(points_failed)
        missing, _log = attempt(points_admin(data=[]), lambda *_args, **_kwargs: [])
        assert_failure(missing)

    def test_canvas_export_allows_no_grades_and_default_points(self):
        from app.routes import assignments as r
        client = self._session_client()
        bundle = (
            {"name": "Quiz 1"},
            [{"id": "stu-1", "full_name": "Doe, Jane"}],
            [{"id": "lo-s1", "vendor_code": "S1"}],
            {},
        )

        def points_admin(value):
            admin = unittest.mock.MagicMock()
            admin.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = (
                unittest.mock.MagicMock(data=[{"canvas_letter_points": value}])
            )
            return admin

        def export(points_value, grade_rows):
            with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                    unittest.mock.patch.object(r, "_gradesheet_export_bundle", return_value=bundle), \
                    unittest.mock.patch.object(r, "_report_sender_name", return_value="Last, Instructor"), \
                    unittest.mock.patch(
                        "app.helpers.gradesheet_lookup.fetch_all_rows",
                        return_value=grade_rows,
                    ), \
                    unittest.mock.patch(
                        "app.helpers.gradesheet_lookup.supabase_admin",
                        points_admin(points_value),
                    ):
                return client.get("/class/c1/assignments/a1/export-canvas-csv")

        empty = export({"M": 9, "P": 2, "R": 4, "RQ": 3, "X": 1, "A": 0}, [])
        self.assertEqual(empty.status_code, 200)
        self.assertIn(b"No details", empty.data)
        grade = [{
            "id": "g1",
            "student_id": "stu-1",
            "learning_objective_id": "lo-s1",
            "top_score": "M",
            "counts_for_mastery": True,
        }]
        for stored in (None, {"M": "nope"}):
            response = export(stored, grade)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b",M,5,", response.data)

    def _get_with_real_bundle(self, path, hw_calls, canvas=None):
        from contextlib import ExitStack
        from app.routes import assignments as r
        client = self._session_client()
        query = unittest.mock.MagicMock()
        query.select.return_value = query
        query.eq.return_value = query
        query.limit.return_value = query
        query.execute.return_value = unittest.mock.MagicMock(
            data=[{"id": "a1", "name": "Quiz 1", "date_returned": "2026-08-20"}]
        )
        admin = unittest.mock.MagicMock()
        admin.table.return_value = query
        students = [{"id": "stu-1", "full_name": "Doe, Jane"}]
        objectives = [{"id": "lo-s1", "vendor_code": "S1"}]

        def hw_scores(class_id, assignment_id):
            hw_calls.append((class_id, assignment_id))
            return {"stu-1": 80}

        stack = ExitStack()
        stack.enter_context(unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True))
        stack.enter_context(unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True))
        stack.enter_context(unittest.mock.patch("app.helpers.class_data.supabase_admin", admin))
        stack.enter_context(unittest.mock.patch.object(
            Course, "get_full_class_data", return_value={"name": "C"}
        ))
        stack.enter_context(unittest.mock.patch(
            "app.helpers.class_data._process_enrollments",
            return_value=(students, [], {}),
        ))
        stack.enter_context(unittest.mock.patch.object(
            Course, "get_learning_objectives", return_value=objectives
        ))
        stack.enter_context(unittest.mock.patch.object(
            Course, "get_assignment_lo_ids", return_value=["lo-s1"]
        ))
        stack.enter_context(unittest.mock.patch.object(
            Homework, "get_hw_scores_map_for_assignment", side_effect=hw_scores
        ))
        stack.enter_context(unittest.mock.patch.object(
            Homework, "get_assignment_hw_snapshot_map", return_value={}
        ))
        stack.enter_context(unittest.mock.patch.object(
            r, "_gradesheet_letter_map_for_assignment", return_value={}
        ))
        if canvas is not None:
            stack.enter_context(unittest.mock.patch.object(
                r, "_stored_canvas_letter_points", return_value=canvas["points"]
            ))
            stack.enter_context(unittest.mock.patch.object(
                r, "_canvas_grade_map_for_assignment", return_value=canvas["grade_map"]
            ))
            stack.enter_context(unittest.mock.patch.object(
                r, "_report_sender_name", return_value="Last, Instructor"
            ))
        with stack:
            return client.get(path)

    def test_gradesheet_export_still_loads_homework(self):
        calls = []
        response = self._get_with_real_bundle(
            "/class/c1/assignments/a1/export-csv", calls
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [("c1", "a1")])
        self.assertIn(b"80", response.data)

    def test_canvas_export_does_not_load_homework(self):
        calls = []
        response = self._get_with_real_bundle(
            "/class/c1/assignments/a1/export-canvas-csv",
            calls,
            canvas={
                "points": {"M": 9, "P": 2, "R": 4, "RQ": 3, "X": 1, "A": 0},
                "grade_map": {
                    ("stu-1", "lo-s1"): {"top_score": "M", "counts_for_mastery": True},
                },
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [])

    def test_canvas_csv_bytes_match_the_builder(self):
        from app.helpers.gradesheet_csv import _build_canvas_report_csv_text
        students = [{"id": "stu-1", "full_name": "Doe, Jane"}]
        objectives = [{"id": "lo-s1", "vendor_code": "S1"}]
        grade_map = {
            ("stu-1", "lo-s1"): {"top_score": "M", "counts_for_mastery": True},
        }
        points = {"M": 9, "P": 2, "R": 4, "RQ": 3, "X": 1, "A": 0}
        response = self._get_with_real_bundle(
            "/class/c1/assignments/a1/export-canvas-csv",
            [],
            canvas={"points": points, "grade_map": grade_map},
        )
        expected = _build_canvas_report_csv_text(
            students, objectives, grade_map, points, "Last, Instructor"
        ).encode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, expected)

    def test_static_file_is_not_no_store(self):
        client = self._session_client()
        response = client.get("/static/js/ui_helpers.js")
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers.get("Cache-Control"), "no-store")


class TestArchiveZipLimit(unittest.TestCase):
    def test_export_uses_the_shared_byte_limit(self):
        from app.routes import archives as r
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
        manifest = {"class_name": "Algebra"}
        with unittest.mock.patch(
            "app.helpers.class_archive.MAX_ARCHIVE_ZIP_BYTES", 8, create=True
        ), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch(
                    "app.helpers.archive_export.build_class_archive_zip",
                    return_value=(b"0123456789", manifest),
                ):
            response = client.get("/class/c1/export-archive")
        self.assertEqual(response.status_code, 413)
        self.assertIn("50 MB", response.get_json()["error"])
        self.assertNotEqual(response.data, b"0123456789")


class TestSensitiveLogs(unittest.TestCase):
    def test_provider_failure_log_has_no_address_or_body(self):
        from app.helpers.report_email import _send_via_resend
        resp = unittest.mock.MagicMock()
        resp.status_code = 400
        resp.text = "rejected student@school.edu BODYTEXT"
        resp.json.return_value = {"message": "student@school.edu"}
        route_logger, route_handler, route_records, route_previous = _messages("app.routes")
        mail_logger, mail_handler, mail_records, mail_previous = _messages("app.helpers.report_email")
        try:
            with unittest.mock.patch.dict(
                os.environ,
                {"RESEND_API_KEY": "k", "REPORTS_FROM_EMAIL": "reports@school.edu"},
            ), unittest.mock.patch("app.helpers.report_email.requests.post", return_value=resp):
                ok, _err = _send_via_resend(
                    "student@school.edu",
                    "Subject",
                    "Hello",
                    sender_name="Ada",
                )
        finally:
            _stop(route_logger, route_handler, route_previous)
            _stop(mail_logger, mail_handler, mail_previous)
        self.assertFalse(ok)
        text = "\n".join(route_records + mail_records)
        self.assertNotIn("@", text)
        self.assertNotIn("BODYTEXT", text)

    def test_create_assignment_does_not_log_the_payload(self):
        from app.routes import assignments as r
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        route_logger, route_handler, route_records, route_previous = _messages("app.routes")
        api_logger, api_handler, api_records, api_previous = _messages("app.helpers.api_input")
        try:
            with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True):
                client.post(
                    "/class/c1/create_assignment",
                    json={"name": "PAYLOADMARKER", "homework_group": "hw"},
                    headers={"X-CSRF-Token": "test-csrf"},
                )
        finally:
            _stop(route_logger, route_handler, route_previous)
            _stop(api_logger, api_handler, api_previous)
        records = route_records + api_records
        self.assertFalse(any("PAYLOADMARKER" in message for message in records))

    def test_grade_save_log_names_the_actor_and_class(self):
        from app.routes import grading as r
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
            sess["role"] = "instructor"
        query = unittest.mock.MagicMock()
        query.upsert.return_value = query
        admin = unittest.mock.MagicMock()
        admin.table.return_value = query
        logger, handler, records, previous = _messages("app.routes")
        try:
            with unittest.mock.patch.object(r, "supabase_admin", admin), \
                    unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                    unittest.mock.patch.object(r, "_class_auto_convert_m_enabled", return_value=False), \
                    unittest.mock.patch.object(
                        r, "_enrolled_student_ids_for_class", return_value={"stu-1"}
                    ), \
                    unittest.mock.patch.object(
                        Course, "get_assignment_lo_ids", return_value=["lo-1"]
                    ), \
                    unittest.mock.patch.object(
                        Homework, "get_hw_scores_map_for_assignment", return_value={"stu-1": 80}
                    ):
                response = client.post(
                    "/api/class/c1/save-grades",
                    json={"assignment_id": "asg-1", "grades": {"stu-1|lo-1": "M"}},
                    headers={"X-CSRF-Token": "test-csrf"},
                )
        finally:
            _stop(logger, handler, previous)
        self.assertEqual(response.status_code, 200)
        text = "\n".join(records)
        self.assertIn("user_id=inst1", text)
        self.assertIn("class_id=c1", text)
        self.assertNotIn("@", text)

    def test_roster_edit_log_names_the_actor_and_class(self):
        from app.routes import students as r
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        query = unittest.mock.MagicMock()
        admin = unittest.mock.MagicMock()
        admin.table.return_value = query
        logger, handler, records, previous = _messages("app.routes")
        try:
            with unittest.mock.patch.object(r, "supabase_admin", admin), \
                    unittest.mock.patch(
                        "app.helpers.enrollment.supabase_admin", admin
                    ), \
                    unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(r, "_student_enrolled_in_class", return_value=True), \
                    unittest.mock.patch.object(
                        r, "validate_student_name_and_email",
                        return_value=("Lee, Ana", "ada@school.edu", None),
                    ), \
                    unittest.mock.patch.object(
                        r, "_instructor_student_email_index", return_value={}
                    ):
                response = client.post(
                    "/api/class/c1/students/stu-1/update",
                    json={"name": "Lee, Ana", "email": "ada@school.edu"},
                    headers={"X-CSRF-Token": "test-csrf"},
                )
        finally:
            _stop(logger, handler, previous)
        self.assertEqual(response.status_code, 200)
        text = "\n".join(records)
        self.assertIn("user_id=inst1", text)
        self.assertIn("class_id=c1", text)
        self.assertNotIn("@", text)

    def test_report_send_log_names_the_actor_and_class(self):
        from app.routes import class_email as r
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        executed = unittest.mock.MagicMock(
            data=[{
                "student_id": "stu-1",
                "profiles": {"id": "stu-1", "email": "ada@school.edu"},
            }]
        )
        admin = unittest.mock.MagicMock()
        (
            admin.table.return_value
            .select.return_value
            .eq.return_value
            .eq.return_value
            .limit.return_value
            .execute.return_value
        ) = executed
        logger, handler, records, previous = _messages("app.routes")
        try:
            with unittest.mock.patch.object(r, "supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.report_email.supabase_admin", admin), \
                    unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(r, "_report_sender_name", return_value="Ada"), \
                    unittest.mock.patch.object(r, "_email_cap_counts", return_value=(0, {})), \
                    unittest.mock.patch.object(r, "_revision_class_title", return_value="Algebra"), \
                    unittest.mock.patch.object(r, "_send_via_resend", return_value=(True, "")):
                response = client.post(
                    "/api/class/c1/student/stu-1/send-report-email",
                    json={"subject": "Progress", "body": "See attached"},
                    headers={"X-CSRF-Token": "test-csrf"},
                )
        finally:
            _stop(logger, handler, previous)
        self.assertEqual(response.status_code, 200)
        text = "\n".join(records)
        self.assertIn("user_id=inst1", text)
        self.assertIn("class_id=c1", text)
        self.assertNotIn("@", text)

    def test_archive_create_log_names_the_actor_and_class(self):
        from tests.test_app import TestClassArchiveRoute
        case = TestClassArchiveRoute()
        logger, handler, records, previous = _messages("app.routes")
        try:
            response, _log, _bucket, _deleted = case._post()
        finally:
            _stop(logger, handler, previous)
        self.assertEqual(response.status_code, 200)
        text = "\n".join(records)
        self.assertIn("user_id=inst1", text)
        self.assertIn("class_id=c1", text)
        self.assertNotIn("@", text)

    def test_revision_send_log_names_the_actor_and_class(self):
        from app.routes import class_email as r
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
            sess["full_name"] = "Ada Lovelace"
        partition = {
            "recipients": [],
            "due": {},
            "already_reminded": [],
            "no_email": [],
        }
        logger, handler, records, previous = _messages("app.routes")
        try:
            with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(
                        r, "revision_reminder_partition", return_value=partition
                    ), \
                    unittest.mock.patch.object(r, "_revision_class_title", return_value="Algebra"), \
                    unittest.mock.patch.object(r, "_revision_sender_name", return_value="Ada"), \
                    unittest.mock.patch.object(r, "_attach_revision_messages"), \
                    unittest.mock.patch.object(r, "_send_revision_reminders", return_value=[]), \
                    unittest.mock.patch.dict(
                        os.environ,
                        {"RESEND_API_KEY": "k", "REPORTS_FROM_EMAIL": "reports@school.edu"},
                    ):
                response = client.post(
                    "/api/class/c1/revision-reminders/send",
                    json={},
                    headers={"X-CSRF-Token": "test-csrf"},
                )
        finally:
            _stop(logger, handler, previous)
        self.assertEqual(response.status_code, 200)
        text = "\n".join(records)
        self.assertIn("user_id=inst1", text)
        self.assertIn("class_id=c1", text)
        self.assertNotIn("@", text)
