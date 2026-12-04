"""Domain models / data-access helpers.

These classes are intentionally thin façades over Supabase queries. They are
*not* ORM models — they exist to:

  - Centralize the Supabase select shape so routes don't accidentally over-
    select columns (every byte saved here matters at scale and on free tiers).
  - Encapsulate the grading rules (M/MR/RQ semantics, HW thresholds,
    revision eligibility) so the same rule is enforced everywhere.

All write paths use the service-role client (``supabase_admin``); ownership /
authorization is enforced upstream by helpers in ``app/routes``.
"""

import logging
import re
from datetime import timedelta
from typing import List, Optional, Dict, Any

from app.helpers.authentication import supabase_admin
from app.helpers.lo_order import lo_sort_key
from app.helpers.paging import fetch_all_rows

logger = logging.getLogger(__name__)

# Assignment type labels stored on assignments.assignment_type.
# All three types share the same LO selection and grading path.
ASSIGNMENT_TYPES = ('mastery_opp', 'exam', 'project')

DEFAULT_REQUIRED_MS = 2


class Course:
    @staticmethod
    def get_all_for_instructor(instructor_id):
        """Fetches all classes taught by a specific instructor."""
        response = supabase_admin.table("classes").select("*").eq("instructor_id", instructor_id).execute()
        return response.data

    @staticmethod
    def get_lo_ids_for_class(class_id):
        """Return learning-objective IDs for a class."""
        try:
            resp = (
                supabase_admin.table("learning_objectives")
                .select("id")
                .eq("class_id", class_id)
                .execute()
            )
            return [lo["id"] for lo in (resp.data or []) if lo.get("id")]
        except Exception as e:
            logger.error("get_lo_ids_for_class failed for class %s: %s", class_id, e)
            return []

    @staticmethod
    def get_all_lo_ids_for_class(class_id):
        """Return every LO id for the class.

        Use for cleanup paths (delete student/class, HW-pass promotion).
        """
        try:
            resp = (
                supabase_admin.table("learning_objectives")
                .select("id")
                .eq("class_id", class_id)
                .execute()
            )
            return [lo["id"] for lo in (resp.data or []) if lo.get("id")]
        except Exception as e:
            logger.error(
                "get_all_lo_ids_for_class failed for class %s: %s", class_id, e
            )
            return []

    @staticmethod
    def get_learning_objectives(class_id):
        """Return learning objectives for a class."""
        try:
            rows = fetch_all_rows(
                supabase_admin.table("learning_objectives")
                .select("id, name, vendor_code, description, required_ms")
                .eq("class_id", class_id)
                .order("id")
            )
            rows.sort(key=lo_sort_key)
            return rows
        except Exception as e:
            logger.error(
                "get_learning_objectives failed for class %s: %s", class_id, e
            )
            return []

    @staticmethod
    def load_class_record(class_id):
        """Return the class row, or None when that id has no row."""
        response = (
            supabase_admin.table("classes")
            .select(
                "id, name, semester, days, section_number, "
                "auto_convert_m, is_online"
            )
            .eq("id", class_id)
            .execute()
        )
        if not response.data:
            return None
        return response.data[0]

    @staticmethod
    def load_enrollments(class_id):
        """Enrollment rows for the class, with profiles and no grades."""
        return fetch_all_rows(
            supabase_admin.table("enrollments").select(
                "id, class_id, student_id, muted, profiles(id, full_name, role, email, email_set_at)"
            ).eq("class_id", class_id).order("id")
        )

    @staticmethod
    def get_full_class_data(class_id):
        """Fetches a class, its learning objectives, and all enrolled students with their grades.

        The class LO pool always comes from ``get_learning_objectives``. Nested
        ``classes → learning_objectives`` embeds are not used for the pool.
        """
        try:
            class_data = Course.load_class_record(class_id)
            if not class_data:
                return None

            pool_los = Course.get_learning_objectives(class_id) or []
            class_data["learning_objectives"] = pool_los
            class_lo_ids = {
                str(lo.get("id"))
                for lo in pool_los
                if lo.get("id")
            }

            enrollments = Course.load_enrollments(class_id)

            # One in_() instead of one query per enrolled student. Grades are
            # limited to this class's learning objectives in the query below.
            student_ids = [
                e['profiles']['id']
                for e in enrollments
                if isinstance(e.get('profiles'), dict) and e['profiles'].get('id')
            ]
            grades_by_student = {}
            if student_ids:
                # Empty pool: do not load grades. An empty id list must not fall
                # open and pull other classes' rows for these students.
                grade_rows: List[Dict[str, Any]] = []
                if class_lo_ids:
                    lo_id_list = list(class_lo_ids)
                    grade_rows = fetch_all_rows(
                        supabase_admin.table("grades").select(
                            "student_id, learning_objective_id, top_score, second_score, "
                            "counts_for_mastery, "
                            "learning_objectives(id, name, vendor_code, required_ms)"
                        ).in_("student_id", student_ids).in_(
                            "learning_objective_id", lo_id_list
                        ).order("id")
                    )
                for grade in grade_rows:
                    grades_by_student.setdefault(grade["student_id"], []).append(grade)

            for enrollment in enrollments:
                profile = enrollment.get('profiles')
                if isinstance(profile, dict) and profile.get('id'):
                    profile['grades'] = grades_by_student.get(profile['id'], [])

            class_data['enrollments'] = enrollments
            return class_data

        except Exception as e:
            logger.error("Database error in get_full_class_data: %s", e, exc_info=True)
            return None

    @staticmethod
    def get_assignment_lo_ids(assignment_id):
        """Return learning_objective_id strings linked via assignment_objectives.

        Model-layer equivalent of routes._assignment_lo_ids (no request cache).
        """
        if not assignment_id:
            return []
        try:
            # One assignment links each objective once, so this column is a
            # unique page order for the filtered read.
            ao_rows = fetch_all_rows(
                supabase_admin.table("assignment_objectives")
                .select("learning_objective_id")
                .eq("assignment_id", assignment_id)
                .order("learning_objective_id")
            )
            return [
                str(r["learning_objective_id"])
                for r in ao_rows
                if r.get("learning_objective_id")
            ]
        except Exception as e:
            logger.error(
                "get_assignment_lo_ids: failed for assignment %s: %s",
                assignment_id, e,
            )
            return []


