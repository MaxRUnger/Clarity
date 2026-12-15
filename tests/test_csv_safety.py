"""Export-time spreadsheet formula neutralization."""
import csv
import inspect
import io
import re
import unittest
from unittest.mock import MagicMock

from app import create_app
from app.helpers.csv_text import (
    parse_blank_gradesheet_csv_text,
    parse_learning_objectives_csv_text,
    parse_students_csv_text,
)
from app.helpers.gradesheet_csv import (
    _build_canvas_report_csv_text,
    _build_gradesheet_csv_text,
    _canvas_rating_and_points,
    _enrolled_import_name_index,
    _gradesheet_csv_data_rows,
    _lookup_enrolled_import_student_id,
)
from app.helpers.student_names import row_sort_key

_PLAIN_NEGATIVE = re.compile(r"-\d+(\.\d+)?")
_HOSTILE = ("=cmd", " =cmd", "\t@cmd", "-1+cmd")
_CHECK = "\u2713"


def _leaks(csv_text):
    parsed = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
    found = []
    for row_index, row in enumerate(parsed):
        for col_index, cell in enumerate(row):
            probe = cell.lstrip(" \t\r\n")
            if probe == "":
                continue
            first = probe[0]
            if first in ("=", "+", "@"):
                found.append((row_index, col_index, cell))
            elif first == "-" and _PLAIN_NEGATIVE.fullmatch(probe) is None:
                found.append((row_index, col_index, cell))
    return parsed, found


class TestCsvFormulaSafe(unittest.TestCase):
    def _safe(self, value):
        from app.helpers.csv_safety import csv_formula_safe
        return csv_formula_safe(value)

    def test_prefixes_formula_triggers(self):
        self.assertEqual(self._safe("=cmd"), "'=cmd")
        self.assertEqual(self._safe("+1"), "'+1")
        self.assertEqual(self._safe("@sum"), "'@sum")
        self.assertEqual(self._safe("-1+cmd"), "'-1+cmd")
        self.assertEqual(self._safe("-Quiz"), "'-Quiz")

    def test_keeps_plain_numbers_dates_and_ordinary_text(self):
        self.assertEqual(self._safe("-1"), "-1")
        self.assertEqual(self._safe("-1.5"), "-1.5")
        self.assertEqual(self._safe("2026-08-20"), "2026-08-20")
        self.assertEqual(self._safe("0/2"), "0/2")
        self.assertEqual(self._safe("85"), "85")
        self.assertEqual(self._safe("M"), "M")
        self.assertEqual(self._safe(_CHECK), _CHECK)

    def test_skips_leading_space_tab_cr_and_lf_before_the_trigger(self):
        self.assertEqual(self._safe(" =1+1"), "' =1+1")
        self.assertEqual(self._safe("\t=1+1"), "'\t=1+1")
        self.assertEqual(self._safe("\r=1+1"), "'\r=1+1")
        self.assertEqual(self._safe("\n=1+1"), "'\n=1+1")

    def test_whitespace_only_apostrophe_and_none(self):
        self.assertEqual(self._safe("  "), "  ")
        self.assertEqual(self._safe("'=cmd"), "'=cmd")
        self.assertEqual(self._safe(None), "")

    def test_csv_safe_row_guards_each_cell(self):
        from app.helpers.csv_safety import csv_safe_row
        self.assertEqual(csv_safe_row(["=cmd", "-1", None]), ["'=cmd", "-1", ""])


