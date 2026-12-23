"""Questions about a line or a project, kept with the BOM so the answer is too."""

from __future__ import annotations

from . import store

FOR = ("design", "purchasing", "lenny")


def list_questions(conn, project_id: int | None = None, line_id: int | None = None,
                   for_whom: str | None = None, open_only: bool = True) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT q.*, p.name AS project, l.function FROM questions q
             JOIN projects p ON p.id = q.project_id LEFT JOIN lines l ON l.id = q.line_id
            WHERE (? IS NULL OR q.project_id = ?) AND (? IS NULL OR q.line_id = ?)
              AND (? IS NULL OR q.for_whom = ?) AND (NOT ? OR q.answered_at IS NULL) ORDER BY q.id""",
        (project_id, project_id, line_id, line_id, for_whom, for_whom, open_only))]


def get_question(conn, question_id: int) -> dict:
    return store._row(conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone(),
                      f"question {question_id}")


def ask(conn, project_id: int, body: str, for_whom: str, line_id: int | None = None,
        assumption: str = "", asked_by: str = "") -> int:
    store.get_project(conn, project_id)
    if for_whom not in FOR:
        raise ValueError(f"for_whom must be one of {FOR}")
    if not body.strip():
        raise ValueError("the question is empty")
    if line_id and store.get_line(conn, line_id)["project_id"] != project_id:
        raise ValueError(f"line {line_id} belongs to another project")
    with conn:
        return conn.execute(
            "INSERT INTO questions (project_id, line_id, for_whom, body, assumption, asked_by) VALUES (?, ?, ?, ?, ?, ?)",
            (project_id, line_id, for_whom, body.strip(), assumption, asked_by)).lastrowid


def answer(conn, question_id: int, text: str, answered_by: str, evidence: str = "", by_lenny: bool = False) -> None:
    q = get_question(conn, question_id)
    if q["answered_at"]:
        raise ValueError(f"question {question_id} is already answered: {q['answer']}")
    if q["for_whom"] == "lenny" and not by_lenny:
        raise ValueError("this question is for Lenny to answer")
    if not text.strip():
        raise ValueError("the answer is empty")
    with conn:
        conn.execute(
            "UPDATE questions SET answer = ?, evidence = ?, answered_by = ?, answered_at = CURRENT_TIMESTAMP WHERE id = ?",
            (text.strip(), evidence, answered_by, question_id))


def pass_on(conn, question_id: int, for_whom: str) -> None:
    get_question(conn, question_id)
    if for_whom not in FOR:
        raise ValueError(f"for_whom must be one of {FOR}")
    with conn:
        conn.execute("UPDATE questions SET for_whom = ? WHERE id = ?", (for_whom, question_id))
