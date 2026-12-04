import os
import io
import unittest
import unittest.mock
from contextlib import contextmanager
from unittest.mock import MagicMock

from app.models import Course, Homework
from app.helpers.csv_text import MAX_IMPORT_ROWS, parse_blank_gradesheet_csv_text
from app.helpers.gradesheet_csv import (
    _enrolled_import_name_index,
    _lookup_enrolled_import_student_id,
)
from app.helpers.grade_log import _log_grade_deletions
from app import create_app
from tests.routes.fakes import _class_detail_client


class TestSaveGradesAutoConvertHwGuard(unittest.TestCase):
    """save_grades: stamps counts_for_mastery at entry time on first-entry M/MR.

    The pre-existing tests asserted the *old* M→I rewrite. The new contract
    keeps the letter as M / MR and instead persists a counts_for_mastery flag
    that is sticky for the lifetime of the row. See
    scripts/add_grades_counts_for_mastery.sql.
    """

    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def _patched_save_grades_call(self, hw_map, grade="M"):
        """Common scaffolding: returns the rows the route attempted to upsert."""
        from app.routes import grading as r
        captured_rows = []
        exec_m = MagicMock()
        q = MagicMock()
        q.upsert.side_effect = lambda rows, **kw: captured_rows.extend(rows) or exec_m
        # Existing-row pre-fetch in the new save_grades returns no rows by
        # default; MagicMock's __iter__ yields []. That's exactly the
        # "first-entry M" path we want to exercise here.
        sa = MagicMock()
        sa.table.return_value = q

        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"

        headers = {"X-CSRF-Token": "test-csrf"}

        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(r, "_class_auto_convert_m_enabled", return_value=True), \
                unittest.mock.patch.object(
                    r, "_enrolled_student_ids_for_class", return_value={"stu-1"}
                ), \
                unittest.mock.patch.object(Course, "get_assignment_lo_ids", return_value=["lo-x"]), \
                unittest.mock.patch.object(
                    Homework,
                    "get_hw_scores_map_for_assignment",
                    return_value=hw_map,
                ):
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                json={"assignment_id": "asg-1", "grades": {"stu-1|lo-x": grade}},
                headers=headers,
            )
        return rv, captured_rows

    def test_missing_hw_rejects_m_and_allows_a(self):
        rv_m, rows_m = self._patched_save_grades_call(hw_map={}, grade="M")
        self.assertEqual(rv_m.status_code, 400)
        self.assertEqual(rows_m, [])
        body = rv_m.get_json()
        self.assertFalse(body.get("success"))
        self.assertEqual(
            body.get("error"),
            "Enter HW % (CUR) for this student before saving a grade other than A (Absent).",
        )

        rv_a, rows_a = self._patched_save_grades_call(hw_map={}, grade="A")
        self.assertEqual(rv_a.status_code, 200)
        self.assertEqual(len(rows_a), 1)
        self.assertEqual(rows_a[0]["top_score"], "A")

    def test_hw_zero_is_recorded_and_allows_m(self):
        rv, captured_rows = self._patched_save_grades_call(hw_map={"stu-1": 0})
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(captured_rows[0]["top_score"], "M")
        self.assertEqual(captured_rows[0]["counts_for_mastery"], False)

    def test_hw_below_threshold_keeps_m_but_marks_non_counting(self):
        rv, captured_rows = self._patched_save_grades_call(hw_map={"stu-1": 40})
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(captured_rows), 1)
        # Letter stays M (the I letter is now a print-only visual on Reports).
        self.assertEqual(captured_rows[0]["top_score"], "M")
        # Non-counting flag captured at entry time; sticky going forward.
        self.assertEqual(captured_rows[0]["counts_for_mastery"], False)

    def test_hw_above_threshold_keeps_m_and_marks_counting(self):
        rv, captured_rows = self._patched_save_grades_call(hw_map={"stu-1": 80})
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(captured_rows), 1)
        self.assertEqual(captured_rows[0]["top_score"], "M")
        self.assertEqual(captured_rows[0]["counts_for_mastery"], True)

    def test_auto_convert_does_not_read_previous_hw(self):
        with unittest.mock.patch.object(Homework, "decide_hw_score_update") as decide:
            rv_low, rows_low = self._patched_save_grades_call(hw_map={"stu-1": 64})
            rv_high, rows_high = self._patched_save_grades_call(hw_map={"stu-1": 80})
        decide.assert_not_called()
        self.assertEqual(rv_low.status_code, 200)
        self.assertEqual(rows_low[0]["counts_for_mastery"], False)
        self.assertEqual(rv_high.status_code, 200)
        self.assertEqual(rows_high[0]["counts_for_mastery"], True)

    def test_save_grades_stores_q_when_homework_is_recorded(self):
        rv_missing, rows_missing = self._patched_save_grades_call(hw_map={}, grade="Q")
        self.assertEqual(rv_missing.status_code, 400)
        self.assertEqual(rows_missing, [])

        rv, rows = self._patched_save_grades_call(hw_map={"stu-1": 80}, grade="q")
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["top_score"], "Q")
        self.assertTrue(rows[0]["counts_for_mastery"])

        rv_z, rows_z = self._patched_save_grades_call(hw_map={"stu-1": 80}, grade="Z")
        self.assertEqual(rv_z.status_code, 200)
        self.assertEqual(rows_z, [])

    def test_mr_under_65_counts_while_m_stays_non_counting(self):
        rv_mr, rows_mr = self._patched_save_grades_call({"stu-1": 40}, grade="MR")
        self.assertEqual(rv_mr.status_code, 200)
        self.assertEqual(rows_mr[0]["top_score"], "MR")
        self.assertTrue(rows_mr[0]["counts_for_mastery"])
        self.assertEqual(rows_mr[0]["last_modified_by"], "inst1")

        rv_m, rows_m = self._patched_save_grades_call({"stu-1": 40}, grade="M")
        self.assertEqual(rv_m.status_code, 200)
        self.assertEqual(rows_m[0]["top_score"], "M")
        self.assertFalse(rows_m[0]["counts_for_mastery"])

    def test_missing_hw_still_rejects_mr(self):
        rv, rows = self._patched_save_grades_call({}, grade="MR")
        self.assertEqual(rv.status_code, 400)
        self.assertEqual(rows, [])

    def _save_with_type(
        self,
        assignment_type,
        grade="M",
        hw_score=30,
        auto_convert=True,
        existing_flag=None,
        existing_letter="M",
        reset=None,
        have_row=False,
    ):
        from app.routes import grading as r

        updates = []
        grades = []
        if have_row:
            grades.append({
                "student_id": "stu-1",
                "learning_objective_id": "lo-x",
                "assignment_id": "asg-1",
                "top_score": existing_letter,
                "counts_for_mastery": existing_flag,
            })
        assignments = []
        if assignment_type is not None:
            assignments.append({
                "id": "asg-1",
                "class_id": "class-1",
                "assignment_type": assignment_type,
            })
        admin = _PassScopeAdmin(
            {"assignments": assignments, "grades": grades},
            updates,
            [],
        )
        hw_map = {} if hw_score is None else {"stu-1": hw_score}
        body = {"assignment_id": "asg-1", "grades": {"stu-1|lo-x": grade}}
        if reset is not None:
            body["reset_cells"] = reset
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        headers = {"X-CSRF-Token": "test-csrf"}
        with unittest.mock.patch.object(r, "supabase_admin", admin), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(r, "_class_auto_convert_m_enabled", return_value=auto_convert), \
                unittest.mock.patch.object(r, "_enrolled_student_ids_for_class", return_value={"stu-1"}), \
                unittest.mock.patch.object(r, "_allowed_lo_ids_for_grading", return_value={"lo-x"}), \
                unittest.mock.patch.object(
                    Homework, "get_hw_scores_map_for_assignment", return_value=hw_map
                ):
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                json=body,
                headers=headers,
            )
        upserts = [item["payload"] for item in updates if item["op"] == "upsert"]
        return rv, upserts

    def _one_flag(self, upserts):
        self.assertEqual(len(upserts), 1)
        self.assertEqual(len(upserts[0]), 1)
        return upserts[0][0]

    def test_exam_fresh_and_reset_mastery_counts(self):
        rv, upserts = self._save_with_type("exam", grade="M", hw_score=30, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "M")
        self.assertTrue(row["counts_for_mastery"])

        rv, upserts = self._save_with_type("exam", grade="MR", hw_score=30, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "MR")
        self.assertTrue(row["counts_for_mastery"])

        rv, upserts = self._save_with_type("exam", grade="M", hw_score=0, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertTrue(self._one_flag(upserts)["counts_for_mastery"])

        rv, upserts = self._save_with_type("exam", grade="M", hw_score=30, auto_convert=False)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertTrue(self._one_flag(upserts)["counts_for_mastery"])

        rv, upserts = self._save_with_type(
            "exam",
            grade="MR",
            hw_score=30,
            auto_convert=True,
            have_row=True,
            existing_letter="M",
            existing_flag=False,
            reset=["stu-1|lo-x"],
        )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "MR")
        self.assertTrue(row["counts_for_mastery"])

        rv, upserts = self._save_with_type(
            "exam",
            grade="M",
            hw_score=30,
            auto_convert=False,
            have_row=True,
            existing_letter="M",
            existing_flag=False,
            reset=["stu-1|lo-x"],
        )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertTrue(self._one_flag(upserts)["counts_for_mastery"])

        rv, upserts = self._save_with_type("mastery_opp", grade="M", hw_score=30, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertFalse(self._one_flag(upserts)["counts_for_mastery"])

        rv, upserts = self._save_with_type("project", grade="M", hw_score=30, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertFalse(self._one_flag(upserts)["counts_for_mastery"])

        rv, upserts = self._save_with_type(None, grade="M", hw_score=30, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertFalse(self._one_flag(upserts)["counts_for_mastery"])

        rv, upserts = self._save_with_type("quiz", grade="M", hw_score=30, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertFalse(self._one_flag(upserts)["counts_for_mastery"])

        rv, upserts = self._save_with_type(
            "exam",
            grade="M",
            hw_score=30,
            auto_convert=True,
            have_row=True,
            existing_letter="M",
            existing_flag=False,
        )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "M")
        self.assertFalse(row["counts_for_mastery"])

        rv, upserts = self._save_with_type(
            "exam",
            grade="MR",
            hw_score=80,
            auto_convert=True,
            have_row=True,
            existing_letter="M",
            existing_flag=True,
        )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "MR")
        self.assertTrue(row["counts_for_mastery"])

    def test_exam_blank_homework_allows_m_and_mr(self):
        blocked = (
            "Enter HW % (CUR) for this student before saving a grade other than A (Absent)."
        )

        rv, upserts = self._save_with_type("exam", grade="M", hw_score=None, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "M")
        self.assertTrue(row["counts_for_mastery"])
        self.assertIsNone(row["hw_score_at_entry"])

        rv, upserts = self._save_with_type("exam", grade="MR", hw_score=None, auto_convert=False)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "MR")
        self.assertTrue(row["counts_for_mastery"])

        rv, upserts = self._save_with_type("exam", grade="R", hw_score=None, auto_convert=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "R")
        self.assertIsNone(row["hw_score_at_entry"])

        for assignment_type in ("mastery_opp", "project", None, "quiz"):
            rv, upserts = self._save_with_type(
                assignment_type, grade="M", hw_score=None, auto_convert=True
            )
            self.assertEqual(rv.status_code, 400, (assignment_type, rv.get_json()))
            self.assertEqual(rv.get_json().get("error"), blocked)
            self.assertEqual(upserts, [])

    def test_mr_over_non_counting_m_is_counting(self):
        rv, upserts = self._save_with_type(
            "mastery_opp",
            grade="MR",
            hw_score=40,
            auto_convert=True,
            have_row=True,
            existing_letter="M",
            existing_flag=False,
        )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        row = self._one_flag(upserts)
        self.assertEqual(row["top_score"], "MR")
        self.assertTrue(row["counts_for_mastery"])
        self.assertEqual(row["last_modified_by"], "inst1")


class TestResetHint(unittest.TestCase):
    """A reset key makes the next M/MR a fresh entry. Other saves stay sticky."""

    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def _save(self, grade, hw_score, reset=None, existing_letter="M", auto_convert=True, have_row=True):
        from app.routes import grading as r

        rows = []
        if have_row:
            rows.append({
                "student_id": "stu-1",
                "learning_objective_id": "lo-x",
                "assignment_id": "asg-1",
                "top_score": existing_letter,
                "counts_for_mastery": True,
            })
        updates = []
        admin = _PassScopeAdmin({"grades": rows}, updates, [])
        hw_map = {} if hw_score is None else {"stu-1": hw_score}
        body = {"assignment_id": "asg-1", "grades": {"stu-1|lo-x": grade}}
        if reset is not None:
            body["reset_cells"] = reset
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        headers = {"X-CSRF-Token": "test-csrf"}
        with unittest.mock.patch.object(r, "supabase_admin", admin), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(r, "_class_auto_convert_m_enabled", return_value=auto_convert), \
                unittest.mock.patch.object(r, "_enrolled_student_ids_for_class", return_value={"stu-1"}), \
                unittest.mock.patch.object(r, "_allowed_lo_ids_for_grading", return_value={"lo-x"}), \
                unittest.mock.patch.object(
                    Homework, "get_hw_scores_map_for_assignment", return_value=hw_map
                ):
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                json=body,
                headers=headers,
            )
        upserts = [item["payload"] for item in updates if item["op"] == "upsert"]
        return rv, upserts

    def _flag(self, upserts):
        self.assertEqual(len(upserts), 1)
        self.assertEqual(len(upserts[0]), 1)
        return upserts[0][0]

    def test_reset_key_recomputes_and_absence_keeps_the_stored_flag(self):
        with self.subTest("reset key and homework 54 stores false"):
            rv, upserts = self._save("M", 54, reset=["stu-1|lo-x"])
            self.assertEqual(rv.status_code, 200, rv.get_json())
            row = self._flag(upserts)
            self.assertEqual(row["top_score"], "M")
            self.assertEqual(row["counts_for_mastery"], False)
        with self.subTest("same cell without a reset key stays true"):
            rv, upserts = self._save("M", 54)
            self.assertEqual(rv.status_code, 200, rv.get_json())
            self.assertEqual(self._flag(upserts)["counts_for_mastery"], True)
        with self.subTest("reset key and homework 80 stores true"):
            rv, upserts = self._save("M", 80, reset=["stu-1|lo-x"])
            self.assertEqual(rv.status_code, 200, rv.get_json())
            self.assertEqual(self._flag(upserts)["counts_for_mastery"], True)
        with self.subTest("reset key and auto convert off stores true"):
            rv, upserts = self._save("M", 54, reset=["stu-1|lo-x"], auto_convert=False)
            self.assertEqual(rv.status_code, 200, rv.get_json())
            self.assertEqual(self._flag(upserts)["counts_for_mastery"], True)
        with self.subTest("reset key on a non-mastery letter is ignored"):
            rv, upserts = self._save("R", 54, reset=["stu-1|lo-x"])
            self.assertEqual(rv.status_code, 200, rv.get_json())
            row = self._flag(upserts)
            self.assertEqual(row["top_score"], "R")
            self.assertEqual(row["counts_for_mastery"], True)
            rv_plain, plain = self._save("R", 54)
            self.assertEqual(rv_plain.status_code, 200, rv_plain.get_json())
            self.assertEqual(self._flag(plain)["top_score"], "R")
            self.assertEqual(self._flag(plain)["counts_for_mastery"], True)
        with self.subTest("reset key for a cell that is not incoming is ignored"):
            rv, upserts = self._save("M", 54, reset=["stu-9|lo-z"])
            self.assertEqual(rv.status_code, 200, rv.get_json())
            self.assertEqual(self._flag(upserts)["counts_for_mastery"], True)
        with self.subTest("a first entry is the same with or without a reset key"):
            rv, upserts = self._save("M", 54, reset=["stu-1|lo-x"], have_row=False)
            self.assertEqual(rv.status_code, 200, rv.get_json())
            self.assertEqual(self._flag(upserts)["counts_for_mastery"], False)
            rv_plain, plain = self._save("M", 54, have_row=False)
            self.assertEqual(rv_plain.status_code, 200, rv_plain.get_json())
            self.assertEqual(self._flag(plain)["counts_for_mastery"], False)
        with self.subTest("M to MR without a reset key keeps the flag"):
            rv, upserts = self._save("MR", 54)
            self.assertEqual(rv.status_code, 200, rv.get_json())
            row = self._flag(upserts)
            self.assertEqual(row["top_score"], "MR")
            self.assertEqual(row["counts_for_mastery"], True)
        with self.subTest("an unchanged M resend without a reset key keeps the flag"):
            rv, upserts = self._save("M", 54)
            self.assertEqual(rv.status_code, 200, rv.get_json())
            row = self._flag(upserts)
            self.assertEqual(row["top_score"], "M")
            self.assertEqual(row["counts_for_mastery"], True)

    def test_client_records_departure_reset_payload_and_restores_prev_flag(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()

        update_at = src.find("function updateCellValue(cell, newGrade)")
        self.assertGreater(update_at, -1)
        assigned = src.find("grades[key] = newGrade;", update_at)
        self.assertGreater(assigned, -1)
        departure = src.find("markMasteryDeparture(key);", assigned)
        self.assertGreater(departure, -1)
        serial = src.find("const prevSerial = resetMasterySerial.get(key);", update_at)
        self.assertGreater(serial, -1)
        self.assertLess(serial, departure)
        recorded = src.find("const prevFlag = cell.dataset.countsForMastery;", update_at)
        self.assertGreater(recorded, -1)
        pushed = src.find("gradeHistory.push({ key, prev, newGrade, prevFlag, prevSerial });", update_at)
        self.assertGreater(pushed, -1)
        self.assertLess(recorded, pushed)
        self.assertLess(serial, pushed)
        self.assertLess(assigned, departure)
        self.assertLess(departure, pushed)

        undo_at = src.find("document.getElementById('undoBtn').addEventListener('click'")
        self.assertGreater(undo_at, -1)
        undo_end = src.find("document.addEventListener('keydown', (e) => {", undo_at)
        self.assertGreater(undo_end, -1)
        undo = src[undo_at:undo_end]
        serial_if = undo.find("if (last.prevSerial === undefined)")
        self.assertGreater(serial_if, -1)
        drop_reset = undo.find("resetMasterySerial.delete(last.key);", serial_if)
        self.assertGreater(drop_reset, -1)
        self.assertGreater(drop_reset, serial_if)
        put_back = undo.find("resetMasterySerial.set(last.key, last.prevSerial);", drop_reset)
        self.assertGreater(put_back, -1)
        self.assertGreater(put_back, drop_reset)
        old_delete = undo.find("if (isMasteryLetter(last.prev)) {\n    resetMasterySerial.delete(last.key);")
        self.assertEqual(old_delete, -1)
        self.assertGreater(serial_if, -1)
        old_add = undo.find("markMasteryDeparture(last.key)")
        self.assertEqual(old_add, -1)
        self.assertGreater(put_back, -1)
        flag_back = undo.find("cell.dataset.countsForMastery = last.prevFlag;")
        self.assertGreater(flag_back, -1)
        flag_check = undo.find("last.prevFlag === '0' || last.prevFlag === '1'")
        self.assertGreater(flag_check, -1)
        self.assertLess(flag_check, flag_back)
        predict_again = undo.find("applyCountsForMasteryOnEdit(cell, last.prev || '', last.newGrade || '');")
        self.assertGreater(predict_again, -1)
        self.assertGreater(predict_again, flag_back)

        wipe = src.find("Object.keys(grades).forEach(k => delete grades[k]);")
        self.assertGreater(wipe, -1)
        cleared = src.find("resetMasterySerial.clear();", wipe)
        self.assertGreater(cleared, -1)

        backspace = src.find("if (e.key === 'Backspace' || e.key === 'Delete')")
        self.assertGreater(backspace, -1)
        after_backspace = src.find("} else if (e.key === 'Tab')", backspace)
        self.assertGreater(after_backspace, -1)
        branch = src[backspace:after_backspace]
        self.assertIn("updateCellValue(cell, null)", branch)
        self.assertNotIn("performSave", branch)
        payload = src.find("reset_cells: resetCells")
        self.assertGreater(payload, -1)
        self.assertGreater(payload, after_backspace)


class TestAutoConvertPredict(unittest.TestCase):
    def test_off_predicts_counting_and_on_still_predicts_red_below_65(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()

        declaration = (
            "const AUTO_CONVERT_M = JSON.parse("
            "document.getElementById('autoConvertMJson').textContent);"
        )
        declared = src.find(declaration)
        self.assertGreater(declared, -1)
        self.assertEqual(src.find(declaration, declared + 1), -1)

        fn_at = src.find(
            "function predictCountsForMasteryFromCurrentHw(studentId, gradeCellEl) {"
        )
        self.assertGreater(fn_at, -1)
        fn_end = src.find("\nfunction ", fn_at + 1)
        self.assertGreater(fn_end, -1)
        fn = src[fn_at:fn_end]
        open_brace = fn.find("{")
        self.assertGreater(open_brace, -1)

        letter = fn.find(
            "const letter = String((gradeCellEl && gradeCellEl.dataset.actualGrade) || '').toUpperCase();"
        )
        self.assertGreater(letter, -1)
        self.assertEqual(fn[open_brace + 1:letter].strip(), "")
        mr_return = fn.find("if (letter === 'MR') return true;", letter)
        self.assertGreater(mr_return, -1)
        early = fn.find("if (!AUTO_CONVERT_M) return true;")
        self.assertGreater(early, mr_return)
        self.assertLess(declared, fn_at)

        hw_cell = fn.find("const hwCell = resolveHwCell(sid, gradeCellEl);", early)
        self.assertGreater(hw_cell, -1)
        missing_cell = fn.find("if (!hwCell) {\n    return true;\n  }", early)
        self.assertGreater(missing_cell, -1)
        pass_return = fn.find("if (passChecked) return true;", early)
        self.assertGreater(pass_return, -1)
        blank_return = fn.find("if (rawHw === '') {\n    return true;\n  }", early)
        self.assertGreater(blank_return, -1)
        parsed = fn.find("const hw = parseInt(rawHw, 10);", early)
        self.assertGreater(parsed, -1)
        score_return = fn.find(
            "return Number.isFinite(hw) && hw >= EXAM_HW_MIN;", early
        )
        self.assertGreater(score_return, -1)
        self.assertLess(early, parsed)
        self.assertLess(parsed, score_return)
        exam_min = src.find("const EXAM_HW_MIN = 65;")
        self.assertGreater(exam_min, -1)

        self.assertEqual(src.count("AUTO_CONVERT_M"), 2)
        read_at = src.find("if (!AUTO_CONVERT_M) return true;")
        self.assertGreater(read_at, -1)
        self.assertEqual(src.find("if (!AUTO_CONVERT_M) return true;", read_at + 1), -1)
        after_read = read_at + len("if (!AUTO_CONVERT_M) return true;")
        self.assertEqual(src.find("AUTO_CONVERT_M", after_read), -1)

    def test_selected_exam_predicts_counting_before_the_65_percent_line(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        fn_at = src.find(
            "function predictCountsForMasteryFromCurrentHw(studentId, gradeCellEl) {"
        )
        self.assertGreater(fn_at, -1)
        fn_end = src.find("\nfunction ", fn_at + 1)
        self.assertGreater(fn_end, fn_at)
        fn = src[fn_at:fn_end]
        early = fn.find("if (!AUTO_CONVERT_M) return true;")
        exam_return = fn.find("if (selectedAssignmentIsExam()) return true;")
        score_return = fn.find("return Number.isFinite(hw) && hw >= EXAM_HW_MIN;")
        self.assertGreater(early, -1)
        self.assertGreater(exam_return, early)
        self.assertGreater(score_return, exam_return)
        helper = src.find("function selectedAssignmentIsExam() {")
        self.assertGreater(helper, -1)
        self.assertLess(helper, fn_at)
        self.assertIn(
            "return normalizeAssignmentType(opt.getAttribute('data-assignment-type')) === 'exam';",
            src,
        )

    def test_exam_skips_blank_homework_keystroke_and_cell_lock(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        key_at = src.find("function handleGradeCellKeydown(e, cell) {")
        self.assertGreater(key_at, -1)
        key_end = src.find("\nfunction ", key_at + 1)
        self.assertGreater(key_end, key_at)
        key = src[key_at:key_end]
        self.assertIn(
            "wantsGrade !== 'A' && !selectedAssignmentIsExam() && !studentHasRecordedHwScore(hwScoresMap, cell.dataset.studentId)",
            key,
        )
        lock_at = src.find("function applyHwGradeLockForStudent(studentId) {")
        self.assertGreater(lock_at, -1)
        lock_end = src.find("\nfunction ", lock_at + 1)
        self.assertGreater(lock_end, lock_at)
        lock = src[lock_at:lock_end]
        exam_at = lock.find("if (selectedAssignmentIsExam()) {")
        self.assertGreater(exam_at, -1)
        exam_body = lock[exam_at:]
        self.assertIn("cell.classList.remove('hw-lock-no-score');", exam_body)
        self.assertIn("cell.removeAttribute('title');", exam_body)
        self.assertLess(exam_body.find("return;"), exam_body.find("const recorded"))

    def test_exam_hides_pass_control_and_posts_assignment_id(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        sync_at = src.find("function syncHomeworkPassControl() {")
        self.assertGreater(sync_at, -1)
        sync_end = src.find("\nfunction ", sync_at + 1)
        self.assertGreater(sync_end, sync_at)
        sync = src[sync_at:sync_end]
        self.assertIn("const hide = selectedAssignmentIsExam();", sync)
        self.assertIn("label.classList.toggle('hidden', hide);", sync)
        filt = src.find("function filterByAssignment() {")
        self.assertGreater(filt, -1)
        filt_body = src[filt:filt + 180]
        self.assertIn("syncHomeworkPassControl();", filt_body)
        empty = src.find("if (visibleCount === 0) {")
        self.assertGreater(empty, -1)
        empty_body = src[empty:empty + 160]
        self.assertIn("syncHomeworkPassControl();", empty_body)
        use_at = src.find("'/use_pass'")
        self.assertGreater(use_at, -1)
        use_body = src[use_at:use_at + 420]
        self.assertIn("assignment_id: getActiveAssignmentId()", use_body)
        self.assertNotIn("JSON.stringify({ student_id: studentId })", use_body)


class _PassScopeQuery:
    def __init__(self, table, store, updates):
        self.table = table
        self.store = store
        self.updates = updates
        self.filters = []
        self.op = "select"
        self.payload = None
        self.limit_n = None

    def select(self, *_args, **_kwargs):
        self.op = "select"
        return self

    def insert(self, row):
        self.op = "insert"
        self.payload = row
        return self

    def update(self, row):
        self.op = "update"
        self.payload = row
        return self

    def upsert(self, rows, **_kwargs):
        self.op = "upsert"
        self.payload = rows
        return self

    def eq(self, column, value):
        self.filters.append(("eq", column, value))
        return self

    def in_(self, column, values):
        self.filters.append(("in", column, list(values)))
        return self

    def limit(self, count):
        self.limit_n = count
        return self

    def _matches(self, row):
        for kind, column, value in self.filters:
            if kind == "eq" and row.get(column) != value:
                return False
            if kind == "in" and row.get(column) not in value:
                return False
        return True

    def execute(self):
        rows = [
            row for row in self.store.setdefault(self.table, [])
            if self._matches(row)
        ]
        if self.limit_n is not None:
            rows = rows[:self.limit_n]
        if self.op == "update":
            self.updates.append({
                "table": self.table,
                "op": "update",
                "payload": dict(self.payload),
                "filters": list(self.filters),
            })
            for row in rows:
                row.update(self.payload)
            return unittest.mock.MagicMock(data=[])
        if self.op in ("upsert", "insert"):
            self.updates.append({
                "table": self.table,
                "op": self.op,
                "payload": self.payload,
                "filters": list(self.filters),
            })
            return unittest.mock.MagicMock(data=[])
        return unittest.mock.MagicMock(data=[dict(row) for row in rows])


class _PassScopeAdmin:
    def __init__(self, store, updates, calls):
        self.store = store
        self.updates = updates
        self.calls = calls

    def table(self, name):
        self.calls.append(name)
        return _PassScopeQuery(name, self.store, self.updates)


class TestPassScope(unittest.TestCase):
    def _grade(self, student, lo_id, assignment, letter, counts, promoted=None, modified_by="inst-original"):
        return {
            "student_id": student,
            "learning_objective_id": lo_id,
            "assignment_id": assignment,
            "top_score": letter,
            "counts_for_mastery": counts,
            "promoted_by_pass": promoted,
            "last_modified_by": modified_by,
        }

    @contextmanager
    def _patch(self, fp, rows, updates, group, calls=None, passes=None):
        if calls is None:
            calls = []
        assignments = []
        for label, ids in group.items():
            for aid in ids:
                assignments.append({
                    "id": aid,
                    "class_id": "class-1",
                    "homework_group": label,
                })
        store = {
            "assignments": assignments,
            "grades": rows,
            "free_passes": list(passes or []),
            "homework_scores": [],
        }
        admin = _PassScopeAdmin(store, updates, calls)

        def _ids_for_old_lookup(_class_id):
            return [
                row["learning_objective_id"]
                for row in rows
                if row.get("learning_objective_id")
            ]

        with unittest.mock.patch.object(fp, "supabase_admin", admin), \
                unittest.mock.patch.object(
                    Course,
                    "get_all_lo_ids_for_class",
                    side_effect=_ids_for_old_lookup,
                ):
            yield admin

    def test_scope_students_letters_legacy_and_flag_only_write(self):
        from app.helpers import free_passes as fp
        rows = [
            self._grade("s1", "lo-a", "asg-pass", "M", False),
            self._grade("s1", "lo-b", "asg-other", "M", False),
            self._grade("s1", "lo-c", "asg-share", "MR", False),
            self._grade("s2", "lo-a", "asg-pass", "M", False),
            self._grade("s1", "lo-d", "asg-pass", "M", True),
            self._grade("s1", "lo-e", "asg-pass", "R", False),
            self._grade("s1", "lo-f", None, "M", False),
        ]
        updates = []
        with self._patch(fp, rows, updates, {"HW 1": ["asg-pass", "asg-share"], "HW 2": ["asg-other"]}):
            n = fp._promote_non_counting_masteries_for_student("class-1", "s1", "asg-pass")
        self.assertEqual(n, 2)
        promoted_ids = {row["learning_objective_id"] for row in rows if row["promoted_by_pass"] is True}
        self.assertIn("lo-a", promoted_ids)
        self.assertNotIn("lo-b", promoted_ids)
        self.assertIn("lo-c", promoted_ids)
        self.assertNotIn("lo-f", promoted_ids)
        other_student = [row for row in rows if row["student_id"] == "s2"][0]
        self.assertFalse(other_student["counts_for_mastery"])
        self.assertIsNone(other_student["promoted_by_pass"])
        already = [row for row in rows if row["learning_objective_id"] == "lo-d"][0]
        self.assertTrue(already["counts_for_mastery"])
        self.assertIsNone(already["promoted_by_pass"])
        letter_r = [row for row in rows if row["learning_objective_id"] == "lo-e"][0]
        self.assertEqual(letter_r["top_score"], "R")
        self.assertFalse(letter_r["counts_for_mastery"])
        legacy = [row for row in rows if row["assignment_id"] is None]
        self.assertEqual(len(legacy), 1)
        self.assertFalse(legacy[0]["counts_for_mastery"])
        self.assertEqual(len([row for row in rows if row["learning_objective_id"] == "lo-f"]), 1)
        self.assertEqual(updates[0]["op"], "update")
        self.assertEqual(updates[0]["payload"], {"counts_for_mastery": True, "promoted_by_pass": True})
        self.assertNotIn("top_score", updates[0]["payload"])
        self.assertNotIn("last_modified_by", updates[0]["payload"])
        self.assertEqual(rows[0]["top_score"], "M")
        self.assertEqual(rows[0]["last_modified_by"], "inst-original")

    def test_untick_demotes_only_marked_rows_and_a_second_tick_counts(self):
        from app.helpers import free_passes as fp
        rows = [
            self._grade("s1", "lo-a", "asg-pass", "M", False),
            self._grade("s1", "lo-d", "asg-pass", "M", True),
        ]
        updates = []
        with self._patch(fp, rows, updates, {"HW 1": ["asg-pass"]}):
            fp._promote_non_counting_masteries_for_student("class-1", "s1", "asg-pass")
            demoted = fp._demote_pass_promoted_masteries_for_student("class-1", "s1", "asg-pass")
        self.assertEqual(demoted, ["lo-a"])
        red = [row for row in rows if row["learning_objective_id"] == "lo-a"][0]
        kept = [row for row in rows if row["learning_objective_id"] == "lo-d"][0]
        self.assertFalse(red["counts_for_mastery"])
        self.assertIsNone(red["promoted_by_pass"])
        self.assertTrue(kept["counts_for_mastery"])
        self.assertIsNone(kept["promoted_by_pass"])
        self.assertEqual(red["top_score"], "M")
        self.assertEqual(red["last_modified_by"], "inst-original")
        snapshot = [dict(row) for row in rows]
        with self._patch(fp, rows, updates, {"HW 1": ["asg-pass"]}):
            n = fp._demote_pass_promoted_masteries_for_student("class-1", "s1", "asg-pass")
        self.assertEqual(n, [])
        self.assertEqual(rows, snapshot)
        with self._patch(fp, rows, updates, {"HW 1": ["asg-pass"]}):
            fp._promote_non_counting_masteries_for_student("class-1", "s1", "asg-pass")
            fp._demote_pass_promoted_masteries_for_student("class-1", "s1", "asg-pass")
            fp._promote_non_counting_masteries_for_student("class-1", "s1", "asg-pass")
        again = [row for row in rows if row["learning_objective_id"] == "lo-a"][0]
        self.assertTrue(again["counts_for_mastery"])
        self.assertTrue(again["promoted_by_pass"])

    def test_spaced_label_promotes_both_assignments_and_demotes_only_pass_rows(self):
        from app.helpers import free_passes as fp
        rows = [
            self._grade("s1", "lo-plain", "asg-plain", "M", False),
            self._grade("s1", "lo-spaced", "asg-spaced", "MR", False),
            self._grade("s1", "lo-kept", "asg-plain", "M", True),
            self._grade("s1", "lo-other", "asg-other", "M", False),
        ]
        updates = []
        groups = {
            "Quiz 1": ["asg-plain"],
            "Quiz  1": ["asg-spaced"],
            "Other": ["asg-other"],
        }
        with self._patch(fp, rows, updates, groups):
            promoted = fp._promote_non_counting_masteries_for_student(
                "class-1", "s1", "asg-plain"
            )
        self.assertEqual(promoted, 2)
        by_lo = {row["learning_objective_id"]: row for row in rows}
        self.assertTrue(by_lo["lo-plain"]["counts_for_mastery"])
        self.assertTrue(by_lo["lo-plain"]["promoted_by_pass"])
        self.assertTrue(by_lo["lo-spaced"]["counts_for_mastery"])
        self.assertTrue(by_lo["lo-spaced"]["promoted_by_pass"])
        self.assertTrue(by_lo["lo-kept"]["counts_for_mastery"])
        self.assertIsNone(by_lo["lo-kept"]["promoted_by_pass"])
        self.assertFalse(by_lo["lo-other"]["counts_for_mastery"])
        self.assertIsNone(by_lo["lo-other"]["promoted_by_pass"])
        with self._patch(fp, rows, updates, groups):
            demoted = fp._demote_pass_promoted_masteries_for_student(
                "class-1", "s1", "asg-plain"
            )
        self.assertEqual(demoted, ["lo-plain"])
        self.assertFalse(by_lo["lo-plain"]["counts_for_mastery"])
        self.assertIsNone(by_lo["lo-plain"]["promoted_by_pass"])
        self.assertTrue(by_lo["lo-spaced"]["counts_for_mastery"])
        self.assertTrue(by_lo["lo-spaced"]["promoted_by_pass"])
        self.assertTrue(by_lo["lo-kept"]["counts_for_mastery"])
        self.assertIsNone(by_lo["lo-kept"]["promoted_by_pass"])
        self.assertFalse(by_lo["lo-other"]["counts_for_mastery"])

    def test_demote_leaves_a_pass_promoted_mr_counting(self):
        from app.helpers import free_passes as fp
        rows = [
            self._grade("s1", "lo-m", "asg-pass", "M", True, promoted=True),
            self._grade("s1", "lo-mr", "asg-pass", "MR", True, promoted=True),
        ]
        updates = []
        with self._patch(fp, rows, updates, {"HW 1": ["asg-pass"]}):
            demoted = fp._demote_pass_promoted_masteries_for_student("class-1", "s1", "asg-pass")
        self.assertEqual(demoted, ["lo-m"])
        by_lo = {row["learning_objective_id"]: row for row in rows}
        self.assertFalse(by_lo["lo-m"]["counts_for_mastery"])
        self.assertIsNone(by_lo["lo-m"]["promoted_by_pass"])
        self.assertTrue(by_lo["lo-mr"]["counts_for_mastery"])
        self.assertTrue(by_lo["lo-mr"]["promoted_by_pass"])
        self.assertEqual(by_lo["lo-mr"]["top_score"], "MR")

    def test_blank_homework_group_returns_only_itself_and_skips_the_sibling_query(self):
        from app.helpers import free_passes as fp
        calls = []
        with self._patch(fp, [], [], {"": ["asg-1"]}, calls=calls):
            ids = fp._assignment_ids_sharing_homework_group("class-1", "asg-1")
        self.assertEqual(ids, ["asg-1"])
        self.assertEqual(calls.count("assignments"), 1)


class TestDoubleSpacedHomeworkGroupImport(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_import_writes_collapsed_key_and_the_read_returns_it(self):
        from app.routes import grading as r
        from app import models

        store = {
            "assignments": [{
                "id": "asg-1",
                "class_id": "c1",
                "homework_group": "Quiz  1",
            }],
            "enrollments": [{
                "class_id": "c1",
                "student_id": "stu-1",
                "profiles": {"id": "stu-1", "full_name": "Ada, Ann"},
            }],
            "learning_objectives": [],
            "assignment_objectives": [],
            "grades": [],
            "homework_scores": [],
        }
        writes = []

        class _Query:
            def __init__(self, table):
                self.table = table
                self.filters = []
                self.op = "select"
                self.payload = None
                self.limit_n = None
                self.window = None
                self.order_col = None

            def select(self, *_args, **_kwargs):
                return self

            def eq(self, column, value):
                self.filters.append(("eq", column, value))
                return self

            def in_(self, column, values):
                self.filters.append(("in", column, list(values)))
                return self

            def is_(self, column, value):
                self.filters.append(("is", column, value))
                return self

            def limit(self, count):
                self.limit_n = count
                return self

            def order(self, column, desc=False):
                self.order_col = (column, desc)
                return self

            def range(self, start, end):
                self.window = (start, end)
                return self

            def insert(self, rows):
                self.op = "insert"
                self.payload = rows
                return self

            def upsert(self, rows, **_kwargs):
                self.op = "upsert"
                self.payload = rows
                return self

            def _matches(self, row):
                for kind, column, value in self.filters:
                    if kind == "eq" and row.get(column) != value:
                        return False
                    if kind == "in" and row.get(column) not in value:
                        return False
                    if kind == "is" and row.get(column) is not value:
                        return False
                return True

            def execute(self):
                rows = [
                    row for row in store.setdefault(self.table, [])
                    if self._matches(row)
                ]
                if self.order_col:
                    column, desc = self.order_col
                    rows = sorted(
                        rows,
                        key=lambda row: str(row.get(column)),
                        reverse=desc,
                    )
                if self.window:
                    start, end = self.window
                    rows = rows[start:end + 1]
                if self.limit_n is not None:
                    rows = rows[:self.limit_n]
                if self.op == "upsert":
                    payload = self.payload if isinstance(self.payload, list) else [self.payload]
                    copied = [dict(item) for item in payload]
                    writes.extend(copied)
                    store.setdefault(self.table, []).extend(copied)
                    return MagicMock(data=copied)
                return MagicMock(data=[dict(row) for row in rows])

        class _Admin:
            def table(self, name):
                return _Query(name)

        admin = _Admin()
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst-1"
            sess["csrf_token"] = "test-csrf"
        with unittest.mock.patch("app.helpers.rate_limit._rate_limit", return_value=True), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(r, "supabase_admin", admin), \
                unittest.mock.patch.object(models, "supabase_admin", admin), \
                unittest.mock.patch("app.helpers.lo_import.supabase_admin", admin):
            response = self.client.post(
                "/api/import-grades",
                json={
                    "class_id": "c1",
                    "assignment_id": "asg-1",
                    "students": [{
                        "name": "Ada, Ann",
                        "grades": {},
                        "homework_pct": "90",
                    }],
                    "learning_objectives": [],
                },
                headers={"X-CSRF-Token": "test-csrf"},
            )
            self.assertEqual(response.status_code, 200, response.get_json())
            hw_writes = [row for row in writes if row.get("homework_group") == "Quiz 1"]
            self.assertEqual(len(hw_writes), 1)
            self.assertEqual(hw_writes[0]["score_pct"], 90)
            self.assertEqual(
                [row for row in writes if row.get("assignment_id") == "asg-1"],
                [{
                    "student_id": "stu-1",
                    "class_id": "c1",
                    "assignment_id": "asg-1",
                    "score_pct": 90,
                }],
            )
            scores, _prev = Homework.load_hw_score_and_prev_maps(
                "c1",
                "asg-1",
                {"id": "asg-1", "homework_group": "Quiz  1"},
            )
        self.assertEqual(scores.get("stu-1"), 90)


class TestHwPassPromotesNonCountingMasteries(unittest.TestCase):
    """save_hw_percentage with score=-1 flips non-counting M/MR to counting."""

    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_hw_pass_promotes_non_counting_masteries(self):
        from app.helpers import free_passes as fp
        from app.routes import grading as r

        rows = [{
            "student_id": "stu-1",
            "learning_objective_id": "lo-x",
            "assignment_id": "asg-1",
            "top_score": "M",
            "counts_for_mastery": False,
            "promoted_by_pass": None,
            "last_modified_by": "inst-original",
        }]
        updates = []
        scope = TestPassScope()
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        with scope._patch(fp, rows, updates, {"": ["asg-1"]}) as admin, \
                unittest.mock.patch.object(r, "supabase_admin", admin), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_student_enrolled_in_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(
                    Homework,
                    "resolve_hw_group_storage_key",
                    return_value="hw-g1",
                ):
            rv = self.client.post(
                "/api/class/class-1/save-hw-percentage",
                json={
                    "student_id": "stu-1",
                    "score": -1,
                    "assignment_id": "asg-1",
                },
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        body = rv.get_json()
        self.assertTrue(body.get("success"))
        self.assertEqual(body.get("promoted_masteries"), 1)
        grade_writes = [item for item in updates if item["table"] == "grades"]
        self.assertEqual(len(grade_writes), 1)
        self.assertEqual(grade_writes[0]["op"], "update")
        self.assertEqual(
            grade_writes[0]["payload"],
            {"counts_for_mastery": True, "promoted_by_pass": True},
        )
        self.assertNotIn("top_score", grade_writes[0]["payload"])
        self.assertNotIn("last_modified_by", grade_writes[0]["payload"])
        self.assertEqual(rows[0]["top_score"], "M")
        self.assertEqual(rows[0]["last_modified_by"], "inst-original")
        self.assertTrue(rows[0]["counts_for_mastery"])
        self.assertTrue(rows[0]["promoted_by_pass"])

    def test_pass_with_assignment_id_promotes_and_missing_or_empty_id_returns_400(self):
        from app.routes import grading as r

        captured = []
        promote = MagicMock(return_value=3)

        def make_query(table_name):
            query = MagicMock()
            if table_name == "homework_scores":
                def upsert(rows, **kwargs):
                    captured.extend(rows)
                    return MagicMock(execute=MagicMock(return_value=MagicMock()))
                query.upsert.side_effect = upsert
            return query

        sa = MagicMock()
        sa.table.side_effect = make_query
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        headers = {"X-CSRF-Token": "test-csrf"}
        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_student_enrolled_in_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(
                    r, "_promote_non_counting_masteries_for_student", promote
                ), \
                unittest.mock.patch.object(
                    Homework, "resolve_hw_group_storage_key", return_value="hw-g1"
                ) as resolve:
            with self.subTest("with assignment id"):
                rv = self.client.post(
                    "/api/class/class-1/save-hw-percentage",
                    json={"student_id": "stu-1", "score": -1, "assignment_id": "asg-1"},
                    headers=headers,
                )
                self.assertEqual(rv.status_code, 200, rv.get_json())
                self.assertEqual(rv.get_json().get("promoted_masteries"), 3)
                promote.assert_called_once_with("class-1", "stu-1", "asg-1")
                self.assertEqual(captured[-1]["score_pct"], -1)
                self.assertEqual(captured[-1]["homework_group"], "hw-g1")
            with self.subTest("missing assignment id"):
                promote.reset_mock()
                resolve.reset_mock()
                before = len(captured)
                rv = self.client.post(
                    "/api/class/class-1/save-hw-percentage",
                    json={
                        "student_id": "stu-1",
                        "score": -1,
                        "homework_group": "HW 1",
                    },
                    headers=headers,
                )
                self.assertEqual(rv.status_code, 400, rv.get_json())
                promote.assert_not_called()
                resolve.assert_not_called()
                self.assertEqual(len(captured), before)
            with self.subTest("blank assignment id"):
                promote.reset_mock()
                resolve.reset_mock()
                before = len(captured)
                rv = self.client.post(
                    "/api/class/class-1/save-hw-percentage",
                    json={
                        "student_id": "stu-1",
                        "score": -1,
                        "assignment_id": "",
                        "homework_group": "HW 1",
                    },
                    headers=headers,
                )
                self.assertEqual(rv.status_code, 400, rv.get_json())
                promote.assert_not_called()
                resolve.assert_not_called()
                self.assertEqual(len(captured), before)

    def test_typed_score_does_not_write_previous_or_shift(self):
        from app.routes import grading as r

        captured = []

        def make_query(table_name):
            q = MagicMock()
            if table_name == "homework_scores":
                def upsert(rows, **kwargs):
                    captured.extend(rows)
                    return MagicMock(execute=MagicMock(return_value=MagicMock()))
                q.upsert.side_effect = upsert
            return q

        sa = MagicMock()
        sa.table.side_effect = make_query

        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"

        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(
                    r, "_student_enrolled_in_class", return_value=True
                ), \
                unittest.mock.patch.object(
                    r, "_assignment_belongs_to_class", return_value=True
                ), \
                unittest.mock.patch.object(
                    Homework,
                    "resolve_hw_group_storage_key",
                    return_value="hw-g1",
                ), \
                unittest.mock.patch.object(Homework, "decide_hw_score_update") as decide:
            rv = self.client.post(
                "/api/class/class-1/save-hw-percentage",
                json={
                    "student_id": "stu-1",
                    "score": 91,
                    "assignment_id": "asg-1",
                    "prev_score_pct": 1,
                },
                headers={"X-CSRF-Token": "test-csrf"},
            )

        self.assertEqual(rv.status_code, 200)
        self.assertTrue(rv.get_json().get("success"))
        decide.assert_not_called()
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["score_pct"], 91)
        self.assertNotIn("prev_score_pct", captured[0])

    def test_exam_pass_score_is_refused_and_a_number_still_saves(self):
        from app.routes import grading as r

        store = {
            "assignments": [
                {"id": "asg-exam", "class_id": "class-1", "assignment_type": "exam"},
                {"id": "asg-ok", "class_id": "class-1", "assignment_type": "project"},
            ]
        }

        class _Query:
            def __init__(self, table, captured, log):
                self.table = table
                self.captured = captured
                self.log = log
                self.op = "select"
                self.payload = None
                self.filters = []

            def select(self, *_args, **_kwargs):
                self.op = "select"
                return self

            def eq(self, column, value):
                self.filters.append((column, value))
                return self

            def limit(self, _count):
                return self

            def upsert(self, rows, **_kwargs):
                self.op = "upsert"
                self.payload = rows
                return self

            def execute(self):
                self.log.append({"table": self.table, "op": self.op})
                if self.op == "upsert":
                    self.captured.extend(self.payload)
                    return MagicMock(data=[])
                rows = []
                for row in store.get(self.table, []):
                    if all(row.get(column) == value for column, value in self.filters):
                        rows.append(dict(row))
                return MagicMock(data=rows)

        def post(score, assignment_id):
            captured = []
            log = []
            promote = MagicMock(return_value=4)
            sa = MagicMock()
            sa.table.side_effect = lambda name: _Query(name, captured, log)
            with self.client.session_transaction() as sess:
                sess["user_id"] = "inst1"
                sess["csrf_token"] = "test-csrf"
            with unittest.mock.patch.object(r, "supabase_admin", sa), \
                    unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(r, "_student_enrolled_in_class", return_value=True), \
                    unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                    unittest.mock.patch.object(
                        r, "_promote_non_counting_masteries_for_student", promote
                    ), \
                    unittest.mock.patch.object(
                        Homework, "resolve_hw_group_storage_key", return_value="hw-g1"
                    ) as resolve:
                rv = self.client.post(
                    "/api/class/class-1/save-hw-percentage",
                    json={
                        "student_id": "stu-1",
                        "score": score,
                        "assignment_id": assignment_id,
                    },
                    headers={"X-CSRF-Token": "test-csrf"},
                )
            return rv, captured, log, promote, resolve

        rv, captured, log, promote, resolve = post(-1, "asg-exam")
        self.assertEqual(rv.status_code, 400, rv.get_json())
        self.assertEqual(
            rv.get_json().get("error"),
            "Homework passes cannot be used on an exam.",
        )
        self.assertEqual(captured, [])
        self.assertFalse(any(entry["op"] == "upsert" for entry in log))
        promote.assert_not_called()
        resolve.assert_not_called()

        rv, captured, _log, promote, resolve = post(40, "asg-exam")
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertTrue(rv.get_json().get("success"))
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["score_pct"], 40)
        self.assertEqual(captured[0]["homework_group"], "hw-g1")
        promote.assert_not_called()
        resolve.assert_called_once()

        rv, captured, _log, promote, _resolve = post(-1, "asg-ok")
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertEqual(rv.get_json().get("promoted_masteries"), 4)
        self.assertEqual(captured[-1]["score_pct"], -1)
        promote.assert_called_once_with("class-1", "stu-1", "asg-ok")



class _GradesApiQuery:
    def __init__(self, rows, calls, table):
        self._rows = [dict(row) for row in rows]
        self._calls = calls
        self._table = table
        self._order = None
        self._window = None
        self._filters = []

    def select(self, *args, **kwargs):
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        self._rows = [row for row in self._rows if row.get(col) == val]
        return self

    def is_(self, col, val):
        self._filters.append(("is", col, val))
        if val is None:
            self._rows = [row for row in self._rows if row.get(col) is None]
        else:
            self._rows = [row for row in self._rows if row.get(col) is val]
        return self

    def in_(self, col, values):
        self._filters.append(("in", col, list(values)))
        allowed = set(values)
        self._rows = [row for row in self._rows if row.get(col) in allowed]
        return self

    def limit(self, count):
        self._rows = self._rows[:count]
        return self

    def order(self, column, desc=False):
        self._order = (column, desc)
        return self

    def range(self, start, end):
        self._window = (start, end)
        return self

    def execute(self):
        self._calls.append({"table": self._table, "filters": list(self._filters)})
        rows = list(self._rows)
        if self._order:
            column, desc = self._order
            rows.sort(
                key=lambda row: (row.get(column) is None, str(row.get(column))),
                reverse=desc,
            )
        if self._window:
            start, end = self._window
            rows = rows[start:end + 1]
        result = unittest.mock.MagicMock()
        result.data = rows
        return result


def _grades_api_client(store, calls):
    admin = unittest.mock.MagicMock()

    def table(name):
        return _GradesApiQuery(store.get(name, []), calls, name)

    admin.table.side_effect = table
    return admin


class TestAssignmentGradesResponse(unittest.TestCase):
    CLASS_ID = "class-grades"
    LINKED = "asg-linked"
    SIB_A = "asg-sib-a"
    SIB_B = "asg-sib-b"
    NO_LINK = "asg-nolink"
    NO_GROUP = "asg-nogroup"
    LO_LINK = "lo-link"
    LO_CLASS = "lo-class"
    LO_OTHER = "lo-other"
    STU_IN = "stu-in"
    STU_OUT = "stu-out"
    STU_LEGACY = "stu-legacy"
    STU_BLANK = "stu-blank"
    STU_SIB = "stu-sib"
    STU_PASS = "stu-pass"
    STU_LOW = "stu-low"
    STU_MARK = "stu-mark"

    def _store(self):
        return {
            "assignments": [
                {"id": self.LINKED, "class_id": self.CLASS_ID, "homework_group": "HW 1", "assignment_type": "exam"},
                {"id": self.SIB_A, "class_id": self.CLASS_ID, "homework_group": "HW 1", "assignment_type": "mastery_opp"},
                {"id": self.SIB_B, "class_id": self.CLASS_ID, "homework_group": "HW 1", "assignment_type": "mastery_opp"},
                {"id": self.NO_LINK, "class_id": self.CLASS_ID, "homework_group": "", "assignment_type": "mastery_opp"},
                {"id": self.NO_GROUP, "class_id": self.CLASS_ID, "homework_group": None, "assignment_type": "project"},
            ],
            "assignment_objectives": [
                {"assignment_id": self.LINKED, "learning_objective_id": self.LO_LINK},
                {"assignment_id": self.NO_GROUP, "learning_objective_id": self.LO_LINK},
            ],
            "learning_objectives": [
                {"id": self.LO_LINK, "class_id": self.CLASS_ID},
                {"id": self.LO_CLASS, "class_id": self.CLASS_ID},
                {"id": self.LO_OTHER, "class_id": "class-other"},
            ],
            "grades": [
                {"student_id": self.STU_IN, "learning_objective_id": self.LO_LINK, "top_score": "M", "counts_for_mastery": True, "assignment_id": self.LINKED},
                {"student_id": self.STU_IN, "learning_objective_id": self.LO_LINK, "top_score": "R", "counts_for_mastery": False, "assignment_id": None},
                {"student_id": self.STU_OUT, "learning_objective_id": self.LO_LINK, "top_score": "P", "counts_for_mastery": None, "assignment_id": self.LINKED},
                {"student_id": self.STU_LEGACY, "learning_objective_id": self.LO_LINK, "top_score": "X", "counts_for_mastery": False, "assignment_id": None},
                {"student_id": self.STU_BLANK, "learning_objective_id": self.LO_LINK, "top_score": "", "counts_for_mastery": False, "assignment_id": self.LINKED},
                {"student_id": self.STU_IN, "learning_objective_id": self.LO_CLASS, "top_score": "R", "counts_for_mastery": True, "assignment_id": None},
                {"student_id": self.STU_OUT, "learning_objective_id": self.LO_OTHER, "top_score": "M", "counts_for_mastery": True, "assignment_id": None},
                {"student_id": self.STU_IN, "learning_objective_id": self.LO_LINK, "top_score": "A", "counts_for_mastery": True, "assignment_id": self.NO_GROUP},
            ],
            "homework_scores": [
                {"id": "hs-1", "class_id": self.CLASS_ID, "student_id": self.STU_IN, "homework_group": self.SIB_A, "score_pct": 10, "prev_score_pct": 1},
                {"id": "hs-9", "class_id": self.CLASS_ID, "student_id": self.STU_IN, "homework_group": self.SIB_B, "score_pct": 99, "prev_score_pct": 98},
                {"id": "hs-2", "class_id": self.CLASS_ID, "student_id": self.STU_IN, "homework_group": "HW 1", "score_pct": 40, "prev_score_pct": 4},
                {"id": "hs-1b", "class_id": self.CLASS_ID, "student_id": self.STU_SIB, "homework_group": self.SIB_A, "score_pct": 11, "prev_score_pct": 8},
                {"id": "hs-9b", "class_id": self.CLASS_ID, "student_id": self.STU_SIB, "homework_group": self.SIB_B, "score_pct": 22, "prev_score_pct": 9},
                {"id": "hs-pass", "class_id": self.CLASS_ID, "student_id": self.STU_PASS, "homework_group": "HW 1", "score_pct": -1, "prev_score_pct": 5},
                {"id": "hs-low", "class_id": self.CLASS_ID, "student_id": self.STU_LOW, "homework_group": "HW 1", "score_pct": 64, "prev_score_pct": 64},
                {"id": "hs-mark", "class_id": self.CLASS_ID, "student_id": self.STU_MARK, "homework_group": "HW 1", "score_pct": 65, "prev_score_pct": None},
                {"id": "hs-nolink", "class_id": self.CLASS_ID, "student_id": self.STU_IN, "homework_group": self.NO_LINK, "score_pct": 70, "prev_score_pct": 3},
                {"id": "hs-nogroup", "class_id": self.CLASS_ID, "student_id": self.STU_IN, "homework_group": self.NO_GROUP, "score_pct": 80, "prev_score_pct": 7},
            ],
        }

    def _get(self, assignment_id, store=None):
        from app import models
        from app.routes import grading as r
        calls = []
        admin = _grades_api_client(self._store() if store is None else store, calls)
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst-1"
            sess["role"] = "instructor"
        with unittest.mock.patch.object(r, "supabase_admin", admin), \
                unittest.mock.patch.object(models, "supabase_admin", admin), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True):
            response = client.get(
                "/api/class/%s/assignment/%s/grades" % (self.CLASS_ID, assignment_id)
            )
        return response, calls

    def test_group_legacy_null_and_outsider(self):
        response, _calls = self._get(self.LINKED)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "success": True,
            "grades": {
                "%s|%s" % (self.STU_IN, self.LO_LINK): "M",
                "%s|%s" % (self.STU_OUT, self.LO_LINK): "P",
                "%s|%s" % (self.STU_LEGACY, self.LO_LINK): "X",
                "%s|%s" % (self.STU_BLANK, self.LO_LINK): "",
            },
            "has_assignment_grades": True,
            "counts_for_mastery_map": {
                "%s|%s" % (self.STU_IN, self.LO_LINK): True,
                "%s|%s" % (self.STU_OUT, self.LO_LINK): True,
                "%s|%s" % (self.STU_LEGACY, self.LO_LINK): False,
                "%s|%s" % (self.STU_BLANK, self.LO_LINK): False,
            },
            "hw_scores": {
                self.STU_IN: 40,
                self.STU_SIB: 22,
                self.STU_PASS: -1,
                self.STU_LOW: 64,
                self.STU_MARK: 65,
            },
            "hw_prev_scores": {
                self.STU_IN: 4,
                self.STU_SIB: 9,
                self.STU_PASS: 5,
                self.STU_LOW: 64,
                self.STU_MARK: None,
            },
            "hw_snapshots": {},
            "revision_eligible": {
                self.STU_IN: False,
                self.STU_SIB: False,
                self.STU_PASS: True,
                self.STU_LOW: False,
                self.STU_MARK: True,
            },
            "assignment_type": "exam",
        })

    def test_no_objective_links_use_class_objectives(self):
        response, _calls = self._get(self.NO_LINK)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "success": True,
            "grades": {
                "%s|%s" % (self.STU_IN, self.LO_LINK): "R",
                "%s|%s" % (self.STU_IN, self.LO_CLASS): "R",
                "%s|%s" % (self.STU_LEGACY, self.LO_LINK): "X",
            },
            "has_assignment_grades": False,
            "counts_for_mastery_map": {
                "%s|%s" % (self.STU_IN, self.LO_LINK): False,
                "%s|%s" % (self.STU_IN, self.LO_CLASS): True,
                "%s|%s" % (self.STU_LEGACY, self.LO_LINK): False,
            },
            "hw_scores": {self.STU_IN: 70},
            "hw_prev_scores": {self.STU_IN: 3},
            "hw_snapshots": {},
            "revision_eligible": {self.STU_IN: True},
            "assignment_type": "mastery_opp",
        })

    def test_no_homework_group_uses_the_assignment_id(self):
        response, _calls = self._get(self.NO_GROUP)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "success": True,
            "grades": {
                "%s|%s" % (self.STU_IN, self.LO_LINK): "A",
                "%s|%s" % (self.STU_LEGACY, self.LO_LINK): "X",
            },
            "has_assignment_grades": True,
            "counts_for_mastery_map": {
                "%s|%s" % (self.STU_IN, self.LO_LINK): True,
                "%s|%s" % (self.STU_LEGACY, self.LO_LINK): False,
            },
            "hw_scores": {self.STU_IN: 80},
            "hw_prev_scores": {self.STU_IN: 7},
            "hw_snapshots": {},
            "revision_eligible": {self.STU_IN: True},
            "assignment_type": "project",
        })

    def test_group_fixture_reads_each_table_once_for_its_job(self):
        _response, calls = self._get(self.LINKED)
        self.assertEqual(
            [call["table"] for call in calls],
            [
                "assignments",
                "grades",
                "assignment_objectives",
                "grades",
                "assignment_hw_snapshots",
                "assignments",
                "homework_scores",
            ],
        )

    def test_no_group_fixture_skips_the_sibling_read(self):
        _response, calls = self._get(self.NO_GROUP)
        self.assertEqual(
            [call["table"] for call in calls],
            [
                "assignments",
                "grades",
                "assignment_objectives",
                "grades",
                "assignment_hw_snapshots",
                "homework_scores",
            ],
        )

    def test_snapshots_are_returned_for_exam_and_mastery_opp(self):
        store = self._store()
        store["assignment_hw_snapshots"] = [
            {
                "id": "snap-exam",
                "class_id": self.CLASS_ID,
                "student_id": self.STU_IN,
                "assignment_id": self.LINKED,
                "score_pct": 40,
            },
            {
                "id": "snap-opp",
                "class_id": self.CLASS_ID,
                "student_id": self.STU_IN,
                "assignment_id": self.SIB_A,
                "score_pct": 40,
            },
            {
                "id": "snap-other",
                "class_id": self.CLASS_ID,
                "student_id": self.STU_SIB,
                "assignment_id": self.SIB_B,
                "score_pct": 12,
            },
        ]
        exam, _exam_calls = self._get(self.LINKED, store)
        mastery, _mastery_calls = self._get(self.SIB_A, store)
        self.assertEqual(exam.status_code, 200)
        self.assertEqual(mastery.status_code, 200)
        self.assertEqual(exam.get_json()["assignment_type"], "exam")
        self.assertEqual(mastery.get_json()["assignment_type"], "mastery_opp")
        self.assertEqual(exam.get_json()["hw_snapshots"], {self.STU_IN: 40})
        self.assertEqual(mastery.get_json()["hw_snapshots"], {self.STU_IN: 40})


