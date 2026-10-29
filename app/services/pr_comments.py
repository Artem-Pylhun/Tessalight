"""PR review comments service for storing and formatting inline diff feedback."""

from __future__ import annotations

from collections import defaultdict
import re
import sqlite3
from typing import Any

from app.models import PRReviewComment, utc_now_iso
from app.services import NotFoundError, ValidationError

_GIT_DIFF_FILE_RE = re.compile(r"^diff --git a/(.*?) b/(.*?)$")
_DIFF_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")


def parse_diff_with_comments(
    diff_text: str, comments: list[PRReviewComment] | None = None
) -> list[dict[str, Any]]:
    """Parse raw git unified diff into structured lines with attached inline review comments."""
    if not diff_text:
        return []

    comments_by_loc: dict[tuple[str, int], list[PRReviewComment]] = defaultdict(list)
    for c in comments or []:
        comments_by_loc[(c.file_path, c.line_number)].append(c)

    parsed: list[dict[str, Any]] = []
    current_file = ""
    current_old = 0
    current_new = 0

    for idx, raw_line in enumerate(diff_text.splitlines()):
        line = raw_line

        # File header matching
        file_m = _GIT_DIFF_FILE_RE.match(line)
        if file_m:
            current_file = file_m.group(2)
            parsed.append({
                "index": idx,
                "line_type": "meta",
                "text": line,
                "file_path": current_file,
                "old_line_no": None,
                "new_line_no": None,
                "line_no": None,
                "comments": [],
            })
            continue

        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            parsed.append({
                "index": idx,
                "line_type": "meta",
                "text": line,
                "file_path": current_file,
                "old_line_no": None,
                "new_line_no": None,
                "line_no": None,
                "comments": [],
            })
            continue

        if line.startswith("---") or line.startswith("index ") or line.startswith("new file"):
            parsed.append({
                "index": idx,
                "line_type": "meta",
                "text": line,
                "file_path": current_file,
                "old_line_no": None,
                "new_line_no": None,
                "line_no": None,
                "comments": [],
            })
            continue

        # Hunk header matching
        hunk_m = _DIFF_HUNK_RE.match(line)
        if hunk_m:
            current_old = int(hunk_m.group(1))
            current_new = int(hunk_m.group(2))
            parsed.append({
                "index": idx,
                "line_type": "hunk",
                "text": line,
                "file_path": current_file,
                "old_line_no": None,
                "new_line_no": None,
                "line_no": None,
                "comments": [],
            })
            continue

        # Diff content lines
        if line.startswith("+"):
            line_no = current_new
            current_new += 1
            line_comments = comments_by_loc.get((current_file, line_no), [])
            parsed.append({
                "index": idx,
                "line_type": "add",
                "text": line,
                "file_path": current_file,
                "old_line_no": None,
                "new_line_no": line_no,
                "line_no": line_no,
                "comments": line_comments,
            })
        elif line.startswith("-"):
            line_no = current_old
            current_old += 1
            line_comments = comments_by_loc.get((current_file, line_no), [])
            parsed.append({
                "index": idx,
                "line_type": "del",
                "text": line,
                "file_path": current_file,
                "old_line_no": line_no,
                "new_line_no": None,
                "line_no": line_no,
                "comments": line_comments,
            })
        elif line.startswith(" "):
            line_no = current_new
            current_old += 1
            current_new += 1
            line_comments = comments_by_loc.get((current_file, line_no), [])
            parsed.append({
                "index": idx,
                "line_type": "context",
                "text": line,
                "file_path": current_file,
                "old_line_no": current_old - 1,
                "new_line_no": line_no,
                "line_no": line_no,
                "comments": line_comments,
            })
        else:
            # Other meta lines (e.g. \ No newline at end of file)
            parsed.append({
                "index": idx,
                "line_type": "meta",
                "text": line,
                "file_path": current_file,
                "old_line_no": None,
                "new_line_no": None,
                "line_no": None,
                "comments": [],
            })

    return parsed


class PRCommentService:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def add_comment(
        self,
        work_item_id: int,
        file_path: str,
        line_number: int,
        comment_text: str,
        diff_side: str = "new",
    ) -> PRReviewComment:
        clean_file = file_path.strip().replace("\\", "/")
        if not clean_file:
            raise ValidationError("File path cannot be empty.")
        if line_number < 0:
            raise ValidationError("Line number must be non-negative.")
        clean_text = comment_text.strip()
        if not clean_text:
            raise ValidationError("Comment text cannot be empty.")
        if diff_side not in ("old", "new", "context"):
            diff_side = "new"

        now = utc_now_iso()
        cursor = self._conn.execute(
            """
            INSERT INTO pr_review_comments (
                work_item_id, file_path, line_number, diff_side, comment_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (work_item_id, clean_file, line_number, diff_side, clean_text, now, now),
        )
        return self.get_comment(int(cursor.lastrowid))

    def get_comment(self, comment_id: int) -> PRReviewComment:
        row = self._conn.execute(
            "SELECT * FROM pr_review_comments WHERE id = ?",
            (comment_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"PR review comment #{comment_id} not found.")
        return PRReviewComment.from_row(row)

    def list_comments(self, work_item_id: int) -> list[PRReviewComment]:
        rows = self._conn.execute(
            "SELECT * FROM pr_review_comments WHERE work_item_id = ? ORDER BY file_path ASC, line_number ASC, id ASC",
            (work_item_id,),
        ).fetchall()
        return [PRReviewComment.from_row(r) for r in rows]

    def update_comment(self, comment_id: int, comment_text: str) -> PRReviewComment:
        clean_text = comment_text.strip()
        if not clean_text:
            raise ValidationError("Comment text cannot be empty.")
        now = utc_now_iso()
        cursor = self._conn.execute(
            "UPDATE pr_review_comments SET comment_text = ?, updated_at = ? WHERE id = ?",
            (clean_text, now, comment_id),
        )
        if cursor.rowcount == 0:
            raise NotFoundError(f"PR review comment #{comment_id} not found.")
        return self.get_comment(comment_id)

    def delete_comment(self, comment_id: int) -> None:
        cursor = self._conn.execute(
            "DELETE FROM pr_review_comments WHERE id = ?",
            (comment_id,),
        )
        if cursor.rowcount == 0:
            raise NotFoundError(f"PR review comment #{comment_id} not found.")

    def clear_comments(self, work_item_id: int) -> int:
        cursor = self._conn.execute(
            "DELETE FROM pr_review_comments WHERE work_item_id = ?",
            (work_item_id,),
        )
        return cursor.rowcount

    def format_review_comments_prompt(self, work_item_id: int) -> str:
        comments = self.list_comments(work_item_id)
        if not comments:
            return ""
        lines = [
            f"Please address the following {len(comments)} inline PR review feedback item(s):"
        ]
        for i, c in enumerate(comments, 1):
            lines.append(f"{i}. File: {c.file_path}, Line: {c.line_number} -> {c.comment_text}")
        lines.append("\nExecute all requested changes, verify correctness, and ensure existing tests pass.")
        return "\n".join(lines)
