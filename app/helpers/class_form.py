import re

CLASS_DAYS = ("MW", "TTH", "MWF", "WF", "Asynchronous")
SECTION_NUMBER_MAX = 32
CANVAS_LETTER_POINTS_DEFAULT = {
    "M": 5,
    "P": 2,
    "R": 4,
    "RQ": 3,
    "X": 1,
    "A": 0,
}
_CANVAS_POINT_FIELDS = (
    ("M", "points_m"),
    ("P", "points_p"),
    ("R", "points_r"),
    ("RQ", "points_rq"),
    ("X", "points_x"),
    ("A", "points_a"),
)
_CANVAS_POINT_TEXT = re.compile(r"[0-9]{1,3}")
_CANVAS_POINT_ERROR = "Canvas points must be whole numbers from 0 to 100."


def _whole_canvas_point(value):
    """An ASCII whole number from 0 to 100, or None."""
    text = "" if value is None else str(value).strip()
    if _CANVAS_POINT_TEXT.fullmatch(text) is None:
        return None
    number = int(text)
    if number > 100:
        return None
    return number


def canvas_letter_points_or_default(raw):
    """Stored class points, or the defaults when any letter is missing or unusable."""
    if not isinstance(raw, dict):
        return dict(CANVAS_LETTER_POINTS_DEFAULT)
    points = {}
    for letter in CANVAS_LETTER_POINTS_DEFAULT:
        number = _whole_canvas_point(raw.get(letter))
        if number is None:
            return dict(CANVAS_LETTER_POINTS_DEFAULT)
        points[letter] = number
    return points


def _clean_canvas_letter_points(form):
    """Require an ASCII whole number from 0 to 100 for each Canvas letter."""
    points = {}
    for letter, field in _CANVAS_POINT_FIELDS:
        number = _whole_canvas_point(form.get(field))
        if number is None:
            return None, _CANVAS_POINT_ERROR
        points[letter] = number
    return points, None


def _clean_class_days(raw):
    """Accept only a listed meeting pattern. Blank is not a listed value."""
    days = (raw or "").strip()
    if days not in CLASS_DAYS:
        return None, "Class days must be one of the listed options."
    return days, None


def class_display_title(name, days, section):
    """Join the non-empty class name, days, and section with a separator."""
    parts = []
    for value in (name, days, section):
        text = "" if value is None else str(value).strip()
        if text:
            parts.append(text)
    return " | ".join(parts)


def _clean_section_number(raw):
    """Trim a section number. Blank becomes null. Case is kept."""
    section = (raw or "").strip()
    if not section:
        return None, None
    if len(section) > SECTION_NUMBER_MAX:
        return None, "Section number must be 32 characters or fewer."
    return section, None


def _clean_class_form(form):
    """Validate the shared class form. Returns (values, error_message)."""
    raw_name = form.get("name")
    name = "" if raw_name is None else str(raw_name).strip()
    if not name:
        return None, "Class name is required."
    if len(name) > 255:
        return None, "Class name must be 255 characters or fewer."
    section_number, section_error = _clean_section_number(form.get("section_number"))
    if section_error:
        return None, section_error
    days, days_error = _clean_class_days(form.get("days"))
    if days_error:
        return None, days_error
    semester = form.get("semester", "") or ""
    year = form.get("year", "") or ""
    semester_full = f"{semester} {year}".strip() if year else semester
    if len(semester_full) > 100:
        return None, "Semester must be 100 characters or fewer."
    canvas_letter_points, points_error = _clean_canvas_letter_points(form)
    if points_error:
        return None, points_error
    return {
        "name": name,
        "semester": semester_full,
        "days": days,
        "section_number": section_number,
        "is_online": form.get("is_online") == "1",
        "auto_convert_m": form.get("auto_convert_m") == "1",
        "canvas_letter_points": canvas_letter_points,
    }, None