class TestImportRosterNameMatch(unittest.TestCase):
    def test_last_first_export_name_hits_stored_first_last(self):
        index = _enrolled_import_name_index([
            {"id": "stu-1", "full_name": "Doe, Jane"},
        ])
        self.assertEqual(_lookup_enrolled_import_student_id("Doe, Jane", index), "stu-1")
        self.assertEqual(_lookup_enrolled_import_student_id("Doe,Jane", index), "stu-1")
        self.assertIsNone(_lookup_enrolled_import_student_id("Jane Doe", index))
        self.assertIsNone(_lookup_enrolled_import_student_id("Nobody", index))

    def test_enrolled_doe_jane_matches_doe_comma_jane_without_a_space(self):
        index = _enrolled_import_name_index([
            {"id": "stu-1", "full_name": "Doe, Jane"},
        ])
        self.assertEqual(
            _lookup_enrolled_import_student_id("Doe,Jane", index),
            "stu-1",
        )

    def test_enrolled_doe_jane_does_not_match_jane_doe(self):
        index = _enrolled_import_name_index([
            {"id": "stu-1", "full_name": "Doe, Jane"},
        ])
        self.assertIsNone(_lookup_enrolled_import_student_id("Jane Doe", index))

    def _post_grade_import(
        self, students, enroll_rows, extra=None, lo_rows=None, learning_objectives=None,
        hw_map=None, existing_grades=None,
    ):
        from app import models
        from app.routes import grading as r
        if hw_map is None:
            hw_map = {}
        self.hw_upserts = []
        self.snapshot_kwargs = []
        if getattr(self, "snapshot_rows", None) is None:
            self.snapshot_rows = []
        if lo_rows is None:
            lo_rows = [{
                "id": "lo-1",
                "vendor_code": "D1",
                "description": None,
            }]
        if learning_objectives is None:
            learning_objectives = ["D1"]

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        writes = []
        grade_rows = []
        grades = MagicMock()

        def upsert_grades(rows, **kwargs):
            grade_rows.extend(rows)
            return grades

        grades.upsert.side_effect = upsert_grades
        grades.execute.return_value = MagicMock(data=[])
        stored_grades = list(existing_grades or [])
        grade_read = MagicMock()

        def read_grades():
            start = getattr(grade_read, "_page_start", None)
            if start is None:
                data = list(stored_grades)
            else:
                data = list(stored_grades)[start:grade_read._page_end + 1]
            return MagicMock(data=data)

        def remember_range(start, end):
            grade_read._page_start = start
            grade_read._page_end = end
            return grade_read

        grade_read.range.side_effect = remember_range
        grade_read.order.return_value = grade_read
        grade_read.eq.return_value = grade_read
        grade_read.in_.return_value = grade_read
        grade_read.execute.side_effect = read_grades
        grades.select.return_value = grade_read

        class _EnrollQuery:
            def __init__(self):
                self._class_id = None

            def select(self, *args, **kwargs):
                return self

            def eq(self, field, val):
                if field == "class_id":
                    self._class_id = val
                return self

            def insert(self, *args, **kwargs):
                writes.append("enrollments.insert")
                return self

            def upsert(self, *args, **kwargs):
                writes.append("enrollments.upsert")
                return self

            def execute(self):
                data = [
                    row for row in enroll_rows
                    if row.get("class_id") == self._class_id
                ]
                return MagicMock(data=data)

        def table(name):
            if name == "grades":
                return grades
            if name == "enrollments":
                return _EnrollQuery()
            if name == "homework_scores":
                query = MagicMock()

                def upsert_hw(rows, **kwargs):
                    self.hw_upserts.extend(rows if isinstance(rows, list) else [rows])
                    writes.append("homework_scores.upsert")
                    return query

                query.upsert.side_effect = upsert_hw
                query.delete.side_effect = lambda *a, **k: writes.append("homework_scores.delete") or query
                query.select.return_value = query
                query.eq.return_value = query
                query.in_.return_value = query
                query.execute.return_value = MagicMock(data=[])
                return query
            if name == "assignment_hw_snapshots":
                query = MagicMock()

                def upsert_snapshots(rows, **kwargs):
                    self.snapshot_kwargs.append(kwargs)
                    writes.append("assignment_hw_snapshots.upsert")
                    incoming = rows if isinstance(rows, list) else [rows]
                    for row in incoming:
                        key = (str(row["student_id"]), str(row["assignment_id"]))
                        already = any(
                            (str(existing["student_id"]), str(existing["assignment_id"])) == key
                            for existing in self.snapshot_rows
                        )
                        if kwargs.get("ignore_duplicates") and already:
                            continue
                        self.snapshot_rows = [
                            existing for existing in self.snapshot_rows
                            if (str(existing["student_id"]), str(existing["assignment_id"])) != key
                        ]
                        self.snapshot_rows.append(dict(row))
                    return query

                query.upsert.side_effect = upsert_snapshots
                query.execute.return_value = MagicMock(data=[])
                return query
            query = MagicMock()
            query.insert.side_effect = lambda *a, **k: writes.append(name + ".insert") or query
            query.upsert.side_effect = lambda *a, **k: writes.append(name + ".upsert") or query
            if name == "learning_objectives":
                query.select.return_value = query
                query.eq.return_value = query
                query.execute.return_value = MagicMock(data=lo_rows)
            elif name == "assignment_objectives":
                query.execute.return_value = MagicMock(data=[{
                    "learning_objective_id": "lo-1",
                }])
            else:
                query.execute.return_value = MagicMock(data=[])
            return query

        sa = MagicMock()
        sa.table.side_effect = table
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        payload = {
            "class_id": "class-a",
            "assignment_id": "asg-1",
            "students": students,
            "learning_objectives": learning_objectives,
        }
        if extra:
            payload.update(extra)
        with unittest.mock.patch("app.helpers.rate_limit._rate_limit", return_value=True), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(
                    Homework, "resolve_hw_group_storage_key", return_value="quiz-1"
                ), \
                unittest.mock.patch.object(
                    Homework, "get_hw_scores_map_for_assignment", return_value=hw_map
                ), \
                unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(models, "supabase_admin", sa), \
                unittest.mock.patch("app.helpers.lo_import.supabase_admin", sa):
            rv = client.post(
                "/api/import-grades",
                json=payload,
                headers={"X-CSRF-Token": "test-csrf"},
            )
        return rv, grades, writes, grade_rows

    def test_whitespace_only_objective_is_not_inserted(self):
        rv, _grades, writes, _grade_rows = self._post_grade_import(
            [],
            [],
            learning_objectives=["   ", ""],
        )
        self.assertEqual(rv.status_code, 200)
        self.assertTrue(rv.get_json()["success"])
        self.assertNotIn("learning_objectives.insert", writes)

    def test_same_name_enrolled_only_in_another_class_is_not_a_match(self):
        rv, grades, writes, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}}],
            [
                {
                    "student_id": "stu-b",
                    "class_id": "class-b",
                    "profiles": {"id": "stu-b", "full_name": "Doe, Jane"},
                },
                {
                    "student_id": "stu-a",
                    "class_id": "class-a",
                    "profiles": {"id": "stu-a", "full_name": "Smith, Alex"},
                },
            ],
        )
        self.assertEqual(rv.status_code, 409)
        self.assertEqual(rv.get_json(), {
            "success": False,
            "error": "Some names need confirmation",
            "unresolved_names": ["Doe, Jane"],
        })
        grades.insert.assert_not_called()
        grades.upsert.assert_not_called()
        self.assertEqual(grade_rows, [])
        self.assertEqual(writes, [])

    def test_two_enrolled_students_with_the_same_name_key_return_409(self):
        rv, grades, writes, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}}],
            [
                {
                    "student_id": "stu-1",
                    "class_id": "class-a",
                    "profiles": {"id": "stu-1", "full_name": "Doe, Jane"},
                },
                {
                    "student_id": "stu-2",
                    "class_id": "class-a",
                    "profiles": {"id": "stu-2", "full_name": "Doe,Jane"},
                },
            ],
        )
        self.assertEqual(rv.status_code, 409)
        self.assertEqual(
            rv.get_json(),
            {"error": "ambiguous_name", "name": "Doe, Jane"},
        )
        grades.insert.assert_not_called()
        grades.upsert.assert_not_called()
        self.assertEqual(grade_rows, [])
        self.assertEqual(writes, [])

    def test_unmatched_name_without_ignored_names_is_unresolved(self):
        rv, grades, writes, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "A"}}],
            [],
        )
        self.assertEqual(rv.status_code, 409)
        self.assertEqual(rv.get_json(), {
            "success": False,
            "error": "Some names need confirmation",
            "unresolved_names": ["Doe, Jane"],
        })
        grades.insert.assert_not_called()
        grades.upsert.assert_not_called()
        self.assertEqual(grade_rows, [])
        self.assertEqual(writes, [])

    def test_ignored_name_is_dropped_and_matched_name_is_imported(self):
        rv, grades, writes, grade_rows = self._post_grade_import(
            [
                {"name": "Doe, Jane", "grades": {"D1": "A"}},
                {"name": "Roe, Richard", "grades": {"D1": "A"}},
            ],
            [{
                "student_id": "stu-1",
                "class_id": "class-a",
                "profiles": {"id": "stu-1", "full_name": "Doe, Jane"},
            }],
            {"ignored_names": ["Roe,Richard"]},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual([row["student_id"] for row in grade_rows], ["stu-1"])
        self.assertEqual([row["top_score"] for row in grade_rows], ["A"])
        self.assertNotIn("profiles.insert", writes)
        self.assertNotIn("enrollments.insert", writes)
        self.assertNotIn("enrollment_attach_log.insert", writes)

    def test_matched_name_in_ignored_names_is_still_imported(self):
        rv, grades, writes, grade_rows = self._post_grade_import(
            [{"name": "Doe,Jane", "grades": {"D1": "A"}}],
            [{
                "student_id": "stu-1",
                "class_id": "class-a",
                "profiles": {"id": "stu-1", "full_name": "Doe, Jane"},
            }],
            {"ignored_names": ["Doe, Jane"]},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual([row["student_id"] for row in grade_rows], ["stu-1"])
        self.assertNotIn("profiles.insert", writes)
        self.assertNotIn("enrollments.insert", writes)

    def test_name_resolutions_field_does_not_resolve_an_unmatched_name(self):
        rv, grades, writes, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "A"}}],
            [],
            {"name_resolutions": {"doe, jane": {"action": "create"}}},
        )
        self.assertEqual(rv.status_code, 409)
        self.assertEqual(rv.get_json(), {
            "success": False,
            "error": "Some names need confirmation",
            "unresolved_names": ["Doe, Jane"],
        })
        grades.insert.assert_not_called()
        grades.upsert.assert_not_called()
        self.assertEqual(grade_rows, [])
        self.assertEqual(writes, [])

    def test_malformed_ignored_names_are_400(self):
        enrolled = [{
            "student_id": "stu-1",
            "class_id": "class-a",
            "profiles": {"id": "stu-1", "full_name": "Doe, Jane"},
        }]
        students = [{"name": "Doe, Jane", "grades": {"D1": "A"}}]
        cases = [
            "Doe, Jane",
            ["x"] * (MAX_IMPORT_ROWS + 1),
            [123],
            ["A" * 256],
        ]
        for ignored in cases:
            rv, grades, writes, grade_rows = self._post_grade_import(
                students,
                enrolled,
                {"ignored_names": ignored},
            )
            self.assertEqual(rv.status_code, 400)
            self.assertFalse(rv.get_json()["success"])
            grades.upsert.assert_not_called()
            self.assertEqual(grade_rows, [])
            self.assertNotIn("profiles.insert", writes)
            self.assertNotIn("enrollments.insert", writes)

    def test_same_grades_under_same_codes_ignore_column_order(self):
        enrolled = [{
            "student_id": "stu-1",
            "class_id": "class-a",
            "profiles": {"id": "stu-1", "full_name": "Doe, Jane"},
        }]
        los = [
            {"id": "lo-ao10", "vendor_code": "AO10", "description": None},
            {"id": "lo-ao2", "vendor_code": "AO2", "description": None},
        ]

        def assigned(rows):
            return sorted(
                (row["learning_objective_id"], row["top_score"]) for row in rows
            )

        rv_old, _, _, rows_old = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"AO10": "R", "AO2": "M"}, "homework_pct": "80"}],
            enrolled,
            lo_rows=los,
            learning_objectives=["AO10", "AO2"],
        )
        rv_new, _, _, rows_new = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"AO2": "M", "AO10": "R"}, "homework_pct": "80"}],
            enrolled,
            lo_rows=los,
            learning_objectives=["AO2", "AO10"],
        )
        self.assertEqual(rv_old.status_code, 200)
        self.assertEqual(rv_new.status_code, 200)
        self.assertEqual(assigned(rows_old), [("lo-ao10", "R"), ("lo-ao2", "M")])
        self.assertEqual(assigned(rows_old), assigned(rows_new))

    def _enrolled_jane(self):
        return [{
            "student_id": "stu-1",
            "class_id": "class-a",
            "profiles": {"id": "stu-1", "full_name": "Doe, Jane"},
        }]

    def test_import_does_not_insert_grade_change_log(self):
        rv, _, writes, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}}],
            self._enrolled_jane(),
            hw_map={"stu-1": 80},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertTrue(grade_rows)
        self.assertEqual(grade_rows[0]["last_modified_by"], "inst1")
        self.assertNotIn("grade_change_log.insert", writes)

    def test_first_import_sets_current_and_previous_equal(self):
        rv, _, writes, grade_rows = self._post_grade_import(
            [{
                "name": "Doe, Jane",
                "grades": {"D1": "M"},
                "homework_pct": "80",
                "prev_score_pct": 1,
            }],
            self._enrolled_jane(),
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(self.hw_upserts), 1)
        self.assertEqual(self.hw_upserts[0]["score_pct"], 80)
        self.assertEqual(self.hw_upserts[0]["prev_score_pct"], 80)
        self.assertEqual(grade_rows[0]["hw_score_at_entry"], 80)
        self.assertNotIn("homework_scores.delete", writes)

    def test_changed_import_moves_stored_current_into_previous(self):
        rv, _, _, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "90"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 70},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.hw_upserts[0]["score_pct"], 90)
        self.assertEqual(self.hw_upserts[0]["prev_score_pct"], 70)

    def test_identical_import_does_not_write(self):
        rv, _, writes, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "70"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 70},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.hw_upserts, [])
        self.assertNotIn("homework_scores.upsert", writes)
        self.assertEqual(self.snapshot_rows[0]["score_pct"], 70)

    def test_changed_live_score_leaves_the_first_snapshot(self):
        enrolled = self._enrolled_jane()
        first, _, _, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "40"}],
            enrolled,
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.snapshot_rows[0]["score_pct"], 40)
        second, _, writes, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "90"}],
            enrolled,
            hw_map={"stu-1": 40},
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.hw_upserts[0]["score_pct"], 90)
        self.assertEqual(self.hw_upserts[0]["prev_score_pct"], 40)
        self.assertEqual(len(self.snapshot_rows), 1)
        self.assertEqual(self.snapshot_rows[0]["score_pct"], 40)
        self.assertEqual(self.snapshot_kwargs[-1]["ignore_duplicates"], True)
        self.assertEqual(
            self.snapshot_kwargs[-1]["on_conflict"],
            "student_id,assignment_id",
        )
        self.assertIn("assignment_hw_snapshots.upsert", writes)

    def test_blank_homework_cell_snapshots_the_stored_live_score(self):
        rv, _, writes, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "A"}, "homework_pct": None}],
            self._enrolled_jane(),
            hw_map={"stu-1": 70},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.hw_upserts, [])
        self.assertNotIn("homework_scores.upsert", writes)
        self.assertEqual(self.snapshot_rows, [{
            "student_id": "stu-1",
            "class_id": "class-a",
            "assignment_id": "asg-1",
            "score_pct": 70,
        }])

    def test_matched_student_without_a_live_score_writes_no_snapshot(self):
        rv, _, writes, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "A"}}],
            self._enrolled_jane(),
            hw_map={},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.snapshot_rows, [])
        self.assertNotIn("assignment_hw_snapshots.upsert", writes)

    def test_identical_reimport_keeps_the_snapshot_and_skips_the_live_write(self):
        enrolled = self._enrolled_jane()
        self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "80"}],
            enrolled,
        )
        rv, _, writes, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "80"}],
            enrolled,
            hw_map={"stu-1": 80},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.hw_upserts, [])
        self.assertNotIn("homework_scores.upsert", writes)
        self.assertEqual(self.snapshot_rows[0]["score_pct"], 80)

    def test_exam_and_mastery_opp_snapshots_are_written_the_same_way(self):
        import inspect
        from app.routes import grading as grading_routes
        read_src = inspect.getsource(Homework.get_assignment_hw_snapshot_map)
        write_src = inspect.getsource(Homework.upsert_assignment_hw_snapshots)
        import_src = inspect.getsource(grading_routes.api_import_grades)
        start = import_src.find("snapshot_rows = []")
        end = import_src.find("if assignment_id and to_clear_pairs")
        self.assertGreater(start, -1)
        self.assertGreater(end, start)
        for source in (read_src, write_src, import_src[start:end]):
            self.assertNotIn("assignment_type", source)
        student = [{
            "name": "Doe, Jane",
            "grades": {"D1": "A"},
            "homework_pct": "40",
        }]
        enrolled = self._enrolled_jane()
        for assignment_id in ("asg-exam", "asg-mastery"):
            rv, _, _, _ = self._post_grade_import(
                student,
                enrolled,
                extra={"assignment_id": assignment_id},
            )
            self.assertEqual(rv.status_code, 200, rv.get_json())
        by_assignment = {row["assignment_id"]: row for row in self.snapshot_rows}
        self.assertEqual(set(by_assignment), {"asg-exam", "asg-mastery"})
        exam_row = by_assignment["asg-exam"]
        mastery_row = by_assignment["asg-mastery"]
        self.assertEqual(exam_row["score_pct"], 40)
        self.assertEqual(mastery_row["score_pct"], 40)
        self.assertEqual(exam_row["student_id"], mastery_row["student_id"])
        self.assertEqual(exam_row["class_id"], mastery_row["class_id"])
        self.assertEqual(set(exam_row), set(mastery_row))

    def test_free_pass_score_is_stored_as_negative_one(self):
        rv, _, _, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "A"}, "homework_pct": "-1"}],
            self._enrolled_jane(),
        )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertEqual(self.hw_upserts[0]["score_pct"], -1)
        self.assertEqual(self.hw_upserts[0]["prev_score_pct"], -1)
        self.assertEqual(self.snapshot_rows, [{
            "student_id": "stu-1",
            "class_id": "class-a",
            "assignment_id": "asg-1",
            "score_pct": -1,
        }])
        self.assertIs(type(self.snapshot_rows[0]["score_pct"]), int)

    def test_stored_free_pass_is_snapshotted_when_the_cell_is_blank(self):
        rv, _, writes, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "A"}, "homework_pct": None}],
            self._enrolled_jane(),
            hw_map={"stu-1": -1},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.hw_upserts, [])
        self.assertNotIn("homework_scores.upsert", writes)
        self.assertEqual(self.snapshot_rows[0]["score_pct"], -1)

    def test_hw_percent_header_is_not_a_live_column(self):
        import subprocess
        self.assertFalse(Homework.is_import_sheet_hw_column("HW %"))
        self.assertTrue(Homework.is_import_sheet_hw_column("HW % (CUR)"))
        self.assertTrue(Homework.is_import_sheet_hw_column("HW %(CUR)"))
        self.assertTrue(Homework.is_import_sheet_hw_column("HW%(CUR)"))
        self.assertTrue(Homework.is_import_sheet_hw_column("HW % ( CUR )"))
        self.assertTrue(Homework.is_import_sheet_hw_column("HW CUR"))
        self.assertTrue(Homework.is_import_sheet_hw_column("HW"))
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        start = src.find("function isHwPrevHeader")
        end = src.find("// FILE UPLOAD HANDLING")
        script = src[start:end] + """
const cases = [
  ['HW', true, false],
  ['HW CUR', true, false],
  ['HW% (CUR)', true, false],
  ['HW %(CUR)', true, false],
  ['HW%(CUR)', true, false],
  ['HW % ( CUR )', true, false],
  ['HW % (CUR)', true, false],
  ['HW %', false, true],
  ['HW prev', false, true],
  ['HW%', true, false]
];
for (const row of cases) {
  if (isHomeworkHeader(row[0]) !== row[1] || isHwPrevHeader(row[0]) !== row[2]) {
    console.error(JSON.stringify(row));
    process.exit(1);
  }
}
const grades = { 'HW %': '40' };
Object.keys(grades).forEach(function (h) {
  if (isHwPrevHeader(h)) {
    delete grades[h];
    return;
  }
  if (!isHomeworkHeader(h)) return;
  grades.homework_pct = grades[h];
});
if (Object.prototype.hasOwnProperty.call(grades, 'homework_pct')) process.exit(1);
if (Object.prototype.hasOwnProperty.call(grades, 'HW %')) process.exit(1);
"""
        completed = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_reimport_of_new_export_keeps_live_score_and_snapshot(self):
        enrolled = self._enrolled_jane()
        first, _, _, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "80"}],
            enrolled,
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.snapshot_rows[0]["score_pct"], 80)
        exported = (
            "Assignment,Quiz 1\n"
            "Date,2026-08-20\n"
            "\n"
            "Student Name,HW %,HW % (CUR),D1\n"
            "\"Doe, Jane\",80,80,M\n"
        )
        payload, err = parse_blank_gradesheet_csv_text(exported, ["D1"])
        self.assertIsNone(err)
        self.assertEqual(payload["students"][0]["homework_pct"], "80")
        second, _, writes, _ = self._post_grade_import(
            payload["students"],
            enrolled,
            hw_map={"stu-1": 80},
        )
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(self.hw_upserts, [])
        self.assertNotIn("homework_scores.upsert", writes)
        self.assertEqual(self.snapshot_rows[0]["score_pct"], 80)

    def test_speed_grader_snapshot_cells_follow_the_selected_assignment(self):
        import subprocess
        js_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        html_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "templates", "classes", "class_speed_grader.html",
        )
        with open(js_path, encoding="utf-8") as handle:
            src = handle.read()
        with open(html_path, encoding="utf-8") as handle:
            html = handle.read()
        snapshot_at = html.find("data-hw-snapshot-col-header")
        live_at = html.find("data-hw-col-header")
        self.assertGreater(snapshot_at, html.find("<!-- Student col -->"))
        self.assertLess(snapshot_at, live_at)
        self.assertIn(">HW %</span>", html[snapshot_at:live_at])
        self.assertIn(">HW % (CUR)</span>", html[live_at:html.find("data-lo=", live_at)])
        cell = html[html.find("data-hw-snapshot-cell"):html.find("data-hw-cell")]
        self.assertNotIn("<input", cell)
        self.assertIn("Enter HW % (CUR) before grading. Absent (A) is still allowed.", src)
        self.assertIn("Enter HW % (CUR) before grading this student. Absent (A) is still allowed.", html)
        self.assertIn("fillHwSnapshotCells(data.hw_snapshots || {});", src)
        start = src.find("function normalizeStudentKeyForMap")
        end = src.find("function studentHasRecordedHwScore")
        filler = src[start:end]
        self.assertNotIn("assignment_type", filler)
        script = filler + r"""
function cell(id) {
  return {
    attrs: { 'data-student-id': id },
    text: '',
    html: '',
    getAttribute(name) { return this.attrs[name]; },
    set textContent(value) { this.text = String(value); this.html = this.text; },
    get textContent() { return this.text; },
    set innerHTML(value) { this.html = String(value); this.text = this.html.replace(/<[^>]+>/g, ''); },
    get innerHTML() { return this.html; },
    querySelector() { return null; }
  };
}
const cells = [cell('stu-1'), cell('stu-2')];
global.document = { querySelectorAll() { return cells; } };
fillHwSnapshotCells({ 'stu-1': 40 });
if (cells[0].textContent !== '40') process.exit(1);
if (cells[1].textContent !== '') process.exit(1);
if (cells[0].querySelector('input') !== null) process.exit(1);
fillHwSnapshotCells({ 'stu-2': -1 });
if (cells[0].textContent !== '') process.exit(1);
if (cells[1].textContent !== 'HW Pass') process.exit(1);
if (!cells[1].innerHTML.includes('bg-sky-600')) process.exit(1);
if (!cells[1].innerHTML.includes('text-white')) process.exit(1);
if (!cells[1].innerHTML.includes('title="Free pass used for this assignment"')) process.exit(1);
if (cells[1].querySelector('input') !== null) process.exit(1);
"""
        completed = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_reports_snapshot_text_is_blank_or_hw_pass(self):
        import subprocess
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_reports.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        start = src.find("const EXAM_HW_MIN")
        end = src.find("function _applyCountsForMasteryInScope")
        script = src[start:end] + r"""
function el(id) {
  return {
    attrs: { 'data-student-id': id },
    textContent: '',
    className: '',
    getAttribute(name) { return this.attrs[name]; }
  };
}
const cells = [el('stu-1'), el('stu-2')];
global.document = { querySelectorAll() { return cells; } };
_applyHwPrevScoresInScope('.hw-prev-score-display', { 'stu-1': 40, 'stu-2': -1 });
if (cells[0].textContent !== '40%') process.exit(1);
if (cells[1].textContent !== 'HW Pass') process.exit(1);
if (!cells[1].className.includes('bg-sky-600')) process.exit(1);
if (!cells[1].className.includes('text-white')) process.exit(1);
_applyHwPrevScoresInScope('.hw-prev-score-display', {});
if (cells[0].textContent !== '') process.exit(1);
if (cells[1].textContent !== '') process.exit(1);
_applyHwScoresInScope('.hw-score-display', {});
if (cells[0].textContent !== '\u2014') process.exit(1);
"""
        completed = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_pass_to_zero_keeps_stored_previous(self):
        rv, _, _, _ = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "A"}, "homework_pct": "0"}],
            self._enrolled_jane(),
            hw_map={"stu-1": -1},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.hw_upserts[0]["score_pct"], 0)
        self.assertEqual(self.hw_upserts[0]["prev_score_pct"], -1)

    def test_blank_hw_cell_does_not_delete_or_shift(self):
        rv, _, writes, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": None}],
            self._enrolled_jane(),
            hw_map={"stu-1": 80},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.hw_upserts, [])
        self.assertNotIn("homework_scores.delete", writes)
        self.assertEqual(grade_rows[0]["hw_score_at_entry"], 80)

    def test_import_i_keeps_stored_mastery_letter(self):
        los = [
            {"id": "lo-m", "vendor_code": "D1", "description": None},
            {"id": "lo-mr", "vendor_code": "D2", "description": None},
        ]
        rv, _, _, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "I", "D2": "i"}, "homework_pct": "80"}],
            self._enrolled_jane(),
            lo_rows=los,
            learning_objectives=["D1", "D2"],
            hw_map={"stu-1": 80},
            existing_grades=[
                {"id": "g-m", "student_id": "stu-1", "learning_objective_id": "lo-m", "top_score": "M", "counts_for_mastery": True},
                {"id": "g-mr", "student_id": "stu-1", "learning_objective_id": "lo-mr", "top_score": "MR", "counts_for_mastery": True},
            ],
        )
        self.assertEqual(rv.status_code, 200)
        by_lo = {row["learning_objective_id"]: row for row in grade_rows}
        self.assertEqual(by_lo["lo-m"]["top_score"], "M")
        self.assertFalse(by_lo["lo-m"]["counts_for_mastery"])
        self.assertEqual(by_lo["lo-mr"]["top_score"], "MR")
        self.assertTrue(by_lo["lo-mr"]["counts_for_mastery"])
        self.assertNotIn("I", [row["top_score"] for row in grade_rows])

    def test_import_i_without_mastery_stores_m_not_the_letter(self):
        rv_new, _, _, new_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "I"}, "homework_pct": "80"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 80},
        )
        self.assertEqual(rv_new.status_code, 200)
        self.assertEqual(new_rows[0]["top_score"], "M")
        self.assertFalse(new_rows[0]["counts_for_mastery"])
        rv_r, _, _, r_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": " I "}, "homework_pct": "80"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 80},
            existing_grades=[
                {"id": "g-r", "student_id": "stu-1", "learning_objective_id": "lo-1", "top_score": "R", "counts_for_mastery": True},
            ],
        )
        self.assertEqual(rv_r.status_code, 200)
        self.assertEqual(r_rows[0]["top_score"], "M")
        self.assertFalse(r_rows[0]["counts_for_mastery"])

    def test_import_of_m_keeps_todays_flag(self):
        rv_new, _, _, new_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "80"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 80},
        )
        self.assertEqual(rv_new.status_code, 200)
        self.assertEqual(new_rows[0]["top_score"], "M")
        self.assertTrue(new_rows[0]["counts_for_mastery"])
        rv_kept, _, _, kept_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "M"}, "homework_pct": "80"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 80},
            existing_grades=[
                {"id": "g-m", "student_id": "stu-1", "learning_objective_id": "lo-1", "top_score": "M", "counts_for_mastery": False},
            ],
        )
        self.assertEqual(rv_kept.status_code, 200)
        self.assertEqual(kept_rows[0]["top_score"], "M")
        self.assertFalse(kept_rows[0]["counts_for_mastery"])

    def test_exported_i_round_trip_keeps_mr(self):
        from app.helpers.gradesheet_csv import _gradesheet_letter_map_from_rows

        mapped = _gradesheet_letter_map_from_rows([
            {"student_id": "stu-1", "learning_objective_id": "lo-1", "top_score": "MR", "counts_for_mastery": False},
        ])
        self.assertEqual(mapped[("stu-1", "lo-1")], "I")
        rv, _, _, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "I"}, "homework_pct": "80"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 80},
            existing_grades=[
                {"id": "g-mr", "student_id": "stu-1", "learning_objective_id": "lo-1", "top_score": "MR", "counts_for_mastery": False},
            ],
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(grade_rows[0]["top_score"], "MR")
        self.assertFalse(grade_rows[0]["counts_for_mastery"])

    def test_import_mr_under_65_counts_and_blank_hw_is_skipped(self):
        rv, _, _, grade_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "MR"}, "homework_pct": "40"}],
            self._enrolled_jane(),
            hw_map={"stu-1": 40},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(grade_rows[0]["top_score"], "MR")
        self.assertTrue(grade_rows[0]["counts_for_mastery"])
        self.assertEqual(grade_rows[0]["last_modified_by"], "inst1")

        rv_blank, _, _, blank_rows = self._post_grade_import(
            [{"name": "Doe, Jane", "grades": {"D1": "MR"}}],
            self._enrolled_jane(),
            hw_map={},
        )
        self.assertEqual(rv_blank.status_code, 200)
        self.assertEqual(blank_rows, [])
        body = rv_blank.get_json()
        self.assertEqual(body["skipped_no_hw"], 1)
        self.assertIn("no HW score recorded", body["warnings"][0])

    def _csv_wizard_source(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_csv_preview_uses_the_speed_grader_red_border(self):
        src = self._csv_wizard_source()
        self.assertIn("'I'", src[src.find("const VALID_GRADES"):src.find("const VALID_GRADES") + 80])
        self.assertIn("non-counting-grade", src)
        self.assertIn("function previewCellStaysNonCounting", src)
        self.assertIn("counts_for_mastery_map", src)
        step = src[src.find("if (stepNumber === 3"):src.find("if (stepNumber === 4")]
        self.assertIn("loadPreviewCounts()", step)
        self.assertEqual(step.count("displayExtractedData(uploadedCsvData)"), 1)
        refresh = step[step.find("loadPreviewCounts()"):]
        self.assertIn("markPreviewCell(cell, cell.dataset.grade)", refresh)
        self.assertNotIn("displayExtractedData", refresh)

    def test_csv_preview_renders_when_the_flag_request_fails(self):
        src = self._csv_wizard_source()
        step = src[src.find("if (stepNumber === 3"):src.find("if (stepNumber === 4")]
        display_at = step.find("displayExtractedData(uploadedCsvData)")
        load_at = step.find("loadPreviewCounts()")
        self.assertGreater(display_at, -1)
        self.assertGreater(load_at, display_at)
        self.assertEqual(step.count("displayExtractedData(uploadedCsvData)"), 1)
        refresh = step[step.find("loadPreviewCounts()"):]
        self.assertIn("markPreviewCell(cell, cell.dataset.grade)", refresh)
        self.assertNotIn("displayExtractedData", refresh)
        fn_at = src.find("async function loadPreviewCounts")
        self.assertGreater(fn_at, -1)
        fn = src[fn_at:src.find("function displayExtractedData")]
        self.assertIn("catch", fn)
        self.assertNotIn("console.", fn)
        rule_at = src.find("function previewCellStaysNonCounting")
        self.assertGreater(rule_at, -1)
        rule = src[rule_at:src.find("function previewNonCountingClass")]
        early = rule.find("if (letter === 'I') return true;")
        map_gate = rule.find("if (!previewCounts) return false;")
        self.assertGreater(early, -1)
        self.assertGreater(map_gate, early)


class TestUpdateGradeRoster(unittest.TestCase):
    def test_update_grade_roster_is_id_and_full_name_including_muted(self):
        from app.routes import grading as r

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        class_data = {
            "name": "Algebra",
            "enrollments": [
                {
                    "muted": False,
                    "profiles": {
                        "id": "stu-active",
                        "full_name": "Zenith, Bob",
                        "email": "bob@example.com",
                        "role": "student",
                    },
                },
                {
                    "muted": True,
                    "profiles": {
                        "id": "stu-muted",
                        "full_name": "Adams, Zoe",
                        "email": "zoe@example.com",
                        "role": "student",
                    },
                },
                {
                    "muted": False,
                    "profiles": {
                        "id": "  ",
                        "full_name": "Blank, Id",
                        "email": "blank@example.com",
                    },
                },
            ],
        }
        captured = {}

        def fake_render(template_name, **kwargs):
            captured["template"] = template_name
            captured["roster"] = kwargs.get("roster")
            return "ok"

        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
        with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(
                    Course, "load_class_record", return_value={"name": "Algebra"},
                ), \
                unittest.mock.patch.object(
                    Course, "load_enrollments", return_value=class_data["enrollments"],
                ), \
                unittest.mock.patch.object(r, "load_assignments_for_class", return_value=[]), \
                unittest.mock.patch.object(r, "render_template", side_effect=fake_render):
            rv = client.get("/class/class-a/update_grade")
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(captured["template"], "classes/update_grade.html")
        roster = captured["roster"]
        self.assertEqual(roster, [
            {"id": "stu-muted", "full_name": "Adams, Zoe"},
            {"id": "stu-active", "full_name": "Zenith, Bob"},
        ])
        for row in roster:
            self.assertEqual(set(row.keys()), {"id", "full_name"})

    def test_update_grade_post_is_not_allowed(self):
        from app.routes import grading as r

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True):
            rv = client.post(
                "/class/class-a/update_grade",
                data={"confirmed": "true"},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 405)

    def test_update_grade_template_roster_script_and_analyzer_version(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "templates", "classes", "update_grade.html",
        )
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(
            '<script type="application/json" id="classRosterJson">{{ roster|tojson }}</script>',
            src,
        )
        self.assertIn("csv_wizard.js') }}?v=26", src)

    def test_speed_grader_autosave_runs_when_the_tab_hides(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as fh:
            src = fh.read()

        def extract(name):
            marker = "function " + name + "("
            start = src.find(marker)
            self.assertGreaterEqual(start, 0, name)
            brace = src.find("{", start)
            depth = 0
            end = -1
            for i in range(brace, len(src)):
                if src[i] == "{":
                    depth += 1
                elif src[i] == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            self.assertGreaterEqual(end, 0, name)
            return src[start:end]

        save = extract("runAutosave")
        self.assertNotIn("document.hidden", src)
        self.assertLess(save.find("if (!hasUnsavedChanges) return;"), save.find("if (autosaveInFlight) return;"))
        self.assertLess(save.find("if (autosaveInFlight) return;"), save.find("autosaveInFlight = true;"))
        self.assertLess(save.find("autosaveInFlight = true;"), save.find("await performSave(null);"))
        self.assertLess(save.find("await performSave(null);"), save.find("autosaveInFlight = false;"))
        self.assertIn("window.setInterval(runAutosave, 180000);", src)
        self.assertIn("every 3 minutes", src)
        self.assertNotIn("every minute", src)
        self.assertNotIn("handleSessionExpired", src)

        handler_at = src.find("addEventListener('visibilitychange'")
        self.assertGreaterEqual(handler_at, 0)
        handler = src[handler_at:src.find("});", handler_at) + 3]
        self.assertIn("document.visibilityState === 'hidden'", handler)
        self.assertEqual(handler.count("runAutosave()"), 1)
        self.assertLess(handler.find("document.visibilityState === 'hidden'"), handler.find("runAutosave()"))
        self.assertNotIn("visible", handler)
        self.assertNotIn("performSave", handler)

    def test_speed_grader_js_drops_unread_student_key(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        sync = src.find("function syncHiddenHwCellFromScore")
        populate = src.find("function populateHwScoreInputs")
        self.assertGreater(sync, -1)
        self.assertGreater(populate, sync)
        body = src[sync:populate]
        self.assertNotIn("sidKey", body)
        self.assertIn("const sidKey = normalizeStudentKeyForMap(sidRaw);", src[populate:])

    def test_speed_grader_js_drops_unread_escape_html(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        self.assertNotIn("function escapeHtml(value)", src)
        kept = src.find("function promoteNonCountingMasteriesInDom")
        render_at = src.find("function renderGradeInCell")
        self.assertGreater(render_at, -1)
        self.assertGreater(kept, render_at)

    def test_shift_q_is_stored_q_and_plain_q_stays_rq(self):
        js_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        html_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "templates", "classes", "class_speed_grader.html",
        )
        with open(js_path, encoding="utf-8") as handle:
            src = handle.read()
        with open(html_path, encoding="utf-8") as handle:
            html = handle.read()

        self.assertIn("const GRADE_MAP = { 'Q': 'RQ' };", src)
        self.assertNotIn("const GRADE_MAP = { 'Q': 'Q' }", src)

        wants_lines = [
            line for line in src.splitlines()
            if line.lstrip().startswith("const wantsGrade")
        ]
        self.assertEqual(len(wants_lines), 1)
        wants_line = wants_lines[0]
        shift_m = wants_line.find("(e.shiftKey && k === 'M') ? 'MR'")
        self.assertGreater(shift_m, -1)
        shift_q = wants_line.find("(e.shiftKey && k === 'Q') ? 'Q'")
        self.assertGreater(shift_q, -1)
        self.assertGreater(shift_q, shift_m)
        grade_map_lookup = wants_line.find("GRADE_MAP[k]")
        self.assertGreater(grade_map_lookup, -1)
        self.assertGreater(grade_map_lookup, shift_q)

        legend = html.find(">⇧Q</kbd>")
        self.assertGreater(legend, -1)
        end = html.find("</div>", legend)
        self.assertGreater(end, legend)
        legend_row = html[legend:end]
        self.assertIn("Revision done, retake pending", legend_row)
        self.assertNotIn("RQ", legend_row)
        self.assertIn("Revise with Question (RQ)", html)

        css_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "css", "app.css",
        )
        with open(css_path, encoding="utf-8") as handle:
            css = handle.read()
        q_rule = ".mastery-q  { background: #fde047; color: #713f12; border-color: #a16207; }"
        q_at = css.find(q_rule)
        self.assertGreater(q_at, -1)
        self.assertNotIn(".mastery-q  { background: #ffedd5;", css)
        self.assertNotIn(q_rule, html)

    def test_revision_modal_q_chip_color(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "templates", "classes", "class_detail.html",
        )
        with open(path, encoding="utf-8") as handle:
            html = handle.read()
        self.assertIn("revision-grade-{{ obj.top_score|lower }}", html)
        css_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "css", "class_detail_print.css",
        )
        css = ""
        if os.path.isfile(css_path):
            with open(css_path, encoding="utf-8") as handle:
                css = handle.read()
        light = css.find(".revision-grade-q {")
        self.assertGreater(light, -1)
        light_end = css.find("}", light)
        self.assertGreater(light_end, light)
        light_rule = css[light:light_end]
        self.assertIn("background: #fde047", light_rule)
        self.assertIn("color: #713f12", light_rule)
        self.assertIn("border-color: #a16207", light_rule)
        self.assertNotIn("#ffedd5", light_rule)
        self.assertNotIn(".revision-grade-q {", html)
        dark = css.find(".dark .revision-grade-q {")
        self.assertGreater(dark, -1)
        self.assertGreater(dark, light)
        dark_end = css.find("}", dark)
        self.assertGreater(dark_end, dark)
        dark_rule = css[dark:dark_end]
        self.assertIn("background: #854d0e", dark_rule)
        self.assertIn("color: #fef9c3", dark_rule)
        self.assertIn("border-color: #facc15", dark_rule)

    def test_wizard_shift_q_enters_q_and_plain_q_stays_rq(self):
        js_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        html_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "templates", "classes", "update_grade.html",
        )
        with open(js_path, encoding="utf-8") as handle:
            src = handle.read()
        with open(html_path, encoding="utf-8") as handle:
            html = handle.read()

        valid = "const VALID_GRADES = new Set(['M', 'MR', 'R', 'Q', 'RQ', 'P', 'X', 'A', 'I']);"
        valid_at = src.find(valid)
        self.assertGreater(valid_at, -1)
        self.assertIn("'RQ'", valid)
        self.assertNotIn("'Z'", valid)
        self.assertIn("const GRADE_MAP  = { 'Q': 'RQ' };", src)
        self.assertNotIn("const GRADE_MAP  = { 'Q': 'Q' }", src)

        shift_m = src.find("if (e.shiftKey && k === 'M')")
        self.assertGreater(shift_m, -1)
        shift_q = src.find("} else if (e.shiftKey && k === 'Q')")
        self.assertGreater(shift_q, -1)
        self.assertGreater(shift_q, shift_m)
        grade_map_lookup = src.find("const grade = GRADE_MAP[k] || k;")
        self.assertGreater(grade_map_lookup, -1)
        self.assertGreater(grade_map_lookup, shift_q)

        self.assertIn("js/csv_wizard.js", html)
        self.assertNotIn("GRADE_MAP", html)
        legend = html.find(">⇧Q</kbd>")
        self.assertGreater(legend, -1)
        end = html.find("</span>", legend)
        self.assertGreater(end, legend)
        legend_row = html[legend:end]
        self.assertIn("Q, Revision done, retake pending", legend_row)
        self.assertNotIn("RQ", legend_row)
        self.assertIn(">Q</kbd> Revise with Question (RQ)", html)

        css_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "css", "app.css",
        )
        with open(css_path, encoding="utf-8") as handle:
            css = handle.read()
        cell = css.find('#extractedStudentsTable .grade-cell[data-grade="Q"]  {')
        self.assertGreater(cell, -1)
        cell_end = css.find("}", cell)
        self.assertGreater(cell_end, cell)
        cell_rule = css[cell:cell_end]
        self.assertIn("background: #fde047", cell_rule)
        self.assertIn("color: #713f12", cell_rule)
        self.assertNotIn("#ffedd5", cell_rule)
        dark = css.find('.dark #extractedStudentsTable .grade-cell[data-grade="Q"]  {')
        self.assertGreater(dark, -1)
        self.assertGreater(dark, cell)
        dark_end = css.find("}", dark)
        self.assertGreater(dark_end, dark)
        dark_rule = css[dark:dark_end]
        self.assertIn("background: #854d0e", dark_rule)
        self.assertIn("color: #fef9c3", dark_rule)
        self.assertIn(
            '#extractedStudentsTable .grade-cell[data-grade="RQ"] { background: #ffedd5; color: #9a3412; }',
            css,
        )
        self.assertNotIn('.grade-cell[data-grade="Q"]', html)

    def test_csv_wizard_posts_ignored_names_without_preview(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("preview-import-name-matches", src)
        self.assertNotIn("name_resolutions", src)
        self.assertIn("ignored_names", src)

    def test_csv_match_wizard_keeps_single_match_on_step_3(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        analyze = src[src.find("async function analyzeCsv"):src.find("function displayExtractedLOs")]
        self.assertIn("goToStep(3)", analyze)
        self.assertIn("clearCsvAssignmentMatch()", analyze)
        self.assertIn("clearCsvAssignmentMatch()", src[src.find("function resetUploadChooser"):src.find("function handleFileSelect")])
        self.assertIn("csvMatchedAssignmentLine", src)
        self.assertIn("textContent", src[src.find("function syncCsvMatchedAssignmentLine"):src.find("function resetUploadChooser")])
        note = src[src.find("function syncCsvAssignmentMatchNote"):src.find("function syncCsvMatchedAssignmentLine")]
        self.assertIn("Matched from your file:", note)
        self.assertIn("matches more than one assignment", note)
        self.assertIn("textContent", note)
        err = src[src.find("function showUploadParseError"):src.find("function clearUploadParseError")]
        self.assertIn("textContent", err)
        self.assertNotIn("innerHTML", err)

    def test_csv_wizard_does_not_create_assignments(self):
        names = (
            os.path.join("templates", "classes", "update_grade.html"),
            os.path.join("static", "js", "csv_wizard.js"),
        )
        forbidden = ("mapModeCreate", "prefillCreateAssignmentFromCsv", "create_assignment")
        for name in names:
            path = os.path.join(os.path.dirname(__file__), "..", "..", "app", name)
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            for token in forbidden:
                self.assertNotIn(token, src, name)

    def test_csv_wizard_replaces_pdf_analyzer_script(self):
        root = os.path.join(os.path.dirname(__file__), "..", "..", "app")
        with open(os.path.join(root, "templates", "classes", "update_grade.html"), encoding="utf-8") as fh:
            template = fh.read()
        with open(os.path.join(root, "static", "js", "csv_wizard.js"), encoding="utf-8") as fh:
            script = fh.read()
        self.assertIn("js/csv_wizard.js') }}?v=26", template)
        self.assertFalse(os.path.exists(os.path.join(root, "static", "js", "pdf_analyzer.js")))
        for src in (template, script):
            self.assertNotIn("pdfInput", src)
            self.assertNotIn("uploadedPDFData", src)
            self.assertNotIn("analyzePDF", src)

    def test_add_student_flag_inputs_are_not_native_constraints(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        marker = "function buildUnmatchedNameFlag("
        start = src.find(marker)
        self.assertGreaterEqual(start, 0)
        brace = src.find("{", start)
        depth = 0
        end = -1
        for i in range(brace, len(src)):
            if src[i] == "{":
                depth += 1
            elif src[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        self.assertGreaterEqual(end, 0)
        body = src[start:end]
        self.assertNotIn(".required = true", body)
        self.assertNotIn("type = 'email'", body)

    def test_csv_wizard_has_no_add_student_notices(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("addStudentNotices", src)
        self.assertNotIn(
            "who is now in this class. Correct the name in the sheet row to match.",
            src,
        )

    def test_clean_import_opens_speed_grader_on_the_assignment(self):
        js_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "csv_wizard.js",
        )
        html_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "templates", "classes", "update_grade.html",
        )
        with open(js_path, encoding="utf-8") as handle:
            src = handle.read()
        with open(html_path, encoding="utf-8") as handle:
            html = handle.read()
        start = src.find("async function handleFormSubmit(e) {")
        self.assertGreater(start, -1)
        end = src.find("\ndocument.addEventListener('click'", start)
        self.assertGreater(end, start)
        submit = src[start:end]
        captured = submit.find("const assignmentId = sel ? sel.value : null;")
        self.assertGreater(captured, -1)
        href = submit.find(
            "const speedGraderHref = '/class/' + classId + '/speed_grader?assignment=' + encodeURIComponent(assignmentId);"
        )
        self.assertGreater(href, captured)
        warnings = submit.find("if (warnings.length && boxEl && listEl) {", href)
        self.assertGreater(warnings, href)
        warning_return = submit.find("restoreImportButton();\n      return;", warnings)
        self.assertGreater(warning_return, warnings)
        warning_body = submit[warnings:warning_return]
        self.assertIn("graderLink.setAttribute('href', speedGraderHref);", warning_body)
        self.assertNotIn("window.location.href", warning_body)
        self.assertIn("window.location.href = speedGraderHref;", submit[warning_return:])
        self.assertNotIn("/reports", submit)
        self.assertIn('id="importHwSkipGraderLink"', html)
        self.assertIn("Go to Speed Grader", html)
        self.assertNotIn("importHwSkipReportsLink", html)
        self.assertNotIn("Go to Reports", html)


class TestImportBlankCellActions(unittest.TestCase):
    def test_present_blank_is_clear_candidate_missing_key_is_not(self):
        grades = {"D1": "M", "D2": ""}
        to_save = []
        to_clear = []
        for lo_name, mark in grades.items():
            mark_s = "" if mark is None else str(mark).strip()
            if not mark_s:
                to_clear.append(lo_name)
            else:
                to_save.append(lo_name)
        self.assertEqual(to_save, ["D1"])
        self.assertEqual(to_clear, ["D2"])
        self.assertNotIn("D3", to_save)
        self.assertNotIn("D3", to_clear)


class TestParseGradeCsvRoute(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_unauthenticated_401(self):
        rv = self.client.post("/api/class/c1/parse-grade-csv")
        self.assertEqual(rv.status_code, 401)

    def test_valid_csv_matches_assignment(self):
        from app.routes import grading as r
        csv_text = (
            "Assignment,Quiz 1\n"
            "Date,2026-08-20\n"
            "\n"
            "Student Name,HW,D1\n"
            "Ada Lovelace,90,M\n"
        )
        sa = MagicMock()
        q = MagicMock()
        q.select.return_value = q
        q.eq.return_value = q
        q.execute.return_value = MagicMock(data=[{"id": "asg-1", "name": "Quiz 1"}])
        sa.table.return_value = q

        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"

        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(
                    Course, "get_learning_objectives", return_value=[{"vendor_code": "D1"}]
                ):
            rv = self.client.post(
                "/api/class/c1/parse-grade-csv",
                data={"file": (io.BytesIO(csv_text.encode("utf-8")), "quiz.csv")},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 200)
        body = rv.get_json()
        self.assertTrue(body.get("success"))
        self.assertEqual(body.get("matched_assignment_id"), "asg-1")
        self.assertEqual(body["data"]["extraction_path"], "csv")
        self.assertEqual(body["data"]["students"][0]["grades"], {"D1": "M"})

    def test_three_metadata_row_csv_parses_header_and_students(self):
        from app.routes import grading as r
        csv_text = (
            "Assignment,Quiz 1\n"
            "Date,2026-08-20\n"
            "NOTE,This is a blank template. Grade columns are intentionally empty. "
            "Re-uploading this file will CLEAR any grades already entered for this assignment.\n"
            "\n"
            "Student Name,HW,D1\n"
            "Ada Lovelace,90,M\n"
            "Doe Jane,0,\n"
        )
        sa = MagicMock()
        q = MagicMock()
        q.select.return_value = q
        q.eq.return_value = q
        q.execute.return_value = MagicMock(data=[{"id": "asg-1", "name": "Quiz 1"}])
        sa.table.return_value = q

        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"

        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(
                    Course, "get_learning_objectives", return_value=[{"vendor_code": "D1"}]
                ):
            rv = self.client.post(
                "/api/class/c1/parse-grade-csv",
                data={"file": (io.BytesIO(csv_text.encode("utf-8")), "quiz.csv")},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 200)
        body = rv.get_json()
        self.assertTrue(body.get("success"))
        self.assertEqual(body["data"]["assignment_name"], "Quiz 1")
        self.assertEqual(body["data"]["learning_objectives"], ["D1"])
        students = body["data"]["students"]
        self.assertEqual(len(students), 2)
        self.assertEqual(students[0]["name"], "Ada Lovelace")
        self.assertEqual(students[0]["grades"], {"D1": "M"})
        self.assertEqual(students[0]["homework_pct"], "90")
        self.assertEqual(students[1]["name"], "Doe Jane")
        self.assertEqual(students[1]["grades"], {"D1": ""})
        self.assertEqual(students[1]["homework_pct"], "0")
        self.assertFalse(any("NOTE" in (s.get("name") or "").upper() for s in students))

    def test_malformed_csv_returns_400(self):
        from app.routes import grading as r
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        with unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(
                    Course, "get_learning_objectives", return_value=[{"vendor_code": "D1"}]
                ):
            rv = self.client.post(
                "/api/class/c1/parse-grade-csv",
                data={"file": (io.BytesIO(b"nope"), "bad.csv")},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 400)
        self.assertIn("not a Clarity gradesheet export", rv.get_json().get("error") or "")

    def _post_grade_csv(self, csv_text, assignment_rows, owns=True):
        from app.routes import grading as r
        sa = MagicMock()
        q = MagicMock()
        q.select.return_value = q
        q.eq.return_value = q
        q.execute.return_value = MagicMock(data=assignment_rows)
        sa.table.return_value = q
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["role"] = "instructor"
            sess["csrf_token"] = "test-csrf"
        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=owns), \
                unittest.mock.patch.object(
                    Course, "get_learning_objectives", return_value=[{"vendor_code": "D1"}]
                ):
            return self.client.post(
                "/api/class/c1/parse-grade-csv",
                data={"file": (io.BytesIO(csv_text.encode("utf-8")), "quiz.csv")},
                headers={"X-CSRF-Token": "test-csrf"},
            )

    def test_spaced_title_matches_stored_name(self):
        csv_text = (
            "Assignment,quiz   1\n"
            "Date,2026-08-20\n"
            "\n"
            "Student Name,HW,D1\n"
            "Ada Lovelace,90,M\n"
        )
        rv = self._post_grade_csv(csv_text, [{"id": "asg-1", "name": "Quiz 1"}])
        self.assertEqual(rv.status_code, 200)
        body = rv.get_json()
        self.assertEqual(body.get("matched_assignment_id"), "asg-1")
        self.assertEqual(body.get("matched_assignment_title"), "Quiz 1")
        self.assertEqual(body.get("assignment_match"), "matched")

    def test_unknown_title_400_names_the_file_title(self):
        csv_text = (
            "Assignment,Test\n"
            "Date,2026-08-20\n"
            "\n"
            "Student Name,HW,D1\n"
            "Ada Lovelace,90,M\n"
        )
        rv = self._post_grade_csv(csv_text, [])
        self.assertEqual(rv.status_code, 400)
        body = rv.get_json()
        self.assertEqual(body.get("error"), "No assignment named 'Test' in this class.")
        self.assertNotIn("students", body)

    def test_unknown_title_with_markup_and_quote_is_plain_text(self):
        title = 'Quiz <b>x</b> "1"'
        csv_text = (
            f"Assignment,{title}\n"
            "Date,2026-08-20\n"
            "\n"
            "Student Name,HW,D1\n"
            "Ada Lovelace,90,M\n"
        )
        rv = self._post_grade_csv(csv_text, [])
        self.assertEqual(rv.status_code, 400)
        self.assertEqual(
            rv.get_json().get("error"),
            "No assignment named 'Quiz <b>x</b> \"1\"' in this class.",
        )

    def test_duplicate_normalized_titles_are_ambiguous(self):
        csv_text = (
            "Assignment,Quiz 1\n"
            "Date,2026-08-20\n"
            "\n"
            "Student Name,HW,D1\n"
            "Ada Lovelace,90,M\n"
        )
        rv = self._post_grade_csv(csv_text, [
            {"id": "asg-1", "name": "Quiz 1"},
            {"id": "asg-2", "name": "quiz  1"},
        ])
        self.assertEqual(rv.status_code, 200)
        body = rv.get_json()
        self.assertIsNone(body.get("matched_assignment_id"))
        self.assertEqual(body.get("assignment_match"), "ambiguous")
        self.assertEqual(body["data"]["students"][0]["grades"], {"D1": "M"})

    def test_short_missing_empty_and_undated_files_use_export_message(self):
        sheets = [
            "Name,Score\nAda,M\n",
            "Student Name,HW,D1\nAda,90,M\n\n\n",
            "Assignment,\nDate,2026-08-20\n\nStudent Name,HW,D1\nAda,90,M\n",
            "Assignment,Quiz 1\nWhen,2026-08-20\n\nStudent Name,HW,D1\nAda,90,M\n",
        ]
        for sheet in sheets:
            rv = self._post_grade_csv(sheet, [{"id": "asg-1", "name": "Quiz 1"}])
            self.assertEqual(rv.status_code, 400)
            self.assertIn("not a Clarity gradesheet export", rv.get_json().get("error") or "")
            self.assertNotIn("students", rv.get_json())

    def test_unowned_class_403(self):
        rv = self._post_grade_csv("Assignment,Quiz 1\n", [], owns=False)
        self.assertEqual(rv.status_code, 403)


class TestAllowedLoIdsAssignmentScoping(unittest.TestCase):
    """_allowed_lo_ids_for_grading must scope to assignment-linked LOs only.

    Before fix: returned Course.get_lo_ids_for_class regardless of assignment_id,
    so grading an LO not linked to the assignment was silently accepted and written.
    After fix: when assignment_id is present, only LOs in assignment_objectives for
    that assignment are returned; an unlinked LO is dropped before any DB write.
    """

    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def _save_grades_call(self, lo_id, linked_lo_ids, hw_map=None):
        """Post save_grades for a single lo_id; returns (response, captured_rows).

        linked_lo_ids controls what Course.get_assignment_lo_ids returns —
        i.e. which LOs are actually linked to the assignment.
        """
        from app.routes import grading as r
        if hw_map is None:
            hw_map = {"stu-1": 80}   # recorded score so HW gate passes
        captured_rows = []
        exec_m = MagicMock()
        q = MagicMock()
        q.upsert.side_effect = lambda rows, **kw: captured_rows.extend(rows) or exec_m

        sa = MagicMock()
        sa.table.return_value = q

        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"

        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True), \
                unittest.mock.patch.object(r, "_class_auto_convert_m_enabled", return_value=False), \
                unittest.mock.patch.object(
                    r, "_enrolled_student_ids_for_class", return_value={"stu-1"}
                ), \
                unittest.mock.patch.object(
                    Course, "get_assignment_lo_ids", return_value=linked_lo_ids
                ), \
                unittest.mock.patch.object(
                    Homework, "get_hw_scores_map_for_assignment", return_value=hw_map
                ):
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                json={"assignment_id": "asg-1", "grades": {"stu-1|" + lo_id: "M"}},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        return rv, captured_rows

    def test_linked_lo_is_accepted(self):
        """Grade for an LO that IS linked to the assignment is written."""
        rv, rows = self._save_grades_call(
            lo_id="lo-linked",
            linked_lo_ids=["lo-linked"],
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["learning_objective_id"], "lo-linked")

    def test_unlinked_lo_is_silently_dropped(self):
        """Grade for an LO in the class pool but NOT linked to the assignment
        must be silently dropped — response is 200 but no row is written."""
        rv, rows = self._save_grades_call(
            lo_id="lo-unlinked",
            linked_lo_ids=["lo-linked"],   # unlinked is absent here
        )
        # Route still succeeds (other cells may have been valid); the bad
        # cell is simply skipped rather than causing a 4xx.
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rows, [], "unlinked LO must not produce a DB write")

    def test_no_assignment_id_uses_full_class_pool(self):
        """Without an assignment_id, the full class LO pool is still allowed
        (unscoped grade entry path)."""
        from app.routes import grading as r
        captured_rows = []
        exec_m = MagicMock()
        q = MagicMock()
        q.upsert.side_effect = lambda rows, **kw: captured_rows.extend(rows) or exec_m
        sa = MagicMock()
        sa.table.return_value = q

        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"

        with unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(
                    r, "_enrolled_student_ids_for_class", return_value={"stu-1"}
                ), \
                unittest.mock.patch.object(
                    Course, "get_lo_ids_for_class", return_value=["lo-any"]
                ):
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                # No assignment_id — unscoped grade entry
                json={"grades": {"stu-1|lo-any": "M"}},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(captured_rows), 1)
        self.assertEqual(captured_rows[0]["learning_objective_id"], "lo-any")