class TestFormulaWriters(unittest.TestCase):
    def _students(self):
        return [
            {"id": "s%d" % index, "full_name": payload}
            for index, payload in enumerate(_HOSTILE)
        ]

    def _los(self):
        return [
            {"id": "lo%d" % index, "vendor_code": payload}
            for index, payload in enumerate(_HOSTILE)
        ]

    def _assert_sheet(self, csv_text):
        _parsed, found = _leaks(csv_text)
        self.assertEqual(found, [])

    def test_every_writer_neutralizes_hostile_cells(self):
        from app.helpers.archive_export import _assignment_csv, _objectives_csv
        from app.models import Course, Homework

        students = self._students()
        los = self._los()
        codes = [lo["vendor_code"] for lo in los]
        hw = {"s0": -1}
        prev = {"s0": -1}
        blank_rows = _gradesheet_csv_data_rows(students, los, hw, {})
        filled_rows = _gradesheet_csv_data_rows(
            students, los, hw, {}, True, prev
        )
        for payload in _HOSTILE:
            with self.subTest(writer="blank", payload=payload):
                self._assert_sheet(_build_gradesheet_csv_text(
                    payload, payload, codes, blank_rows, True, False
                ))
            with self.subTest(writer="filled", payload=payload):
                text = _build_gradesheet_csv_text(
                    payload, payload, codes, filled_rows, False, True
                )
                self._assert_sheet(text)
                self._assert_free_pass(text)
            with self.subTest(writer="archive assignment", payload=payload):
                assignment = {
                    "id": "asg-1",
                    "name": payload,
                    "date_returned": payload,
                }
                with unittest.mock.patch.object(
                    Course, "get_assignment_lo_ids",
                    return_value=[lo["id"] for lo in los],
                ), unittest.mock.patch.object(
                    Homework, "get_hw_scores_map_for_assignment",
                    return_value=hw,
                ), unittest.mock.patch.object(
                    Homework, "get_assignment_hw_snapshot_map",
                    return_value=prev,
                ), unittest.mock.patch(
                    "app.helpers.archive_export._gradesheet_letter_map_for_assignment",
                    return_value={},
                ):
                    text = _assignment_csv("c1", assignment, los, students)
                self._assert_sheet(text)
                self._assert_free_pass(text)

        columns = [{"vendor_code": payload} for payload in _HOSTILE]
        grid_rows = [
            {
                "name": payload,
                "cells": [
                    {"display": "0/2"},
                    {"display": "85"},
                    {"display": "M"},
                    {"display": _CHECK},
                ],
                "progress_text": "1/2",
            }
            for payload in _HOSTILE
        ]
        with self.subTest(writer="objectives"):
            self._assert_sheet(_objectives_csv(columns, grid_rows))

    def _assert_free_pass(self, csv_text):
        parsed, _found = _leaks(csv_text)
        cells = [cell for row in parsed for cell in row]
        self.assertIn("-1", cells)
        self.assertNotIn("'-1", cells)

    def test_free_pass_score_is_written_as_minus_one(self):
        students = [{"id": "stu-1", "full_name": "Doe, Jane"}]
        los = [{"id": "lo-1", "vendor_code": "D1"}]
        rows = _gradesheet_csv_data_rows(
            students, los, {"stu-1": -1}, {}, True, {"stu-1": -1}
        )
        text = _build_gradesheet_csv_text(
            "Quiz 1", "2026-08-20", ["D1"], rows, False, True
        )
        parsed = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
        header = next(row for row in parsed if row and row[0] == "Student Name")
        data = next(row for row in parsed if row and "Doe, Jane" in row[0])
        self.assertEqual(data[header.index("HW %")], "-1")
        self.assertEqual(data[header.index("HW % (CUR)")], "-1")


class TestFormulaImportRoundTrip(unittest.TestCase):
    def test_objective_import_keeps_the_typed_title_and_description(self):
        rows, warnings = parse_learning_objectives_csv_text(
            "title,description,calculation_int\n=D1,=notes,2\n"
        )
        self.assertEqual(warnings, [])
        self.assertEqual(rows[0]["vendor_code"], "=D1")
        self.assertEqual(rows[0]["description"], "=notes")

    def test_formula_name_is_stored_exported_and_matched(self):
        stored = "=Last, First"
        with self.subTest("csv import"):
            rows, warnings = parse_students_csv_text(
                'name,email\n"=Last, First",ada@example.edu\n'
            )
            self.assertEqual(warnings, [])
            self.assertEqual(rows[0]["full_name"], stored)
            self.assertEqual(rows[0]["email"], "ada@example.edu")

        with self.subTest("ui"):
            from app.routes import students as routes_module
            app = create_app()
            app.config["TESTING"] = True
            client = app.test_client()
            with client.session_transaction() as sess:
                sess["user_id"] = "inst1"
                sess["role"] = "instructor"
                sess["csrf_token"] = "test-csrf"
            query = MagicMock()
            query.insert.return_value = query
            query.select.return_value = query
            query.eq.return_value = query
            query.order.return_value = query
            query.range.return_value = query
            query.in_.return_value = query
            query.execute.return_value = MagicMock(data=[])
            admin = MagicMock()
            admin.table.return_value = query
            with unittest.mock.patch.object(routes_module, "supabase_admin", admin), \
                    unittest.mock.patch(
                        "app.helpers.enrollment.supabase_admin", admin
                    ), \
                    unittest.mock.patch.object(
                        routes_module, "_instructor_owns_class", return_value=True
                    ):
                response = client.post(
                    "/class/c1/add_student",
                    json={"name": stored, "email": "ada@example.edu"},
                    headers={"X-CSRF-Token": "test-csrf"},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["full_name"], stored)
            profile_row = query.insert.call_args_list[0][0][0]
            self.assertEqual(profile_row["full_name"], stored)

        with self.subTest("export and reimport"):
            students = [{"id": "stu-1", "full_name": stored}]
            los = [{"id": "lo-1", "vendor_code": "D1"}]
            data_rows = _gradesheet_csv_data_rows(students, los, {}, {})
            text = _build_gradesheet_csv_text(
                "Quiz 1", "2026-08-20", ["D1"], data_rows, False
            )
            parsed = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
            exported_name = next(
                row[0] for row in parsed if row and row[0].endswith("Last, First")
            )
            self.assertEqual(exported_name, "'=Last, First")
            payload, err = parse_blank_gradesheet_csv_text(text, ["D1"])
            self.assertIsNone(err)
            index = _enrolled_import_name_index([
                {"id": "stu-1", "full_name": stored},
            ])
            self.assertEqual(
                _lookup_enrolled_import_student_id(
                    payload["students"][0]["name"], index
                ),
                "stu-1",
            )


