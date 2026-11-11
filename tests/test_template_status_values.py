"""Guard against templates posting work item statuses that don't exist."""

import re
from pathlib import Path

from app.models import ActorType, WorkItemStatus

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "ui" / "templates"
TO_STATUS = re.compile(r'name="to_status"\s+value="([A-Za-z_]+)"')


def test_template_to_status_values_are_valid_work_item_statuses():
    valid = {s.value for s in WorkItemStatus}
    found = []
    for path in TEMPLATES.rglob("*.html"):
        for value in TO_STATUS.findall(path.read_text(encoding="utf-8")):
            found.append((path.name, value))
    assert found, "expected at least one to_status form in templates"
    bad = [(name, value) for name, value in found if value not in valid]
    assert not bad, f"templates post invalid work item statuses: {bad}"


ACTOR = re.compile(r'name="actor"\s+value="([A-Za-z_]+)"')


def test_template_actor_values_are_valid_actor_types():
    valid = {a.value for a in ActorType}
    bad = []
    for path in TEMPLATES.rglob("*.html"):
        for value in ACTOR.findall(path.read_text(encoding="utf-8")):
            if value not in valid:
                bad.append((path.name, value))
    assert not bad, f"templates post invalid actors: {bad}"