class TestImportGradesRateLimit(unittest.TestCase):
    """api_import_grades must return 429 when the rate limiter is exhausted.

    Before fix: no @rate_limited decorator on api_import_grades — _rate_limit
    returning False had no effect, route body executed regardless.
    After fix: @rate_limited("import_grades", 20, 900) wraps the view; a
    False-returning _rate_limit short-circuits with 429 before any route logic
    runs.
    """

    def setUp(self):
        from app import create_app
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_returns_429_when_rate_limit_exhausted(self):
        """Patching _rate_limit to return False must produce a 429 with the
        standard rate-limit error message."""
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"

        with unittest.mock.patch("app.helpers.rate_limit._rate_limit", return_value=False):
            rv = self.client.post(
                "/api/import-grades",
                json={"class_id": "c1"},
                headers={"X-CSRF-Token": "test-csrf"},
            )

        self.assertEqual(rv.status_code, 429)
        body = rv.get_json()
        self.assertFalse(body["success"])
        self.assertIn("Rate limit", body["error"])

    def test_route_proceeds_when_rate_limit_not_exhausted(self):
        """When the limiter passes, the request must not produce a 429.
        (It may fail for other reasons — missing data — but not rate-limiting.)"""
        from app.routes import grading as r
        sa = MagicMock()
        q = MagicMock()
        q.select.return_value = q
        q.eq.return_value = q
        q.in_.return_value = q
        q.execute.return_value = MagicMock(data=[])
        sa.table.return_value = q

        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"

        with unittest.mock.patch("app.helpers.rate_limit._rate_limit", return_value=True), \
                unittest.mock.patch.object(r, "supabase_admin", sa), \
                unittest.mock.patch("app.helpers.lo_import.supabase_admin", sa):
            rv = self.client.post(
                "/api/import-grades",
                json={"class_id": "c1", "assignment_id": "a1", "students": []},
                headers={"X-CSRF-Token": "test-csrf"},
            )

        self.assertNotEqual(rv.status_code, 429)