class TestCanvasReportCsv(unittest.TestCase):
    POINTS = {"M": 9, "P": 8, "R": 7, "RQ": 6, "X": 4, "A": 1}
    LOS = [{"id": "lo-s1", "vendor_code": "S1"}, {"id": "lo-s2", "vendor_code": "S2"}]

    def _sheet(self, students, grade_map, objectives=None):
        return _build_canvas_report_csv_text(
            students,
            self.LOS if objectives is None else objectives,
            grade_map,
            self.POINTS,
            "Last, Instructor",
        )

    def _rows(self, text):
        return list(csv.reader(io.StringIO(text)))

    def test_letter_mapping_custom_points_and_blank_cells(self):
        cases = [
            ("Count, M", {"top_score": "M", "counts_for_mastery": True}, "M", "9"),
            ("Count, Low", {"top_score": "M", "counts_for_mastery": False}, "M", "0"),
            ("Mark, MR", {"top_score": "MR", "counts_for_mastery": False}, "M", "9"),
            ("Mark, P", {"top_score": "P", "counts_for_mastery": True}, "P", "8"),
            ("Mark, R", {"top_score": "R", "counts_for_mastery": True}, "R", "7"),
            ("Mark, RQ", {"top_score": "RQ", "counts_for_mastery": True}, "RQ", "6"),
            ("Mark, Q", {"top_score": "Q", "counts_for_mastery": True}, "RQ", "6"),
            ("Mark, X", {"top_score": "X", "counts_for_mastery": True}, "X", "4"),
            ("Mark, A", {"top_score": "A", "counts_for_mastery": True}, "Absent", "1"),
            ("Mark, I", {"top_score": "I", "counts_for_mastery": True}, "M", "0"),
            ("Mark, Null", {"top_score": None, "counts_for_mastery": True}, "No details", ""),
            ("Mark, Z", {"top_score": "Z", "counts_for_mastery": True}, "No details", ""),
        ]
        students = [
            {"id": "stu-%s" % index, "full_name": name}
            for index, (name, _grade, _rating, _points) in enumerate(cases)
        ]
        students.append({"id": "stu-missing", "full_name": "Mark, Missing"})
        students.append({"id": "stu-plain", "full_name": "Prince"})
        grade_map = {}
        for index, (_name, grade, _rating, _points) in enumerate(cases):
            grade_map[("stu-%s" % index, "lo-s1")] = grade
        text = self._sheet(students, grade_map, [{"id": "lo-s1", "vendor_code": "S1"}])
        parsed = {row[1]: row for row in self._rows(text)[1:]}
        self.assertEqual(
            self._rows(text)[0],
            [
                "Student Id", "Student Name", "Assessor Name", "Assessment Type",
                "S1 - Rating", "S1 - Points", "S1 - Comments",
            ],
        )
        for index, (name, _grade, rating, points) in enumerate(cases):
            row = parsed[name]
            self.assertEqual(row[0], "")
            self.assertEqual(row[2], "Last, Instructor")
            self.assertEqual(row[3], "Grading")
            self.assertEqual(row[4], rating)
            self.assertEqual(row[5], points)
            self.assertEqual(row[6], "")
        missing = parsed["Mark, Missing"]
        self.assertEqual(missing[4], "No details")
        self.assertEqual(missing[5], "")
        self.assertEqual(parsed["Prince"][1], "Prince")
        self.assertEqual(_canvas_rating_and_points("A", True, self.POINTS), ("Absent", "1"))

    def test_quoting_line_endings_formula_and_roster_order(self):
        students = [
            {"id": "cali", "full_name": "Smith, Cali"},
            {"id": "kaiya", "full_name": "Smith- Pauley, Kaiya"},
            {"id": "eq", "full_name": "=Ada, Ann"},
            {"id": "plus", "full_name": "+Bea, Bo"},
            {"id": "minus", "full_name": "-Cara, Co"},
            {"id": "at", "full_name": "@Dee, Di"},
        ]
        ordered = sorted(students, key=row_sort_key)
        text = self._sheet(ordered, {}, [{"id": "lo-s1", "vendor_code": "S1"}])
        self.assertTrue(text.endswith("\r\n"))
        self.assertNotIn("\n", text.replace("\r\n", ""))
        self.assertNotIn("\ufeff", text)
        self.assertIn('"Smith, Cali"', text)
        self.assertIn(",Grading,", text)
        self.assertNotIn('"Grading"', text)
        self.assertNotIn('"No details"', text)
        names = [row[1] for row in self._rows(text)[1:]]
        self.assertLess(names.index("Smith- Pauley, Kaiya"), names.index("Smith, Cali"))
        parsed, leaks = _leaks(text)
        self.assertEqual(leaks, [])
        stored = {row[1].lstrip("'"): row[1] for row in parsed[1:]}
        self.assertEqual(stored["=Ada, Ann"], "'=Ada, Ann")
        self.assertEqual(stored["+Bea, Bo"], "'+Bea, Bo")
        self.assertEqual(stored["-Cara, Co"], "'-Cara, Co")
        self.assertEqual(stored["@Dee, Di"], "'@Dee, Di")

    def test_four_criterion_sheet_bytes_header_and_quoting(self):
        students = [
            {"id": "stu-1", "full_name": "Doe, Jane"},
            {"id": "stu-2", "full_name": "Roe, John"},
        ]
        objectives = [
            {"id": "lo-s1", "vendor_code": "S1"},
            {"id": "lo-s2", "vendor_code": "S2"},
            {"id": "lo-s3", "vendor_code": "S3"},
            {"id": "lo-s4", "vendor_code": "S4"},
        ]
        text = self._sheet(
            students,
            {("stu-1", "lo-s1"): {"top_score": "M", "counts_for_mastery": True}},
            objectives,
        )
        encoded = text.encode("utf-8")
        self.assertFalse(encoded.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(encoded.endswith(b"\r\n"))
        self.assertNotIn(b"\n", encoded.replace(b"\r\n", b""))
        self.assertEqual(
            text,
            "Student Id,Student Name,Assessor Name,Assessment Type,"
            "S1 - Rating,S1 - Points,S1 - Comments,"
            "S2 - Rating,S2 - Points,S2 - Comments,"
            "S3 - Rating,S3 - Points,S3 - Comments,"
            "S4 - Rating,S4 - Points,S4 - Comments\r\n"
            ',"Doe, Jane","Last, Instructor",Grading,M,9,,No details,,,'
            "No details,,,No details,,\r\n"
            ',"Roe, John","Last, Instructor",Grading,No details,,,'
            "No details,,,No details,,,No details,,\r\n",
        )

    def test_builder_header_and_source(self):
        rated_r = self._sheet(
            [{"id": "s1", "full_name": "Doe, Jane"}],
            {("s1", "lo-s1"): {"top_score": "R", "counts_for_mastery": True}},
        )
        rated_m = self._sheet(
            [{"id": "s1", "full_name": "Doe, Jane"}],
            {("s1", "lo-s1"): {"top_score": "M", "counts_for_mastery": True}},
        )
        self.assertEqual(self._rows(rated_r)[0], self._rows(rated_m)[0])
        self.assertNotEqual(self._rows(rated_r)[1][4], self._rows(rated_m)[1][4])
        self.assertNotIn("assignment_type", inspect.getsource(_build_canvas_report_csv_text))
        self.assertNotIn("assignment_type", inspect.getsource(_canvas_rating_and_points))
        self.assertEqual(self._rows(rated_r)[0][7], "S2 - Rating")

    def test_grade_map_keeps_the_last_nonempty_score(self):
        from unittest.mock import patch
        from app.helpers.gradesheet_lookup import _canvas_grade_map_for_assignment
        rows = [
            {"id": "1", "student_id": "s1", "learning_objective_id": "lo1", "top_score": "R", "counts_for_mastery": True},
            {"id": "2", "student_id": "s1", "learning_objective_id": "lo1", "top_score": None, "counts_for_mastery": False},
            {"id": "3", "student_id": "s1", "learning_objective_id": "lo1", "top_score": "M", "counts_for_mastery": False},
            {"id": "4", "student_id": "s2", "learning_objective_id": "lo1", "top_score": None, "counts_for_mastery": True},
        ]
        with patch("app.helpers.gradesheet_lookup.supabase_admin", MagicMock()), \
                patch("app.helpers.gradesheet_lookup.fetch_all_rows", return_value=rows):
            grade_map = _canvas_grade_map_for_assignment(
                "a1",
                [{"id": "s1"}, {"id": "s2"}],
                [{"id": "lo1"}],
            )
        self.assertEqual(grade_map[("s1", "lo1")]["top_score"], "M")
        self.assertIs(grade_map[("s1", "lo1")]["counts_for_mastery"], False)
        self.assertNotIn(("s2", "lo1"), grade_map)
