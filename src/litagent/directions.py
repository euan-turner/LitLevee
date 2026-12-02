"""Loading/saving research-direction YAML files (`directions/*.yaml`).

Research directions are version-controlled configuration (new_design.md
section 2.1, 17), not database rows -- the database only stores the
*monitoring state* derived from them (`research_directions.config` is a
cached copy for joins/display, refreshed from the YAML on every run).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from litagent.db.models import ResearchDirection

DIRECTIONS_DIR = Path(__file__).resolve().parents[2] / "directions"


def load_direction(direction_id: str, *, directory: Path = DIRECTIONS_DIR) -> ResearchDirection:
    path = directory / f"{direction_id}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"No research direction file at {path}")
    return ResearchDirection.model_validate(yaml.safe_load(path.read_text()))


def load_all_directions(*, directory: Path = DIRECTIONS_DIR) -> list[ResearchDirection]:
    if not directory.exists():
        return []
    directions = []
    for path in sorted(directory.glob("*.yaml")):
        directions.append(ResearchDirection.model_validate(yaml.safe_load(path.read_text())))
    return directions


def search_queries(direction: ResearchDirection) -> list[str]:
    """One search query per topic (falling back to the research question).

    Every discovery/landscape source in this codebase (arXiv's quoted
    `all:"..."` phrase match, OpenAlex's `title_and_abstract.search`
    stemmed AND match) requires every word in a query to actually co-occur,
    so a single query built by concatenating a direction's whole topic list
    returns zero results in practice (verified against both APIs) --
    querying once per topic and merging the results is what these sources
    can actually answer.
    """
    return list(direction.topics) or [direction.research_question]


def matches_search_terms(direction: ResearchDirection, title: str, abstract: str | None) -> bool:
    """Whether the text contains any of the direction's broad terms.

    Used on arXiv's unfiltered feed. "a + b" needs both parts; hyphens and
    case are ignored so "full-duplex" matches "Full Duplex".
    """
    def squash(text: str) -> str:
        return " ".join(text.lower().replace("-", " ").split())

    text = squash(f"{title} {abstract or ''}")
    terms = [*direction.must_see, *direction.search_terms]
    return any(all(squash(part) in text for part in term.split(" + ")) for term in terms)


def save_direction(direction: ResearchDirection, *, directory: Path = DIRECTIONS_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{direction.id}.yaml"
    # `exclude_none`/default ordering keeps the file close to how a human
    # would hand-author it (section 4's example), rather than however
    # Pydantic happens to serialize.
    path.write_text(yaml.safe_dump(direction.model_dump(mode="json"), sort_keys=False))
    return path


# --- Amending a direction (from Slack) --------------------------------------

# Where each editable list lives in the YAML.
_LIST_PATHS: dict[str, tuple[str, ...]] = {
    "search_terms": ("search_terms",),
    "must_see": ("must_see",),
    "topics": ("topics",),
    "adjacent": ("adjacent",),
    "scope.included": ("scope", "included"),
    "scope.excluded": ("scope", "excluded"),
    "seeds.positive": ("seeds", "positive"),
    "seeds.negative": ("seeds", "negative"),
}
_MAX_VALUES = 10
_MAX_VALUE_CHARS = 300


class Amendment(BaseModel):
    """One edit to one direction. `values` is a list for the list fields; for
    `research_question` it is a single string, and for `enabled`, "true"/"false"."""

    direction_id: str
    field: Literal[
        "search_terms",
        "must_see",
        "topics",
        "adjacent",
        "scope.included",
        "scope.excluded",
        "seeds.positive",
        "seeds.negative",
        "research_question",
        "enabled",
    ]
    action: Literal["add", "remove", "set"]
    values: list[str]


@dataclass
class AppliedChange:
    direction_id: str
    field: str
    action: str
    changed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)  # already present / not found


def _norm(value: str) -> str:
    return " ".join(value.lower().split())


def _yaml(text: str) -> YAML:
    """A round-trip YAML handler that writes lists in the style `text` mostly
    uses (bullets level with their key, or indented under it), so an edit
    produces a small diff instead of reformatting the file."""
    level = len(re.findall(r"^( *)[\w.\-]+:[ ]*\n\1- ", text, flags=re.MULTILINE))
    indented = len(re.findall(r"^( *)[\w.\-]+:[ ]*\n\1  - ", text, flags=re.MULTILINE))
    yml = YAML()
    yml.preserve_quotes = True
    yml.width = 4096
    if level > indented:
        yml.indent(mapping=2, sequence=2, offset=0)
    else:
        yml.indent(mapping=2, sequence=4, offset=2)
    return yml


def _list_at(data: CommentedMap, path: tuple[str, ...]) -> CommentedSeq:
    node = data
    for key in path[:-1]:
        if not isinstance(node.get(key), CommentedMap):
            node[key] = CommentedMap()
        node = node[key]
    if not isinstance(node.get(path[-1]), CommentedSeq):
        node[path[-1]] = CommentedSeq(node.get(path[-1]) or [])
    return node[path[-1]]


def _apply(data: CommentedMap, amendment: Amendment) -> AppliedChange:
    change = AppliedChange(amendment.direction_id, amendment.field, amendment.action)
    values = [" ".join(v.split())[:_MAX_VALUE_CHARS] for v in amendment.values if v.strip()]
    values = values[:_MAX_VALUES]

    if amendment.field == "research_question":
        if values:
            data["research_question"] = " ".join(values)
            change.changed = [data["research_question"]]
        return change
    if amendment.field == "enabled":
        enabled = bool(values) and values[0].lower() in ("true", "yes", "on", "enabled")
        monitoring = data.get("monitoring")
        if not isinstance(monitoring, CommentedMap):
            monitoring = data["monitoring"] = CommentedMap()
        monitoring["enabled"] = enabled
        change.changed = ["enabled" if enabled else "disabled"]
        return change

    seq = _list_at(data, _LIST_PATHS[amendment.field])
    present = {_norm(str(item)) for item in seq}
    if amendment.action == "set":
        seq.clear()
        seq.extend(values)
        change.changed = values
    elif amendment.action == "add":
        for value in values:
            if _norm(value) in present:
                change.unchanged.append(value)
            else:
                seq.append(value)
                present.add(_norm(value))
                change.changed.append(value)
    else:
        for value in values:
            matches = [i for i, item in enumerate(seq) if _norm(str(item)) == _norm(value)]
            if not matches:
                change.unchanged.append(value)
                continue
            for index in reversed(matches):
                del seq[index]
            change.changed.append(value)
    return change


def edit_direction(
    direction_id: str,
    amendments: list[Amendment],
    *,
    directory: Path = DIRECTIONS_DIR,
    write: bool = True,
) -> tuple[ResearchDirection, list[AppliedChange]]:
    """Apply `amendments` to `directions/<id>.yaml`, keeping its comments and
    layout. The edited result must still validate as a `ResearchDirection`,
    otherwise nothing is written. With `write=False` the file is untouched."""
    path = directory / f"{direction_id}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"No research direction file at {path}")
    text = path.read_text()
    yml = _yaml(text)
    data = yml.load(text)
    changes = [_apply(data, a) for a in amendments if a.direction_id == direction_id]
    direction = ResearchDirection.model_validate(json.loads(json.dumps(data)))
    if write and any(c.changed for c in changes):
        with path.open("w") as f:
            yml.dump(data, f)
    return direction, changes