class TestGradeChangeLog(unittest.TestCase):
    """Python writes DELETE audit rows. INSERT and UPDATE belong to the trigger."""

    def setUp(self):
        from app import create_app
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def _make_sa_mock(self, existing_grades=None):
        grade_rows = []
        log_rows = []
        exec_m = MagicMock()
        exec_m.data = list(existing_grades or [])

        def make_q():
            q = MagicMock()
            q.select.return_value = q
            q.eq.return_value = q
            q.in_.return_value = q
            q.limit.return_value = q
            q.order.return_value = q
            q.execute.return_value = exec_m
            q.upsert.return_value = q
            return q

        grades_q = make_q()
        grades_q.upsert.side_effect = lambda rows, **kw: grade_rows.extend(rows) or grades_q

        log_q = make_q()
        log_q.insert.side_effect = lambda rows: log_rows.extend(rows) or log_q

        fallback_q = make_q()

        sa = MagicMock()
        sa.table.side_effect = lambda name: (
            grades_q if name == "grades" else
            log_q if name == "grade_change_log" else
            fallback_q
        )
        return sa, grade_rows, log_rows

    def _login(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"

    def _save_patches(self, r, sa, hw_map):
        return (
            unittest.mock.patch.object(r, "supabase_admin", sa),
            unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True),
            unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True),
            unittest.mock.patch.object(r, "_class_auto_convert_m_enabled", return_value=False),
            unittest.mock.patch.object(r, "_enrolled_student_ids_for_class", return_value={"stu-1"}),
            unittest.mock.patch.object(Course, "get_assignment_lo_ids", return_value=["lo-x"]),
            unittest.mock.patch.object(
                Homework, "get_hw_scores_map_for_assignment", return_value=hw_map
            ),
        )

    def test_save_grades_empty_payload_writes_no_audit_row(self):
        from app.routes import grading as r
        sa, grade_rows, log_rows = self._make_sa_mock()
        self._login()
        patches = self._save_patches(r, sa, {})
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                json={"assignment_id": "asg-1", "grades": {}},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(grade_rows, [])
        self.assertEqual(log_rows, [])

    def test_save_grades_does_not_insert_grade_change_log(self):
        from app.routes import grading as r
        sa, grade_rows, log_rows = self._make_sa_mock()
        self._login()
        patches = self._save_patches(r, sa, {"stu-1": 80})
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                json={"assignment_id": "asg-1", "grades": {"stu-1|lo-x": "M"}},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertEqual(len(grade_rows), 1)
        self.assertEqual(grade_rows[0]["last_modified_by"], "inst1")
        self.assertEqual(log_rows, [])

    def test_save_grades_upsert_failure_returns_500_after_one_attempt(self):
        from app.routes import grading as r
        upsert_calls = []
        grades_q = MagicMock()
        grades_q.select.return_value = grades_q
        grades_q.eq.return_value = grades_q
        grades_q.in_.return_value = grades_q
        grades_q.execute.return_value = MagicMock(data=[])

        def upsert(rows, **kwargs):
            upsert_calls.append(rows)
            failed = MagicMock()
            failed.execute.side_effect = RuntimeError("grades upsert failed")
            return failed

        grades_q.upsert.side_effect = upsert
        sa = MagicMock()
        sa.table.return_value = grades_q
        self._login()
        patches = self._save_patches(r, sa, {"stu-1": 80})
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            rv = self.client.post(
                "/api/class/class-1/save-grades",
                json={"assignment_id": "asg-1", "grades": {"stu-1|lo-x": "M"}},
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(rv.status_code, 500)
        self.assertEqual(rv.get_json()["error"], "Could not save grades")
        self.assertEqual(len(upsert_calls), 1)

    def test_promoter_does_not_insert_grade_change_log(self):
        from app.helpers import free_passes as fp
        rows = [{
            "student_id": "stu-1",
            "learning_objective_id": "lo-x",
            "assignment_id": "asg-1",
            "top_score": "M",
            "counts_for_mastery": False,
            "promoted_by_pass": None,
            "last_modified_by": "inst-original",
        }]
        updates = []
        calls = []
        with TestPassScope()._patch(fp, rows, updates, {"": ["asg-1"]}, calls):
            n = fp._promote_non_counting_masteries_for_student("class-1", "stu-1", "asg-1")
        self.assertEqual(n, 1)
        self.assertEqual(updates[0]["op"], "update")
        self.assertEqual(
            updates[0]["payload"],
            {"counts_for_mastery": True, "promoted_by_pass": True},
        )
        self.assertNotIn("top_score", updates[0]["payload"])
        self.assertNotIn("last_modified_by", updates[0]["payload"])
        self.assertEqual(rows[0]["last_modified_by"], "inst-original")
        self.assertNotIn("grade_change_log", calls)

    def test_allowed_operations_and_python_writer(self):
        from app.helpers import grade_log
        self.assertEqual(
            grade_log.GRADE_LOG_OPERATIONS,
            (grade_log.GRADE_LOG_INSERT, grade_log.GRADE_LOG_UPDATE, grade_log.GRADE_LOG_DELETE),
        )
        self.assertEqual(grade_log.GRADE_LOG_OPERATIONS, ("INSERT", "UPDATE", "DELETE"))
        sa, _grade_rows, log_rows = self._make_sa_mock()
        with unittest.mock.patch("app.helpers.grade_log.supabase_admin", sa):
            _log_grade_deletions(
                [{
                    "student_id": "stu-1",
                    "learning_objective_id": "lo-x",
                    "assignment_id": "asg-1",
                    "top_score": "R",
                    "second_score": None,
                    "counts_for_mastery": True,
                }],
                "class-1",
                "inst1",
            )
        ops = {row["operation"] for row in log_rows}
        self.assertEqual(ops, {grade_log.GRADE_LOG_DELETE})
        self.assertTrue(ops <= set(grade_log.GRADE_LOG_OPERATIONS))

    def test_constraint_violation_logs_error_with_operation(self):
        from app.routes import grading as r
        from app.helpers import grade_log

        class CheckViolation(Exception):
            def __init__(self):
                super().__init__("grade_change_log_operation_check")
                self.code = "23514"

        q = MagicMock()
        q.insert.return_value = q
        q.execute.side_effect = CheckViolation()
        sa = MagicMock()
        sa.table.return_value = q
        with unittest.mock.patch("app.helpers.grade_log.supabase_admin", sa), \
                unittest.mock.patch.object(grade_log.logger, "error") as err, \
                unittest.mock.patch.object(grade_log.logger, "warning") as warn, \
                unittest.mock.patch.object(r.logger, "error") as routes_err, \
                unittest.mock.patch.object(r.logger, "warning") as routes_warn:
            _log_grade_deletions(
                [{
                    "student_id": "stu-1",
                    "learning_objective_id": "lo-x",
                    "top_score": "R",
                    "second_score": None,
                    "counts_for_mastery": True,
                }],
                "class-1",
                "inst1",
            )
        warn.assert_not_called()
        routes_err.assert_not_called()
        routes_warn.assert_not_called()
        self.assertIn(grade_log.GRADE_LOG_DELETE, err.call_args[0])

    def test_missing_table_logs_warning_only(self):
        from app.routes import grading as r
        from app.helpers import grade_log

        class MissingTable(Exception):
            def __init__(self):
                super().__init__({"code": "42P01", "message": "grade_change_log does not exist"})

        q = MagicMock()
        q.insert.return_value = q
        q.execute.side_effect = MissingTable()
        sa = MagicMock()
        sa.table.return_value = q
        with unittest.mock.patch("app.helpers.grade_log.supabase_admin", sa), \
                unittest.mock.patch.object(grade_log.logger, "error") as err, \
                unittest.mock.patch.object(grade_log.logger, "warning") as warn, \
                unittest.mock.patch.object(r.logger, "error") as routes_err, \
                unittest.mock.patch.object(r.logger, "warning") as routes_warn:
            _log_grade_deletions(
                [{
                    "student_id": "stu-1",
                    "learning_objective_id": "lo-x",
                    "top_score": "R",
                    "second_score": None,
                    "counts_for_mastery": True,
                }],
                "class-1",
                "inst1",
            )
        err.assert_not_called()
        routes_err.assert_not_called()
        warn.assert_called()
        routes_warn.assert_not_called()


class TestFreePassAllowance(unittest.TestCase):
    def _post(self, path, rows, extra=None):
        from app.routes import grading as r
        log = []

        class _PassQuery:
            def __init__(self):
                self.op = None
                self.payload = None

            def select(self, *args, **kwargs):
                self.op = "select"
                return self

            def insert(self, row):
                self.op = "insert"
                self.payload = row
                return self

            def update(self, row):
                self.op = "update"
                self.payload = row
                return self

            def eq(self, column, value):
                return self

            def execute(self):
                log.append({"op": self.op, "payload": self.payload})
                data = rows if self.op == "select" else []
                return unittest.mock.MagicMock(data=data)

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        payload = {"student_id": "stu-1"}
        if extra:
            payload.update(extra)
        with unittest.mock.patch.object(r, "supabase_admin") as sa, \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_student_enrolled_in_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=True):
            sa.table.side_effect = lambda name: _PassQuery()
            rv = client.post(
                path,
                json=payload,
                headers={"X-CSRF-Token": "test-csrf"},
            )
        return rv, log

    def test_first_use_inserts_one_and_returns_one_less_than_the_allowance(self):
        from app.helpers.free_passes import FREE_PASSES_ALLOWED
        rv, log = self._post("/api/class/c1/use_pass", [], {"assignment_id": "asg-1"})
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.get_json()["passes_remaining"], FREE_PASSES_ALLOWED - 1)
        inserted = [entry for entry in log if entry["op"] == "insert"]
        self.assertEqual(len(inserted), 1)
        self.assertEqual(inserted[0]["payload"]["passes_used"], 1)
        self.assertEqual(
            [entry for entry in log if entry["op"] == "update"],
            [],
        )

    def test_use_at_the_limit_returns_400_and_does_not_update(self):
        from app.helpers.free_passes import FREE_PASSES_ALLOWED
        rv, log = self._post(
            "/api/class/c1/use_pass",
            [{"id": "fp1", "passes_used": FREE_PASSES_ALLOWED}],
            {"assignment_id": "asg-1"},
        )
        self.assertEqual(rv.status_code, 400)
        self.assertEqual(rv.get_json()["error"], "No passes remaining")
        self.assertEqual(
            [entry for entry in log if entry["op"] == "update"],
            [],
        )

    def test_use_pass_rejects_missing_foreign_and_exam_before_any_write(self):
        from app.routes import grading as r

        class _Query:
            def __init__(self, table, store, log):
                self.table = table
                self.store = store
                self.log = log
                self.op = "select"
                self.payload = None
                self.filters = []

            def select(self, *_args, **_kwargs):
                self.op = "select"
                return self

            def insert(self, row):
                self.op = "insert"
                self.payload = row
                return self

            def update(self, row):
                self.op = "update"
                self.payload = row
                return self

            def eq(self, column, value):
                self.filters.append((column, value))
                return self

            def limit(self, _count):
                return self

            def execute(self):
                self.log.append({
                    "table": self.table,
                    "op": self.op,
                    "payload": self.payload,
                })
                if self.op == "insert":
                    self.store.setdefault(self.table, []).append(dict(self.payload))
                    return unittest.mock.MagicMock(data=[])
                if self.op != "select":
                    return unittest.mock.MagicMock(data=[])
                rows = []
                for row in self.store.get(self.table, []):
                    if all(row.get(column) == value for column, value in self.filters):
                        rows.append(dict(row))
                return unittest.mock.MagicMock(data=rows)

        store = {
            "assignments": [
                {"id": "asg-exam", "class_id": "c1", "assignment_type": "exam"},
                {"id": "asg-ok", "class_id": "c1", "assignment_type": "mastery_opp"},
            ],
            "free_passes": [],
        }
        log = []

        def belongs(_class_id, assignment_id):
            return assignment_id in {"asg-exam", "asg-ok"}

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        headers = {"X-CSRF-Token": "test-csrf"}

        def post(body):
            before = len(log)
            sa = MagicMock()
            sa.table.side_effect = lambda name: _Query(name, store, log)
            with unittest.mock.patch.object(r, "supabase_admin", sa), \
                    unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                    unittest.mock.patch.object(r, "_student_enrolled_in_class", return_value=True), \
                    unittest.mock.patch.object(r, "_assignment_belongs_to_class", side_effect=belongs):
                rv = client.post("/api/class/c1/use_pass", json=body, headers=headers)
            writes = [
                entry for entry in log[before:]
                if entry["op"] in ("insert", "update")
            ]
            return rv, writes

        rv, writes = post({"student_id": "stu-1"})
        self.assertEqual(rv.status_code, 400, rv.get_json())
        self.assertEqual(rv.get_json().get("error"), "assignment_id required")
        self.assertEqual(writes, [])

        rv, writes = post({"student_id": "stu-1", "assignment_id": "asg-missing"})
        self.assertEqual(rv.status_code, 400, rv.get_json())
        self.assertEqual(rv.get_json().get("error"), "Invalid assignment for class")
        self.assertEqual(writes, [])

        rv, writes = post({"student_id": "stu-1", "assignment_id": "asg-exam"})
        self.assertEqual(rv.status_code, 400, rv.get_json())
        self.assertEqual(
            rv.get_json().get("error"),
            "Homework passes cannot be used on an exam.",
        )
        self.assertEqual(writes, [])
        self.assertEqual(store["free_passes"], [])

        rv, writes = post({"student_id": "stu-1", "assignment_id": "asg-ok"})
        self.assertEqual(rv.status_code, 200, rv.get_json())
        self.assertEqual(rv.get_json().get("passes_remaining"), 1)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["op"], "insert")
        self.assertEqual(writes[0]["payload"]["passes_used"], 1)



    def test_return_from_one_used_restores_the_allowance(self):
        from app.helpers.free_passes import FREE_PASSES_ALLOWED
        rv, log = self._post(
            "/api/class/c1/return_pass",
            [{"id": "fp1", "passes_used": 1}],
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.get_json()["passes_remaining"], FREE_PASSES_ALLOWED)
        updated = [entry for entry in log if entry["op"] == "update"]
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0]["payload"], {"passes_used": 0})

    def _return_pass(self, passes_used, assignment_id, belongs=True):
        from app.helpers import free_passes as fp
        from app.routes import grading as r
        rows = [
            {
                "student_id": "stu-1",
                "learning_objective_id": "lo-a",
                "assignment_id": "asg-pass",
                "top_score": "M",
                "counts_for_mastery": True,
                "promoted_by_pass": True,
                "last_modified_by": "inst-original",
            },
            {
                "student_id": "stu-1",
                "learning_objective_id": "lo-c",
                "assignment_id": "asg-share",
                "top_score": "MR",
                "counts_for_mastery": True,
                "promoted_by_pass": True,
                "last_modified_by": "inst-original",
            },
        ]
        updates = []
        calls = []
        passes = [{
            "id": "fp1",
            "student_id": "stu-1",
            "class_id": "class-1",
            "passes_used": passes_used,
        }]
        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst1"
            sess["csrf_token"] = "test-csrf"
        body = {"student_id": "stu-1"}
        if assignment_id is not None:
            body["assignment_id"] = assignment_id
        with TestPassScope()._patch(
            fp, rows, updates, {"HW 1": ["asg-pass", "asg-share"]}, calls, passes
        ) as admin, \
                unittest.mock.patch.object(r, "supabase_admin", admin), \
                unittest.mock.patch.object(r, "_instructor_owns_class", return_value=True), \
                unittest.mock.patch.object(r, "_student_enrolled_in_class", return_value=True), \
                unittest.mock.patch.object(r, "_assignment_belongs_to_class", return_value=belongs):
            rv = client.post(
                "/api/class/class-1/return_pass",
                json=body,
                headers={"X-CSRF-Token": "test-csrf"},
            )
        return rv, rows, updates, calls

    def test_return_with_assignment_demotes_active_rows_only_and_decrements(self):
        from app.helpers.free_passes import FREE_PASSES_ALLOWED
        rv, rows, updates, _calls = self._return_pass(1, "asg-pass", belongs=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        body = rv.get_json()
        self.assertEqual(body.get("passes_remaining"), FREE_PASSES_ALLOWED)
        self.assertEqual(body.get("demoted_lo_ids"), ["lo-a"])
        self.assertNotIn("lo-c", body.get("demoted_lo_ids") or [])
        active = [row for row in rows if row["learning_objective_id"] == "lo-a"][0]
        shared = [row for row in rows if row["learning_objective_id"] == "lo-c"][0]
        self.assertFalse(active["counts_for_mastery"])
        self.assertIsNone(active["promoted_by_pass"])
        self.assertTrue(shared["counts_for_mastery"])
        self.assertTrue(shared["promoted_by_pass"])
        self.assertEqual(active["top_score"], "M")
        self.assertEqual(active["last_modified_by"], "inst-original")
        self.assertIn({"passes_used": 0}, [item["payload"] for item in updates if item["table"] == "free_passes"])

    def test_return_with_no_pass_in_use_does_not_read_grades(self):
        from app.helpers.free_passes import FREE_PASSES_ALLOWED
        rv, rows, _updates, calls = self._return_pass(0, "asg-pass", belongs=True)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        body = rv.get_json()
        self.assertEqual(body.get("passes_remaining"), FREE_PASSES_ALLOWED)
        self.assertEqual(body.get("demoted_lo_ids"), [])
        self.assertNotIn("grades", calls)
        self.assertTrue(all(row["counts_for_mastery"] for row in rows))
        self.assertTrue(all(row["promoted_by_pass"] for row in rows))

    def test_return_for_another_class_assignment_returns_the_pass_and_demotes_nothing(self):
        from app.helpers.free_passes import FREE_PASSES_ALLOWED
        rv, rows, updates, calls = self._return_pass(1, "asg-foreign", belongs=False)
        self.assertEqual(rv.status_code, 200, rv.get_json())
        body = rv.get_json()
        self.assertEqual(body.get("passes_remaining"), FREE_PASSES_ALLOWED)
        self.assertEqual(body.get("demoted_lo_ids"), [])
        self.assertNotIn("grades", calls)
        self.assertTrue(all(row["counts_for_mastery"] for row in rows))
        self.assertTrue(all(row["promoted_by_pass"] for row in rows))
        self.assertIn({"passes_used": 0}, [item["payload"] for item in updates if item["table"] == "free_passes"])


def _page_without_csrf(page):
    """Return page HTML with the meta and hidden CSRF token values removed."""
    stripped = page
    for marker in ('name="csrf-token" content="', 'name="csrf_token" value="'):
        start = stripped.find(marker)
        if start == -1:
            continue
        value_start = start + len(marker)
        value_end = stripped.find('"', value_start)
        stripped = stripped[:value_start] + stripped[value_end:]
    return stripped


class TestUploadPageReads(unittest.TestCase):
    CLASS_ID = "class-up"
    EMPTY_ID = "class-up-empty"
    NONE_ID = "class-up-none"
    CALLS = [
        "classes", "classes", "enrollments", "assignments",
    ]
    NO_GRADE_CALLS = [
        "classes", "classes", "enrollments", "assignments",
    ]

    def _class_row(self, class_id, name, instructor_id="inst-1"):
        return {
            "id": class_id, "instructor_id": instructor_id, "name": name,
            "semester": "Fall", "days": "MWF", "section_number": "1",
            "auto_convert_m": False, "is_online": False,
        }

    def _objective(self, lo_id, class_id, vendor_code, name):
        return {
            "id": lo_id, "class_id": class_id, "vendor_code": vendor_code,
            "name": name, "description": "%s text" % name, "required_ms": 2,
        }

    def _link(self, assignment_id, lo_id, vendor_code):
        return {
            "assignment_id": assignment_id,
            "learning_objective_id": lo_id,
            "assignments": {"class_id": self.CLASS_ID},
            "learning_objectives": {
                "id": lo_id, "vendor_code": vendor_code, "description": "%s text" % vendor_code,
            },
        }

    def _assignment(self, assignment_id, name, homework_group, created_at, links, assignment_type, class_id=None):
        return {
            "id": assignment_id, "class_id": class_id or self.CLASS_ID, "name": name,
            "homework_group": homework_group, "date_returned": "2026-10-17",
            "revision_due": "2026-10-24", "created_at": created_at,
            "assignment_type": assignment_type, "assignment_objectives": links,
        }

    def _enrollment(self, class_id, enrollment_id, student_id, muted, profiles):
        return {
            "id": enrollment_id, "class_id": class_id, "student_id": student_id,
            "muted": muted, "profiles": profiles,
        }

    def _profile(self, student_id, full_name, role="student"):
        return {
            "id": student_id, "full_name": full_name,
            "role": role, "email": "%s@example.edu" % student_id,
        }

    def _store(self):
        link_b = self._link("asg-linked", "lo-1", "B2")
        link_a = self._link("asg-linked", "lo-2", "A1")
        return {
            "classes": [self._class_row(self.CLASS_ID, "Algebra")],
            "learning_objectives": [
                self._objective("lo-1", self.CLASS_ID, "B2", "Beta"),
                self._objective("lo-2", self.CLASS_ID, "A1", "Alpha"),
                self._objective("lo-9", self.CLASS_ID, "C3", "Gamma"),
            ],
            "enrollments": [
                self._enrollment(
                    self.CLASS_ID, "enr-0-ghost", "stu-ghost", False, None,
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-1-zoe", "stu-zoe", False,
                    self._profile("stu-zoe", "Zoe, Ann"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-2-ada", "stu-ada", False,
                    self._profile("stu-ada", "Ada, Ann"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-2b-ada", "stu-ada", False,
                    self._profile("stu-ada", "Ada, Ann"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-3-mute", "stu-mute", True,
                    self._profile("stu-mute", "Mute, Mo"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-4-blank", "stu-blank", False,
                    self._profile("stu-blank", "  "),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-5-null", "stu-null", False,
                    self._profile("stu-null", None),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-6-pad", "stu-pad", False,
                    self._profile(" stu-pad ", "Pad, Pat"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-7-quinn", "stu-quinn", False,
                    self._profile("stu-quinn", "Quinn, Pat", role="instructor"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-8-list", "stu-lee", False,
                    [
                        self._profile("stu-lee", "Lee, Ann"),
                        self._profile("stu-skip", "Skip, Sue"),
                    ],
                ),
            ],
            "grades": [{
                "id": "g-ada", "student_id": "stu-ada",
                "learning_objective_id": "lo-2", "top_score": "ZQ",
                "second_score": None, "counts_for_mastery": True,
            }],
            "assignment_objectives": [link_b, link_a],
            "assignments": [
                self._assignment(
                    "asg-bare", "Bare Exam", "", "2026-10-02", [], "exam",
                ),
                self._assignment(
                    "asg-linked", "Linked Quiz", "HW 1", "2026-10-01",
                    [link_b, link_a], "mastery_opp",
                ),
            ],
        }

    def _page(self, store, class_id):
        from flask import template_rendered
        from app import models
        from app.routes import grading as r
        calls = []
        admin = _class_detail_client(store, calls, [])
        app = create_app()
        app.config["TESTING"] = True
        captured = {}

        def grab(sender, template, context, **kwargs):
            if getattr(template, "name", "") == "classes/update_grade.html":
                captured["context"] = context

        template_rendered.connect(grab, app)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst-1"
            sess["role"] = "instructor"
        try:
            with unittest.mock.patch.object(r, "supabase_admin", admin), \
                    unittest.mock.patch.object(models, "supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.class_data.supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.class_access.supabase_admin", admin):
                response = client.get("/class/%s/update_grade" % class_id)
        finally:
            template_rendered.disconnect(grab, app)
        return response, calls, captured.get("context")

    def _roster_json(self, page):
        import json
        raw = page.split('id="classRosterJson">', 1)[1].split("</script>", 1)[0]
        return raw, json.loads(raw)

    def _assignments_json(self, page):
        import json
        raw = page.split('id="assignmentsJson">', 1)[1].split("</script>", 1)[0]
        return json.loads(raw)

    def _assignment_fields(self, assignment):
        return {
            "id": assignment["id"],
            "name": assignment["name"],
            "homework_group": assignment.get("homework_group"),
            "assignment_type": assignment.get("assignment_type"),
            "vendor_codes": [
                ((link.get("learning_objectives") or {}).get("vendor_code"))
                for link in (assignment.get("assignment_objectives") or [])
            ],
        }

    def _options(self, page):
        import re
        return re.findall(r'<option value="([^"]+)">([^<]+)</option>', page)

    def test_roster_keeps_muted_and_stored_names_and_ignores_grades(self):
        import json
        response, calls, context = self._page(self._store(), self.CLASS_ID)
        page = response.get_data(as_text=True)
        expected_roster = [
            {"id": "stu-ada", "full_name": "Ada, Ann"},
            {"id": "stu-ada", "full_name": "Ada, Ann"},
            {"id": "stu-lee", "full_name": "Lee, Ann"},
            {"id": "stu-mute", "full_name": "Mute, Mo"},
            {"id": "stu-pad", "full_name": "Pad, Pat"},
            {"id": "stu-quinn", "full_name": "Quinn, Pat"},
            {"id": "stu-zoe", "full_name": "Zoe, Ann"},
            {"id": "stu-blank", "full_name": "  "},
            {"id": "stu-null", "full_name": ""},
        ]
        expected_assignments = [
            {
                "id": "asg-linked", "name": "Linked Quiz", "homework_group": "HW 1",
                "assignment_type": "mastery_opp", "vendor_codes": ["A1", "B2"],
            },
            {
                "id": "asg-bare", "name": "Bare Exam", "homework_group": "",
                "assignment_type": "exam", "vendor_codes": [],
            },
        ]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.CALLS)
        self.assertEqual(context["class_name"], "Algebra")
        self.assertIn(">Upload Grades</h1>", page)
        self.assertNotIn("Algebra", page)
        self.assertNotIn("Unnamed student", page)
        self.assertNotIn("stu-ghost", page)
        self.assertNotIn("stu-skip", page)
        self.assertNotIn("Skip, Sue", page)
        self.assertNotIn("ZQ", _page_without_csrf(page))
        self.assertNotIn("Gamma", page)
        raw_roster, roster = self._roster_json(page)
        self.assertEqual(roster, expected_roster)
        self.assertEqual(raw_roster, json.dumps(expected_roster, sort_keys=True))
        self.assertEqual(list(roster[0].keys()), ["full_name", "id"])
        self.assertEqual(
            [self._assignment_fields(row) for row in self._assignments_json(page)],
            expected_assignments,
        )
        self.assertEqual(
            [self._assignment_fields(row) for row in context["assignments"]],
            expected_assignments,
        )
        self.assertEqual(self._options(page), [
            ("asg-linked", "Linked Quiz"),
            ("asg-bare", "Bare Exam"),
        ])

    def test_no_enrollments_has_an_empty_roster(self):
        link = self._link("asg-linked", "lo-2", "A1")
        store = {
            "classes": [self._class_row(self.EMPTY_ID, "Algebra")],
            "learning_objectives": [
                self._objective("lo-2", self.EMPTY_ID, "A1", "Alpha"),
            ],
            "enrollments": [],
            "grades": [],
            "assignment_objectives": [link],
            "assignments": [self._assignment(
                "asg-linked", "Linked Quiz", "HW 1", "2026-10-01", [link], "mastery_opp",
                self.EMPTY_ID,
            )],
        }
        response, calls, context = self._page(store, self.EMPTY_ID)
        page = response.get_data(as_text=True)
        raw_roster, roster = self._roster_json(page)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.NO_GRADE_CALLS)
        self.assertEqual(roster, [])
        self.assertEqual(raw_roster, "[]")
        self.assertEqual(context["roster"], [])
        self.assertNotIn("grades", calls)

    def test_no_objectives_skips_the_grades_read(self):
        store = {
            "classes": [self._class_row(self.NONE_ID, "Algebra")],
            "learning_objectives": [],
            "enrollments": [self._enrollment(
                self.NONE_ID, "enr-ada", "stu-ada", False,
                self._profile("stu-ada", "Ada, Ann"),
            )],
            "grades": [],
            "assignment_objectives": [],
            "assignments": [self._assignment(
                "asg-bare", "Bare Exam", "", "2026-10-02", [], "exam",
                self.NONE_ID,
            )],
        }
        response, calls, context = self._page(store, self.NONE_ID)
        page = response.get_data(as_text=True)
        _raw, roster = self._roster_json(page)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.NO_GRADE_CALLS)
        self.assertEqual(calls.count("learning_objectives"), 0)
        self.assertEqual(roster, [{"id": "stu-ada", "full_name": "Ada, Ann"}])
        self.assertEqual(context["assignments"][0]["assignment_objectives"], [])
        self.assertNotIn("grades", calls)

    def test_other_instructors_class_redirects_home(self):
        store = {
            "classes": [self._class_row(self.CLASS_ID, "Algebra", instructor_id="inst-other")],
            "learning_objectives": [], "enrollments": [], "grades": [],
            "assignment_objectives": [], "assignments": [],
        }
        response, calls, context = self._page(store, self.CLASS_ID)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/instructor/dashboard", response.headers["Location"])
        self.assertEqual(calls, ["classes"])
        self.assertIsNone(context)


class TestSpeedGraderReads(unittest.TestCase):
    CLASS_ID = "class-sg"
    MUTED_ID = "class-sg-muted"
    EMPTY_ID = "class-sg-empty"
    NONE_ID = "class-sg-none"
    CALLS = [
        "classes", "classes", "enrollments", "assignments",
        "free_passes", "learning_objectives",
    ]
    MUTED_CALLS = [
        "classes", "classes", "enrollments", "assignments", "learning_objectives",
    ]
    EMPTY_CALLS = [
        "classes", "classes", "enrollments", "assignments", "learning_objectives",
    ]
    NONE_CALLS = [
        "classes", "classes", "enrollments", "assignments",
        "free_passes", "learning_objectives",
    ]

    def _class_row(self, class_id, name, auto_convert_m=False, instructor_id="inst-1"):
        return {
            "id": class_id, "instructor_id": instructor_id, "name": name,
            "semester": "Fall", "days": "MWF", "section_number": "1",
            "auto_convert_m": auto_convert_m, "is_online": False,
        }

    def _objective(self, lo_id, class_id, vendor_code, name):
        return {
            "id": lo_id, "class_id": class_id, "vendor_code": vendor_code,
            "name": name, "description": "%s text" % name, "required_ms": 2,
        }

    def _link(self, assignment_id, lo_id):
        return {
            "assignment_id": assignment_id,
            "learning_objective_id": lo_id,
            "assignments": {"class_id": self.CLASS_ID},
            "learning_objectives": {
                "id": lo_id, "vendor_code": lo_id, "description": "",
            },
        }

    def _assignment(self, assignment_id, name, homework_group, created_at, links, assignment_type, class_id=None):
        return {
            "id": assignment_id, "class_id": class_id or self.CLASS_ID, "name": name,
            "homework_group": homework_group, "date_returned": "2026-10-17",
            "revision_due": "2026-10-24", "created_at": created_at,
            "assignment_type": assignment_type, "assignment_objectives": links,
        }

    def _enrollment(self, class_id, enrollment_id, student_id, muted, profiles):
        return {
            "id": enrollment_id, "class_id": class_id, "student_id": student_id,
            "muted": muted, "profiles": profiles,
        }

    def _profile(self, student_id, full_name):
        return {
            "id": student_id, "full_name": full_name,
            "role": "student", "email": "student@example.edu",
        }

    def _store(self, auto_convert_m=False):
        link_b = self._link("asg-linked", "lo-1")
        link_a = self._link("asg-linked", "lo-2")
        return {
            "classes": [self._class_row(self.CLASS_ID, "Speed Class", auto_convert_m)],
            "learning_objectives": [
                self._objective("lo-1", self.CLASS_ID, "B2", "Beta"),
                self._objective("lo-2", self.CLASS_ID, "A1", "Alpha"),
                self._objective("lo-9", self.CLASS_ID, "C3", "Gamma"),
            ],
            "enrollments": [
                self._enrollment(self.CLASS_ID, "enr-0-ghost", "stu-ghost", False, None),
                self._enrollment(
                    self.CLASS_ID, "enr-1-bea", "stu-bea", False,
                    self._profile("stu-bea", "Bea, Bo"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-2-ada", "stu-ada", False,
                    self._profile("stu-ada", "Ada, Ann"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-3-mute", "stu-mute", True,
                    self._profile("stu-mute", "Mute, Mo"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-4-pad", "stu-pad", False,
                    self._profile(" stu-pad ", "Pad, Pat"),
                ),
                self._enrollment(
                    self.CLASS_ID, "enr-5-blank", "stu-blank", False,
                    self._profile("stu-blank", "  "),
                ),
            ],
            "grades": [{
                "id": "g-ada", "student_id": "stu-ada",
                "learning_objective_id": "lo-2", "top_score": "ZQ",
                "second_score": None, "counts_for_mastery": True,
            }],
            "free_passes": [
                {"class_id": self.CLASS_ID, "student_id": "stu-bea", "passes_used": 1},
                {"class_id": self.CLASS_ID, "student_id": "stu-mute", "passes_used": 2},
            ],
            "assignment_objectives": [link_b, link_a],
            "assignments": [
                self._assignment("asg-bare", "Bare Exam", "", "2026-10-02", [], "exam"),
                self._assignment(
                    "asg-linked", "Linked Quiz", "HW 1", "2026-10-01",
                    [link_b, link_a], "mastery_opp",
                ),
            ],
        }

    def _page(self, store, class_id):
        from flask import template_rendered
        from app import models
        from app.routes import grading as r
        calls = []
        admin = _class_detail_client(store, calls, [])
        app = create_app()
        app.config["TESTING"] = True
        captured = {}

        def grab(sender, template, context, **kwargs):
            if getattr(template, "name", "") == "classes/class_speed_grader.html":
                captured["context"] = context

        template_rendered.connect(grab, app)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst-1"
            sess["role"] = "instructor"
        try:
            with unittest.mock.patch.object(r, "supabase_admin", admin), \
                    unittest.mock.patch.object(models, "supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.free_passes.supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.class_data.supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.class_access.supabase_admin", admin):
                response = client.get("/class/%s/speed_grader" % class_id)
        finally:
            template_rendered.disconnect(grab, app)
        return response, calls, captured.get("context")

    def _student_fields(self, students):
        return [
            {
                "id": student.get("id"),
                "name": student.get("name"),
                "passes_remaining": student.get("passes_remaining"),
            }
            for student in students
        ]

    def _headers(self, page):
        import re
        return re.findall(
            r'data-lo="([^"]*)" data-lo-id="([^"]*)" data-lo-subtitle="([^"]*)"',
            page,
        )

    def _vendor_codes(self, page):
        import re
        return re.findall(
            r'text-xs font-bold text-slate-800 dark:text-white">([^<]*)</div>',
            page,
        )

    def _assignment_json(self, page):
        import json
        raw = page.split('id="assignmentData" type="application/json">', 1)[1]
        raw = raw.split("</script>", 1)[0]
        return json.loads(raw)

    def _assignment_fields(self, assignment):
        return {
            "id": assignment["id"],
            "name": assignment["name"],
            "homework_group": assignment.get("homework_group"),
            "assignment_type": assignment.get("assignment_type"),
            "learning_objective_ids": [
                link.get("learning_objective_id")
                for link in (assignment.get("assignment_objectives") or [])
            ],
        }

    def _expected_students(self):
        return [
            {"id": "stu-ada", "name": "Ada, Ann", "passes_remaining": 2},
            {"id": "stu-bea", "name": "Bea, Bo", "passes_remaining": 1},
            {"id": " stu-pad ", "name": "Pad, Pat", "passes_remaining": 2},
            {"id": "stu-blank", "name": "Unnamed student", "passes_remaining": 2},
        ]

    def _expected_assignments(self):
        return [
            {
                "id": "asg-linked", "name": "Linked Quiz", "homework_group": "HW 1",
                "assignment_type": "mastery_opp",
                "learning_objective_ids": ["lo-1", "lo-2"],
            },
            {
                "id": "asg-bare", "name": "Bare Exam", "homework_group": "",
                "assignment_type": "exam", "learning_objective_ids": [],
            },
        ]

    def test_active_students_full_pool_and_convert_flag_off(self):
        import re
        response, calls, context = self._page(self._store(False), self.CLASS_ID)
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.CALLS)
        self.assertEqual(context["class_name"], "Speed Class")
        self.assertNotIn("Speed Class", page)
        self.assertEqual(context["auto_convert_m"], False)
        self.assertIn('id="autoConvertMJson">false<', page)
        js_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(js_path, encoding="utf-8") as handle:
            page_js = handle.read()
        self.assertIn(
            "const AUTO_CONVERT_M = JSON.parse(document.getElementById('autoConvertMJson').textContent);",
            page_js,
        )
        self.assertEqual(self._student_fields(context["students"]), self._expected_students())
        self.assertEqual(
            re.findall(r'data-student-row data-student-id="([^"]*)"', page),
            ["stu-ada", "stu-bea", " stu-pad ", "stu-blank"],
        )
        self.assertIn("Unnamed student", page)
        self.assertNotIn("Mute, Mo", page)
        self.assertNotIn("stu-ghost", page)
        self.assertNotIn("ZQ", _page_without_csrf(page))
        self.assertEqual(
            [(lo["id"], lo["name"], lo["vendor_code"]) for lo in context["lo_names"]],
            [("lo-2", "Alpha", "A1"), ("lo-1", "Beta", "B2"), ("lo-9", "Gamma", "C3")],
        )
        self.assertEqual(self._headers(page), [
            ("Alpha", "lo-2", "Alpha"),
            ("Beta", "lo-1", "Beta"),
            ("Gamma", "lo-9", "Gamma"),
        ])
        self.assertEqual(self._vendor_codes(page), ["A1", "B2", "C3"])
        self.assertEqual(
            [self._assignment_fields(row) for row in self._assignment_json(page)],
            self._expected_assignments(),
        )
        self.assertEqual(
            [self._assignment_fields(row) for row in context["assignments"]],
            self._expected_assignments(),
        )

    def test_failed_free_pass_lookup_logs_and_shows_the_full_allowance(self):
        from flask import template_rendered
        from app import models
        from app.routes import grading as r
        store = self._store()
        calls = []
        admin = _class_detail_client(store, calls, [])
        real_table = admin.table.side_effect

        def table(name):
            query = real_table(name)
            if name == "free_passes":
                def fail_execute():
                    calls.append("free_passes")
                    raise RuntimeError("free passes down")
                query.execute = fail_execute
            return query

        admin.table.side_effect = table
        app = create_app()
        app.config["TESTING"] = True
        captured = {}

        def grab(sender, template, context, **kwargs):
            if getattr(template, "name", "") == "classes/class_speed_grader.html":
                captured["context"] = context

        template_rendered.connect(grab, app)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = "inst-1"
            sess["role"] = "instructor"
        try:
            with unittest.mock.patch.object(r, "supabase_admin", admin), \
                    unittest.mock.patch.object(models, "supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.free_passes.supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.class_data.supabase_admin", admin), \
                    unittest.mock.patch("app.helpers.class_access.supabase_admin", admin), \
                    self.assertLogs("app.helpers.free_passes", level="ERROR") as logged:
                response = client.get("/class/%s/speed_grader" % self.CLASS_ID)
        finally:
            template_rendered.disconnect(grab, app)
        self.assertTrue(any(
            "free pass lookup failed for class %s" % self.CLASS_ID in line
            for line in logged.output
        ))
        self.assertEqual(response.status_code, 200)
        shown = self._student_fields(captured["context"]["students"])
        self.assertEqual(
            [row["id"] for row in shown],
            [row["id"] for row in self._expected_students()],
        )
        self.assertEqual([row["passes_remaining"] for row in shown], [2, 2, 2, 2])
        self.assertEqual(self._expected_students()[0]["passes_remaining"], 2)
        self.assertEqual(self._expected_students()[1]["passes_remaining"], 1)

    def test_convert_flag_on_does_not_change_the_students(self):
        response, calls, context = self._page(self._store(True), self.CLASS_ID)
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.CALLS)
        self.assertEqual(context["auto_convert_m"], True)
        self.assertIn('id="autoConvertMJson">true<', page)
        self.assertEqual(self._student_fields(context["students"]), self._expected_students())

    def test_every_muted_enrollment_skips_free_passes(self):
        store = {
            "classes": [self._class_row(self.MUTED_ID, "Speed Class")],
            "learning_objectives": [
                self._objective("lo-2", self.MUTED_ID, "A1", "Alpha"),
            ],
            "enrollments": [self._enrollment(
                self.MUTED_ID, "enr-mute", "stu-mute", True,
                self._profile("stu-mute", "Mute, Mo"),
            )],
            "grades": [],
            "free_passes": [
                {"class_id": self.MUTED_ID, "student_id": "stu-mute", "passes_used": 2},
            ],
            "assignment_objectives": [],
            "assignments": [],
        }
        response, calls, context = self._page(store, self.MUTED_ID)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.MUTED_CALLS)
        self.assertEqual(context["students"], [])
        self.assertNotIn("free_passes", calls)

    def test_no_enrollments_skips_grades_and_free_passes(self):
        store = {
            "classes": [self._class_row(self.EMPTY_ID, "Speed Class")],
            "learning_objectives": [
                self._objective("lo-2", self.EMPTY_ID, "A1", "Alpha"),
            ],
            "enrollments": [],
            "grades": [],
            "free_passes": [],
            "assignment_objectives": [],
            "assignments": [self._assignment(
                "asg-bare", "Bare Exam", "", "2026-10-02", [], "exam", self.EMPTY_ID,
            )],
        }
        response, calls, context = self._page(store, self.EMPTY_ID)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.EMPTY_CALLS)
        self.assertEqual(context["students"], [])
        self.assertNotIn("grades", calls)
        self.assertNotIn("free_passes", calls)

    def test_no_objectives_still_reads_free_passes(self):
        store = {
            "classes": [self._class_row(self.NONE_ID, "Speed Class")],
            "learning_objectives": [],
            "enrollments": [self._enrollment(
                self.NONE_ID, "enr-ada", "stu-ada", False,
                self._profile("stu-ada", "Ada, Ann"),
            )],
            "grades": [],
            "free_passes": [],
            "assignment_objectives": [],
            "assignments": [],
        }
        response, calls, context = self._page(store, self.NONE_ID)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, self.NONE_CALLS)
        self.assertEqual(context["lo_names"], [])
        self.assertEqual(self._student_fields(context["students"]), [
            {"id": "stu-ada", "name": "Ada, Ann", "passes_remaining": 2},
        ])
        self.assertNotIn("grades", calls)

    def test_other_instructors_class_redirects_home(self):
        store = {
            "classes": [self._class_row(self.CLASS_ID, "Speed Class", instructor_id="inst-other")],
            "learning_objectives": [], "enrollments": [], "grades": [],
            "free_passes": [], "assignment_objectives": [], "assignments": [],
        }
        response, calls, context = self._page(store, self.CLASS_ID)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/instructor/dashboard", response.headers["Location"])
        self.assertEqual(calls, ["classes"])
        self.assertIsNone(context)

    def test_assignment_query_selects_that_option_and_its_type(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        start = src.find("function initSpeedGraderAssignmentTypeFilter() {")
        self.assertGreater(start, -1)
        end = src.find("\n})();", start)
        self.assertGreater(end, start)
        body = src[start:end]
        requested = body.find(
            "const requested = (new URLSearchParams(window.location.search).get('assignment') || '').trim();"
        )
        self.assertGreater(requested, -1)
        match_at = body.find("if (match) {", requested)
        self.assertGreater(match_at, -1)
        match_return = body.find("return;", match_at)
        match_body = body[match_at:match_return]
        self.assertIn("select.value = requested;", match_body)
        self.assertIn(
            "setAssignmentTypeFilter(\n"
            "        match.getAttribute('data-assignment-type'),\n"
            "        { force: true, skipUnsavedGuard: true }\n"
            "      );",
            match_body,
        )
        self.assertLess(
            match_body.find("select.value = requested;"),
            match_body.find("setAssignmentTypeFilter("),
        )
        initial = body.find("let initial = 'mastery_opp';")
        self.assertGreater(initial, match_return)
        self.assertIn(
            "setAssignmentTypeFilter(initial, { force: true, skipUnsavedGuard: true });",
            body[initial:],
        )

    def test_assignment_query_loads_requested_id_before_grades(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "app", "static", "js", "class_speed_grader.js",
        )
        with open(path, encoding="utf-8") as handle:
            src = handle.read()
        start = src.find("function initSpeedGraderAssignmentTypeFilter() {")
        self.assertGreater(start, -1)
        end = src.find("\n})();", start)
        self.assertGreater(end, start)
        body = src[start:end]
        requested = body.find(
            "const requested = (new URLSearchParams(window.location.search).get('assignment') || '').trim();"
        )
        self.assertGreater(requested, -1)
        match_at = body.find("if (match) {", requested)
        self.assertGreater(match_at, -1)
        match_body = body[match_at:body.find("return;", match_at)]
        value_at = match_body.find("select.value = requested;")
        last_at = match_body.find("assignmentFilterLastValue = select.value;")
        load_at = match_body.find("setAssignmentTypeFilter(")
        problems = []
        if value_at < 0 or last_at < 0 or load_at < 0 or not (value_at < last_at < load_at):
            problems.append(
                "match branch must set select.value and assignmentFilterLastValue before setAssignmentTypeFilter"
            )
        if "filterByAssignment(" in match_body:
            problems.append(
                "match branch must load grades once, through setAssignmentTypeFilter only"
            )
        filter_at = src.find("function filterByAssignment() {")
        self.assertGreater(filter_at, -1)
        filter_end = src.find("\n// Prefer Mastery Opportunities on load", filter_at)
        self.assertGreater(filter_end, filter_at)
        filter_body = src[filter_at:filter_end]
        handler = filter_body.find(".then(data => {")
        guard_at = filter_body.find(
            "if (getActiveAssignmentId() !== String(gradesRequestId || '').trim()) return;"
        )
        hw_at = filter_body.find("hwScoresMap = hwScores;")
        if (
            "const gradesRequestId = assignmentId;" not in filter_body
            or handler < 0
            or guard_at < 0
            or hw_at < 0
            or not (handler < guard_at < hw_at)
        ):
            problems.append(
                "filterByAssignment must ignore a response when the selected assignment changed"
            )
        self.assertEqual(problems, [])