class Grade:
    @staticmethod
    def is_mastery_mark(mark):
        """True for M and MR (both count as a demonstrated mastery for an assignment)."""
        return mark in ('M', 'MR')

    @staticmethod
    def normalize_score(score):
        """Normalize an incoming grade value to the allowed mastery codes.

        Accepts numeric scores (e.g. 82, 99.2) and converts them to a mastery band.
        Also accepts already-normalized values like 'M', 'MR', 'P', 'X', or 'R'.
        """
        if score is None:
            return None

        if isinstance(score, (int, float)) or (isinstance(score, str) and score.replace('.', '', 1).isdigit()):
            try:
                val = float(score)
                # Simple mapping: high values become Mastered, else needs review
                if val >= 70:
                    return 'M'
                if val >= 50:
                    return 'R'
                return 'P'
            except (TypeError, ValueError):
                pass

        # Otherwise assume it's already one of the allowed codes
        if isinstance(score, str):
            score = score.strip().upper()
            if score in ('M', 'MR', 'R', 'Q', 'RQ', 'P', 'X', 'A', 'I'):
                return score

        return None

    @staticmethod
    def get_revision_candidates(class_id, today, lo_ids: Optional[List[str]] = None):
        """Return eligible R, Q, and RQ grades whose revision_due is on or before today+7.

        `today` is the calendar date for this report. Overdue, due today, and due
        in 1 through 7 days all fall in that window. The homework gate is unchanged:
        the score must be at least 75, and a free pass does not qualify.

        Batched: loads all needed assignment/homework-group data and homework_scores in a
        small fixed number of queries instead of per-assignment queries inside a loop.
        """
        horizon = (today + timedelta(days=7)).isoformat()
        try:
            if lo_ids is None:
                lo_ids = [
                    str(lo_id)
                    for lo_id in Course.get_all_lo_ids_for_class(class_id)
                    if lo_id
                ]
            else:
                lo_ids = [str(lo_id) for lo_id in lo_ids if lo_id]
            if not lo_ids:
                return []
            grade_rows = fetch_all_rows(
                supabase_admin.table("grades").select(
                    "student_id, top_score, assignment_id, hw_score_at_entry, "
                    "assignments(id, name, revision_due, homework_group, class_id), "
                    "learning_objectives(id, name, vendor_code)"
                ).in_("top_score", ["R", "Q", "RQ"]).in_(
                    "learning_objective_id", lo_ids
                ).order("id")
            )

            assignment_ids = sorted({
                grade.get('assignment_id') for grade in grade_rows if grade.get('assignment_id')
            })
            if not assignment_ids:
                return []

            hg_by_assignment: Dict[str, str] = {}
            wanted = set(assignment_ids)
            for grade in grade_rows:
                aid = grade.get("assignment_id")
                if aid not in wanted or aid in hg_by_assignment:
                    continue
                assignment = grade.get("assignments") or {}
                if assignment.get("class_id") != class_id:
                    continue
                hg_by_assignment[aid] = (
                    Homework.homework_score_storage_key(assignment, aid) or aid
                )

            # Determine sibling assignment IDs (legacy keys) for each homework group, in one query per class.
            unique_groups = sorted({v for v in hg_by_assignment.values() if v})
            sibling_ids_by_group: Dict[str, List[str]] = {}
            if unique_groups:
                try:
                    wanted = set(unique_groups)
                    class_rows = fetch_all_rows(
                        supabase_admin.table("assignments")
                        .select("id, homework_group")
                        .eq("class_id", class_id)
                        .order("id")
                    )
                    for row in class_rows:
                        rid = str(row.get("id") or "").strip()
                        if not rid:
                            continue
                        group = Homework.homework_score_storage_key(row, rid)
                        if group in wanted:
                            sibling_ids_by_group.setdefault(group, []).append(rid)
                except Exception as e:
                    logger.error("Bulk sibling-assignment lookup failed: %s", e)

            # Collect every key under which homework_scores might exist for these groups.
            group_keys: set = set()
            for group, sibling_ids in sibling_ids_by_group.items():
                group_keys.add(group)
                for sid in sibling_ids:
                    group_keys.add(sid)
            for aid in assignment_ids:
                group_keys.add(aid)

            scores_by_key: Dict[str, Dict[str, Any]] = {}
            if group_keys:
                try:
                    CHUNK = 200
                    keys_list = list(group_keys)
                    for i in range(0, len(keys_list), CHUNK):
                        batch = keys_list[i:i + CHUNK]
                        sresp = (
                            supabase_admin.table("homework_scores")
                            .select("student_id, score_pct, homework_group")
                            .eq("class_id", class_id)
                            .in_("homework_group", batch)
                            .execute()
                        )
                        for r in (sresp.data or []):
                            raw_key = r.get('homework_group')
                            indexed = Homework.normalize_homework_group(raw_key) or raw_key
                            sid = r.get('student_id')
                            if not indexed or not sid:
                                continue
                            scores_by_key.setdefault(indexed, {})[sid] = r.get('score_pct')
                except Exception as e:
                    logger.error("Bulk homework_scores lookup failed: %s", e)

            def _hw_map_for_assignment(aid: str) -> Dict[str, Any]:
                """Match the same precedence as Homework.get_hw_scores_map_for_assignment.

                The order matters: legacy rows keyed by sibling assignment-id
                are loaded first so a newer row keyed by the shared homework
                group string wins. Mixing the order would silently revert a
                student's HW% to a stale value.
                """
                hg = hg_by_assignment.get(aid) or aid
                merged: Dict[str, Any] = {}
                if hg and hg != aid and hg in unique_groups:
                    for sib_id in sibling_ids_by_group.get(hg, []):
                        merged.update(scores_by_key.get(sib_id, {}))
                    merged.update(scores_by_key.get(hg, {}))
                else:
                    merged.update(scores_by_key.get(aid, {}))
                return merged

            hw_by_assignment: Dict[str, Dict[str, Any]] = {}
            for aid in assignment_ids:
                hw_by_assignment[aid] = _hw_map_for_assignment(aid)

            candidates = []
            for grade in grade_rows:
                assignment = grade.get('assignments') or {}
                rev_due = assignment.get('revision_due') or ""
                if not rev_due or rev_due > horizon:
                    continue
                aid = grade.get('assignment_id')
                snapshot = grade.get('hw_score_at_entry')
                if snapshot is None:
                    score = hw_by_assignment.get(aid, {}).get(grade['student_id'])
                else:
                    score = snapshot
                if not Homework.is_revision_to_m_eligible_hw_score(score):
                    continue
                lo = grade.get('learning_objectives') or {}
                candidates.append({
                    'student_id': grade['student_id'],
                    'assignment_id': grade.get('assignment_id') or '',
                    'assignment_name': assignment.get('name', ''),
                    'revision_due': rev_due,
                    'learning_objective_id': lo.get('id') or '',
                    'lo_code': (lo.get('vendor_code') or '').strip(),
                    'lo_objective_name': (lo.get('name') or '').strip(),
                    'lo_name': lo.get('vendor_code') or lo.get('name', 'Unknown LO'),
                    'top_score': grade.get('top_score') or '',
                })
            return candidates
        except Exception as e:
            logger.error("Error fetching revision candidates: %s", e)
            return []

