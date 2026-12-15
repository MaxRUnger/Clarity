import logging
from typing import Any, Dict, List, Tuple

from app.helpers.authentication import supabase_admin
from app.helpers.gradesheet_csv import _gradesheet_letter_map_from_rows
from app.helpers.paging import fetch_all_rows

logger = logging.getLogger(__name__)


def _gradesheet_letter_map_for_assignment(
    assignment_id: str,
    students: List[Dict[str, Any]],
    learning_objectives: List[Dict[str, Any]],
) -> Dict[Tuple[str, str], str]:
    letter_map: Dict[Tuple[str, str], str] = {}
    lo_ids = [str(lo.get("id") or "").strip() for lo in learning_objectives if lo.get("id")]
    student_ids = [str(s.get("id") or "").strip() for s in students if s.get("id")]
    if not lo_ids or not student_ids:
        return letter_map
    try:
        grade_rows: List[Dict[str, Any]] = []
        chunk = 100
        for i in range(0, len(student_ids), chunk):
            batch = student_ids[i:i + chunk]
            # One chunk of 100 students can still be more than 1000 grade rows.
            grade_rows.extend(fetch_all_rows(
                supabase_admin.table("grades")
                .select("id, student_id, learning_objective_id, top_score, counts_for_mastery")
                .eq("assignment_id", assignment_id)
                .in_("student_id", batch)
                .in_("learning_objective_id", lo_ids)
                .order("id")
            ))
        letter_map = _gradesheet_letter_map_from_rows(grade_rows)
    except Exception as e:
        logger.error(
            "gradesheet export: failed to load grades for assignment %s: %s",
            assignment_id, e,
        )
        letter_map = {}
    return letter_map


def _canvas_grade_map_for_assignment(
    assignment_id: str,
    students: List[Dict[str, Any]],
    learning_objectives: List[Dict[str, Any]],
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """top_score and counts_for_mastery for this assignment.

    A later null or blank top_score does not erase an earlier letter.
    Stored M is not rewritten to I.
    """
    grade_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    lo_ids = [str(lo.get("id") or "").strip() for lo in learning_objectives if lo.get("id")]
    student_ids = [str(s.get("id") or "").strip() for s in students if s.get("id")]
    if not lo_ids or not student_ids:
        return grade_map
    try:
        grade_rows: List[Dict[str, Any]] = []
        chunk = 100
        for i in range(0, len(student_ids), chunk):
            batch = student_ids[i:i + chunk]
            grade_rows.extend(fetch_all_rows(
                supabase_admin.table("grades")
                .select("id, student_id, learning_objective_id, top_score, counts_for_mastery")
                .eq("assignment_id", assignment_id)
                .in_("student_id", batch)
                .in_("learning_objective_id", lo_ids)
                .order("id")
            ))
        for grade in grade_rows:
            sid = str(grade.get("student_id") or "").strip()
            lo_id = str(grade.get("learning_objective_id") or "").strip()
            letter = str(grade.get("top_score") or "").strip()
            if sid and lo_id and letter:
                grade_map[(sid, lo_id)] = {
                    "top_score": letter,
                    "counts_for_mastery": grade.get("counts_for_mastery"),
                }
    except Exception as exc:
        logger.error(
            "canvas export: failed to load grades for assignment %s: %s",
            assignment_id,
            type(exc).__name__,
        )
        raise
    return grade_map


def _stored_canvas_letter_points(class_id: str):
    """The stored points value, including null. Raises when the row is missing or the query fails."""
    try:
        resp = (
            supabase_admin.table("classes")
            .select("canvas_letter_points")
            .eq("id", class_id)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        logger.error(
            "canvas export: letter points lookup failed class_id=%s: %s",
            class_id,
            type(exc).__name__,
        )
        raise
    rows = resp.data or []
    if not rows:
        logger.error("canvas export: class row missing class_id=%s", class_id)
        raise LookupError("class row missing")
    return rows[0].get("canvas_letter_points")