class Homework:
    # The two HW thresholds are *intentionally* different. The lower threshold
    # gates ordinary in-class marks (R/RQ/P/X/A) and may be unlocked by a "free
    # pass" (-1) — the student earns credit for showing up even if HW % is
    # low. The higher threshold gates the *upgrade* to mastery (M/MR), which
    # cannot be unlocked by a free pass: actually demonstrating mastery
    # requires real homework engagement.
    EXAM_GRADE_HW_THRESHOLD = 65
    REVISION_TO_M_HW_THRESHOLD = 75

    @staticmethod
    def normalize_homework_group(raw) -> Optional[str]:
        """Normalize a free-form homework/assignment-group label.

        Trims and collapses internal whitespace only; any non-empty label is
        valid (homework_group is a free-form grouping key, not a fixed list).
        """
        if raw is None:
            return None
        s = re.sub(r"\s+", " ", str(raw).strip())
        return s or None

    @staticmethod
    def homework_score_storage_key(assignment_row, assignment_id) -> Optional[str]:
        """Key stored in homework_scores.homework_group for this assignment.

        A label is trimmed and internal whitespace is collapsed. A blank label
        uses the stripped assignment id. Case is unchanged.
        """
        raw = assignment_row.get("homework_group") if assignment_row else None
        label = Homework.normalize_homework_group(raw)
        if label:
            return label
        aid = str(assignment_id or "").strip()
        return aid or None

    HW_PREV_HEADER = "HW prev"
    HW_SNAPSHOT_HEADER = "HW %"
    HW_CURRENT_HEADER = "HW % (CUR)"
    LIVE_HW_HEADER_KEYS = ("hw", "hwcur", "hw%(cur)")

    @staticmethod
    def is_hw_prev_header(name) -> bool:
        """True only for the snapshot header "HW %" or the old "HW prev" column."""
        if name is None:
            return False
        collapsed = re.sub(r"\s+", " ", str(name).strip()).lower()
        return collapsed in ("hw %", "hw prev")

    @staticmethod
    def is_import_sheet_hw_column(name) -> bool:
        """True for sheet headers that represent the live homework score, not a mastery LO.

        Used by the grade-import API so a column like "HW" or "Homework %"
        is stored in homework_scores instead of learning-objective grades.
        Exact "HW %" is the snapshot column. Live headers match with all whitespace removed.
        """
        if not name or not str(name).strip():
            return False
        if Homework.is_hw_prev_header(name):
            return False
        compact = re.sub(r"\s+", "", str(name).strip()).lower()
        if compact in Homework.LIVE_HW_HEADER_KEYS:
            return True
        s = re.sub(r"[%_]+", " ", str(name).strip(), flags=re.I)
        s = re.sub(r"\s+", " ", s).strip()
        n = s.upper()
        if not n or len(n) > 64:
            return False
        if n in (
            "H", "HW", "H W", "HOMEWORK", "HOME WORK", "HOME-WORK", "H WORK",
            "HW SCORE", "HW PCT", "HW PCTG", "HWPCT", "HWPCTG",
        ):
            return True
        if n.startswith("HOMEWORK") or "HOMEWORK" in n:
            return True
        if re.match(r"^HW[-\d]*$", n) or re.match(r"^HW \d", n) or n.startswith("HW "):
            return True
        if re.match(r"^HW\d{1,3}$", n):
            return True
        return False

    @staticmethod
    def parse_import_hw_pct(value) -> Optional[int]:
        """Parse a homework cell to an integer 0–100, or -1 (free pass), or None if not parseable.

        Rejects non-numeric strings so a mistaken letter (e.g. a mastery mark) is not coerced
        into a percentage.
        """
        if value is None:
            return None
        s = str(value).strip()
        if not s:
            return None
        s = s.rstrip("%").strip()
        if not re.match(r"^-?\d+(\.\d+)?$", s):
            return None
        try:
            v = float(s)
        except ValueError:
            return None
        if v == -1 or v == -1.0:
            return -1
        iv = int(round(v))
        return max(0, min(100, iv))

    @staticmethod
    def decide_hw_score_update(current, incoming):
        """Return the import write for one student in one homework group.

        current is the stored score_pct, or None when that student has no row.
        Only incoming is parsed. Equality is float(current) == that parsed
        value. A shift copies current into prev_score_pct unchanged.
        """
        parsed_in = Homework.parse_import_hw_pct(incoming)
        if parsed_in is None:
            return {"action": "unchanged"}
        if current is None:
            return {
                "action": "first_set",
                "score_pct": parsed_in,
                "prev_score_pct": parsed_in,
            }
        if float(current) == parsed_in:
            return {"action": "unchanged"}
        return {
            "action": "shift_and_set",
            "score_pct": parsed_in,
            "prev_score_pct": current,
        }

    @staticmethod
    def is_exam_grade_eligible_hw_score(score):
        """True if the student may receive in-class exam marks for this HW row."""
        if score is None:
            return False
        if score == -1:
            return True
        return score >= Homework.EXAM_GRADE_HW_THRESHOLD

    @staticmethod
    def is_revision_to_m_eligible_hw_score(score):
        """True if the student may receive M or MR (revision to mastery)."""
        if score is None or score == -1:
            return False
        return score >= Homework.REVISION_TO_M_HW_THRESHOLD

    @staticmethod
    def canonicalize_homework_group_for_class(class_id, raw):
        """Normalize a homework_group label, reusing an existing label's exact
        casing for this class if one already matches case-insensitively.

        homework_group is free-form text, but assignments only share one HW %
        per student when their `homework_group` values are byte-identical
        (see resolve_hw_group_storage_key / get_hw_scores_map_for_homework_group).
        Without this, typing "Quiz 1" for one assignment and "quiz 1" for
        another would silently create two separate HW groups even though the
        instructor meant the same one. Returns None if `raw` normalizes to
        nothing.
        """
        candidate = Homework.normalize_homework_group(raw)
        if not candidate:
            return None
        class_id = str(class_id or "").strip()
        if not class_id:
            return candidate
        try:
            resp = (
                supabase_admin.table("assignments")
                .select("homework_group")
                .eq("class_id", class_id)
                .execute()
            )
        except Exception as e:
            logger.error(
                "Error looking up existing homework groups for class %s: %s",
                class_id,
                e,
            )
            return candidate
        target = candidate.lower()
        for row in resp.data or []:
            existing = Homework.normalize_homework_group(row.get("homework_group"))
            if existing and existing.lower() == target:
                return existing
        return candidate

    @staticmethod
    def resolve_hw_group_storage_key(class_id, assignment_id):
        """Return the value stored in homework_scores.homework_group for this assignment.

        All assignments that share the same homework_group label use one HW % row per student.
        If the assignment has no group label, fall back to assignment_id (legacy behavior).
        """
        assignment_id = str(assignment_id or "").strip()
        class_id = str(class_id or "").strip()
        if not assignment_id or not class_id:
            return None
        try:
            resp = supabase_admin.table("assignments").select(
                "homework_group, class_id"
            ).eq("id", assignment_id).limit(1).execute()
        except Exception as e:
            logger.error(
                "Error resolving homework group for assignment %s: %s",
                assignment_id,
                e,
            )
            return None
        if not resp.data:
            return None
        row = resp.data[0]
        if str(row.get("class_id") or "").strip() != class_id:
            return None
        return Homework.homework_score_storage_key(row, assignment_id)

    @staticmethod
    def assignment_ids_for_score_key(class_id, storage_key) -> List[str]:
        """Assignment ids in this class whose score key equals storage_key."""
        class_id = str(class_id or "").strip()
        storage_key = str(storage_key or "").strip()
        if not class_id or not storage_key:
            return []
        rows = fetch_all_rows(
            supabase_admin.table("assignments")
            .select("id, homework_group")
            .eq("class_id", class_id)
            .order("id")
        )
        ids: List[str] = []
        seen = set()
        for row in rows:
            aid = str(row.get("id") or "").strip()
            if not aid or aid in seen:
                continue
            if Homework.homework_score_storage_key(row, aid) == storage_key:
                seen.add(aid)
                ids.append(aid)
        return ids

    @staticmethod
    def _hw_column_map_for_assignment(class_id, assignment_id, column):
        """Return {student_id: column} for the HW group this assignment belongs to.

        Scores are keyed by the shared homework_group string. Rows keyed by assignment UUID
        (older data) are merged in so every assignment in the group shows the same value.

        Order is important: legacy rows are loaded first and the group-keyed
        row is loaded last, so a newer canonical value overrides any stale
        per-assignment entries in the map.
        """
        if column not in ("score_pct", "prev_score_pct"):
            return {}
        try:
            resp = supabase_admin.table("assignments").select("id, homework_group").eq(
                "id", assignment_id
            ).eq("class_id", class_id).limit(1).execute()
            if not resp.data:
                return {}
            row = resp.data[0]
            storage_key = Homework.homework_score_storage_key(row, assignment_id)
            aid = str(assignment_id or "").strip()
            hw_map = {}
            select_cols = "student_id, " + column

            def _merge(rows):
                for r in (rows or []):
                    sid = str(r.get("student_id") or "").strip()
                    if sid:
                        hw_map[sid] = r.get(column)

            if storage_key and storage_key != aid:
                sib_ids = Homework.assignment_ids_for_score_key(class_id, storage_key)
                if sib_ids:
                    leg = fetch_all_rows(
                        supabase_admin.table("homework_scores").select(
                            select_cols
                        ).eq("class_id", class_id).in_("homework_group", sib_ids).order("id")
                    )
                    _merge(leg)
                cur = fetch_all_rows(
                    supabase_admin.table("homework_scores").select(
                        select_cols
                    ).eq("class_id", class_id).eq("homework_group", storage_key).order("id")
                )
                _merge(cur)
            else:
                single = fetch_all_rows(
                    supabase_admin.table("homework_scores").select(
                        select_cols
                    ).eq("class_id", class_id).eq("homework_group", aid or storage_key).order("id")
                )
                _merge(single)
            return hw_map
        except Exception as e:
            logger.error(
                "Error loading homework %s for assignment %s: %s",
                column, assignment_id, e,
            )
            return {}

    @staticmethod
    def load_hw_score_and_prev_maps(class_id, assignment_id, assignment_row):
        """Both homework maps from one read.

        Sibling-id rows are applied first, in homework_scores.id order.
        Group-string rows are applied second and replace a sibling value
        for that student. A blank group uses the assignment id only.
        """
        try:
            storage_key = Homework.homework_score_storage_key(
                assignment_row, assignment_id
            )
            aid = str(assignment_id or "").strip()
            sibling_ids = []
            if storage_key and storage_key != aid:
                sibling_ids = Homework.assignment_ids_for_score_key(
                    class_id, storage_key
                )
                keys = list(sibling_ids)
                if storage_key not in keys:
                    keys.append(storage_key)
            else:
                keys = [aid or storage_key]
            rows = fetch_all_rows(
                supabase_admin.table("homework_scores")
                .select("student_id, homework_group, score_pct, prev_score_pct")
                .eq("class_id", class_id)
                .in_("homework_group", keys)
                .order("id")
            )
            sibling_set = set(sibling_ids)
            first = []
            second = []
            for row in rows:
                key = row.get("homework_group")
                if storage_key and storage_key != aid and key == storage_key:
                    second.append(row)
                elif key in sibling_set or (
                    (not storage_key or storage_key == aid) and key == aid
                ):
                    first.append(row)
            scores = {}
            prev = {}

            def merge(batch, column, dest):
                for row in batch:
                    student_id = str(row.get("student_id") or "").strip()
                    if student_id:
                        dest[student_id] = row.get(column)

            merge(first, "score_pct", scores)
            merge(second, "score_pct", scores)
            merge(first, "prev_score_pct", prev)
            merge(second, "prev_score_pct", prev)
            return scores, prev
        except Exception as exc:
            logger.error(
                "Error loading homework maps for assignment %s: %s",
                assignment_id,
                exc,
            )
            return {}, {}

    @staticmethod
    def get_hw_scores_map_for_assignment(class_id, assignment_id):
        """Return {student_id: score_pct} for this assignment's homework group."""
        return Homework._hw_column_map_for_assignment(class_id, assignment_id, "score_pct")

    @staticmethod
    def get_hw_prev_scores_map_for_assignment(class_id, assignment_id):
        """Return {student_id: prev_score_pct} for this assignment's homework group."""
        return Homework._hw_column_map_for_assignment(class_id, assignment_id, "prev_score_pct")

    @staticmethod
    def student_has_recorded_score(hw_map, student_id) -> bool:
        """True when this assignment's homework group has a score row (0 and -1 count)."""
        sid = str(student_id or "").strip()
        if not sid or not hw_map:
            return False
        if sid not in hw_map:
            return False
        return hw_map[sid] is not None

    @staticmethod
    def get_assignment_hw_snapshot_map(class_id, assignment_id):
        """Return {student_id: score_pct} for this assignment's frozen snapshots."""
        class_id = str(class_id or "").strip()
        assignment_id = str(assignment_id or "").strip()
        if not class_id or not assignment_id:
            return {}
        try:
            rows = fetch_all_rows(
                supabase_admin.table("assignment_hw_snapshots")
                .select("student_id, score_pct")
                .eq("class_id", class_id)
                .eq("assignment_id", assignment_id)
                .order("id")
            )
            found = {}
            for row in rows:
                sid = str(row.get("student_id") or "").strip()
                if sid:
                    found[sid] = row.get("score_pct")
            return found
        except Exception as exc:
            logger.error(
                "Error loading homework snapshots for assignment %s: %s",
                assignment_id,
                exc,
            )
            return {}

    @staticmethod
    def upsert_assignment_hw_snapshots(rows):
        """Insert snapshot rows. An existing student and assignment is left unchanged."""
        if not rows:
            return
        chunk_size = 150
        for index in range(0, len(rows), chunk_size):
            chunk = rows[index:index + chunk_size]
            supabase_admin.table("assignment_hw_snapshots").upsert(
                chunk,
                on_conflict="student_id,assignment_id",
                ignore_duplicates=True,
            ).execute()
