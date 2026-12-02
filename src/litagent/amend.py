"""Amend research directions from Slack messages.

Nothing listens between runs, so each daily run first reads what you typed in
the channel since last time, and for every message:

  1. resolves any arXiv links in it and works out why the pipeline missed them,
  2. asks the LLM for small structured edits (`directions.Amendment`),
  3. applies them to `directions/<id>.yaml` (the workflow commits the files),
  4. replies in a thread saying what changed.

Changes therefore take effect at the next run, not instantly. Only top-level
messages are read, not thread replies.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from litagent.config import settings
from litagent.db.models import (
    FunnelStage,
    Paper,
    PaperDirectionMatch,
    RelevanceCategory,
    ResearchDirection,
)
from litagent.db.repository import (
    get_meta,
    get_paper_direction_match,
    set_meta,
    store_paper_direction_match,
    upsert_paper,
    upsert_research_direction,
)
from litagent.directions import (
    DIRECTIONS_DIR,
    Amendment,
    AppliedChange,
    edit_direction,
    load_all_directions,
    matches_search_terms,
)
from litagent.discovery.arxiv import ArxivSource, extract_arxiv_ids
from litagent.discovery.base import DiscoveredPaper
from litagent.llm import LLMClient, OpenAILLMClient
from litagent.prompts import render_prompt
from litagent.slack import SlackMessage, fetch_new_messages, post_digest

logger = logging.getLogger(__name__)

_CURSOR_KEY = "slack_cursor"
_FIRST_RUN_LOOKBACK = timedelta(days=3)
_MAX_PAPERS_PER_MESSAGE = 5
_MAX_MESSAGE_CHARS = 4000

_SYSTEM_PROMPT = (
    "You edit a researcher's literature-monitoring configuration from their "
    "chat messages. Be conservative: change only what they asked for."
)


class AmendmentPlan(BaseModel):
    intent: Literal["amend", "show", "clarify", "ignore"]
    amendments: list[Amendment] = Field(default_factory=list)
    reply: str = ""


@dataclass
class _LinkedPaper:
    paper: Paper
    discovered: DiscoveredPaper


def _direction_summary(direction: ResearchDirection) -> str:
    return yaml.safe_dump(
        {
            "id": direction.id,
            "enabled": direction.monitoring.enabled,
            "research_question": " ".join(direction.research_question.split()),
            "search_terms": direction.search_terms,
            "must_see": direction.must_see,
            "topics": direction.topics,
            "scope_included": direction.scope.included,
            "scope_excluded": direction.scope.excluded,
            "adjacent": direction.adjacent,
            "seeds_positive": direction.seeds.positive,
            "seeds_negative": direction.seeds.negative,
        },
        sort_keys=False,
        allow_unicode=True,
    )


def _diagnose(conn, linked: _LinkedPaper, direction: ResearchDirection) -> str:
    """Why the pipeline did or didn't surface this paper for `direction`."""
    match = get_paper_direction_match(conn, linked.paper.id, direction.id)
    if match is not None:
        score = f", score {match.relevance_score:.2f}" if match.relevance_score is not None else ""
        history = (
            f"judged {match.created_at:%Y-%m-%d} as {match.relevance_category.value} "
            f"(stage {match.stage_reached}{score}): {(match.reason or '')[:200]}"
        )
    else:
        history = "never judged for this direction"
    found = matches_search_terms(direction, linked.paper.title, linked.paper.abstract)
    verdict = f"{'matches' if found else 'does NOT match'} its search_terms"
    if match is None and found:
        # It would pass today's filter, so it must have been missed earlier.
        verdict += (
            " (so it was missed earlier: the daily arXiv feed covers one day, so papers "
            "announced before a fix, or on a day a run failed, are never seen)"
        )
    return f"{history}; {verdict}"


def _describe_papers(conn, papers: list[_LinkedPaper], directions: list[ResearchDirection]) -> str:
    if not papers:
        return "(none)"
    blocks = []
    for linked in papers:
        lines = [
            f"Title: {linked.paper.title}",
            f"Abstract: {(linked.paper.abstract or '(unavailable)')[:1200]}",
            "Diagnosis:",
            *(f"  - {d.id}: {_diagnose(conn, linked, d)}" for d in directions),
        ]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


async def _resolve_papers(conn, text: str, arxiv: ArxivSource) -> list[_LinkedPaper]:
    linked = []
    for arxiv_id in extract_arxiv_ids(text)[:_MAX_PAPERS_PER_MESSAGE]:
        try:
            discovered = await arxiv.fetch_abs(arxiv_id)
        except Exception:
            logger.exception("Could not fetch arXiv %s", arxiv_id)
            continue
        if discovered is None:
            continue
        paper, _ = upsert_paper(conn, discovered)
        linked.append(_LinkedPaper(paper=paper, discovered=discovered))
    return linked


def _flag_pasted_papers(
    conn, papers: list[_LinkedPaper], amendments: list[Amendment], directions: dict[str, ResearchDirection]
) -> list[str]:
    """A paper you paste and add as an example is one you want to read, so queue
    it for the next digest as a core match (overriding an earlier rejection).
    Returns the titles queued."""
    queued: list[str] = []
    for amendment in amendments:
        if amendment.field != "seeds.positive" or amendment.action != "add":
            continue
        if amendment.direction_id not in directions:
            continue
        wanted = {" ".join(v.lower().split()) for v in amendment.values}
        for linked in papers:
            if " ".join(linked.paper.title.lower().split()) not in wanted:
                continue
            existing = get_paper_direction_match(conn, linked.paper.id, amendment.direction_id)
            if existing is not None and existing.digested_at is not None:
                continue  # already shown to you
            # The match row references the direction, which may never have run.
            upsert_research_direction(conn, directions[amendment.direction_id])
            store_paper_direction_match(
                conn,
                PaperDirectionMatch(
                    paper_id=linked.paper.id,
                    direction_id=amendment.direction_id,
                    relevance_score=1.0,
                    relevance_category=RelevanceCategory.CORE,
                    reason="You flagged this paper in Slack.",
                    stage_reached=FunnelStage.LLM,
                    created_at=datetime.now(UTC),
                ),
            )
            queued.append(linked.paper.title)
    return queued


def _format_change(change: AppliedChange) -> str | None:
    if not change.changed and not change.unchanged:
        return None
    parts = []
    if change.changed:
        sign = {"add": "+", "remove": "−", "set": "="}[change.action]
        parts.append(", ".join(f"{sign} `{v}`" for v in change.changed))
    if change.unchanged:
        label = "already there" if change.action == "add" else "not found"
        parts.append(f"({label}: {', '.join(change.unchanged)})")
    return f"• {change.field}: {' '.join(parts)}"


def _format_show(directions: list[ResearchDirection]) -> str:
    blocks = []
    for d in directions:
        state = "monitored" if d.monitoring.enabled else "disabled"
        blocks.append(
            f"*{d.name}* (`{d.id}`, {state})\n"
            f"search terms: {', '.join(d.search_terms) or '(none)'}\n"
            f"must see: {', '.join(d.must_see) or '(none)'}\n"
            f"topics: {', '.join(d.topics) or '(none)'}\n"
            f"excluded: {', '.join(d.scope.excluded) or '(none)'}\n"
            f"example papers: {'; '.join(d.seeds.positive) or '(none)'}"
        )
    return "\n\n".join(blocks)


async def handle_message(
    conn,
    message: SlackMessage,
    *,
    dry_run: bool,
    llm: LLMClient,
    arxiv: ArxivSource,
    directory: Path,
) -> str | None:
    """What to reply to `message`, or `None` to stay silent."""
    directions = load_all_directions(directory=directory)
    papers = await _resolve_papers(conn, message.text, arxiv)
    prompt = render_prompt(
        "amend.md",
        DIRECTIONS="\n---\n".join(_direction_summary(d) for d in directions),
        PAPERS=_describe_papers(conn, papers, directions),
        MESSAGE=message.text[:_MAX_MESSAGE_CHARS],
    )
    plan = await llm.structured(system=_SYSTEM_PROMPT, prompt=prompt, response_model=AmendmentPlan)

    if plan.intent == "ignore":
        return None
    if plan.intent == "clarify":
        return plan.reply or "Which direction did you mean?"
    if plan.intent == "show":
        return _format_show(directions)

    by_id = {d.id: d for d in directions}
    lines: list[str] = []
    for direction_id in dict.fromkeys(a.direction_id for a in plan.amendments):
        if direction_id not in by_id:
            lines.append(f"I don't have a direction called `{direction_id}`.")
            continue
        updated, changes = edit_direction(
            direction_id, plan.amendments, directory=directory, write=not dry_run
        )
        by_id[direction_id] = updated
        formatted = [line for c in changes if (line := _format_change(c))]
        if formatted:
            lines.append(f"*{updated.name}* (`{direction_id}`)\n" + "\n".join(formatted))

    if not dry_run:
        # The files are already edited, so a failure here must not turn into a
        # "couldn't process that message" reply.
        try:
            queued = _flag_pasted_papers(conn, papers, plan.amendments, by_id)
        except Exception:
            logger.exception("Could not queue pasted papers for the digest")
            queued = []
        if queued:
            lines.append("Queued for the next digest: " + "; ".join(queued))
    if not lines:
        lines.append("Nothing needed changing.")
    for linked in papers:
        lines.append(
            f"*Check:* <{linked.paper.url}|{linked.paper.title}>\n"
            + "\n".join(
                f"• `{d.id}`: {_diagnose(conn, linked, d)}"
                for d in by_id.values()
                if d.monitoring.enabled
            )
        )
    if plan.reply:
        lines.append(plan.reply)
    lines.append("Changes apply from the next daily run.")
    return "\n\n".join(lines)


async def process_amendments(
    conn,
    *,
    dry_run: bool = False,
    llm: LLMClient | None = None,
    slack_client: AsyncWebClient | None = None,
    arxiv: ArxivSource | None = None,
    directory: Path = DIRECTIONS_DIR,
) -> int:
    """Handle every new Slack message. Returns how many were read.

    A dry run still reads and interprets messages (and prints the result), but
    writes no files, sends no replies and leaves the cursor where it was. Never
    raises: a Slack problem (e.g. a missing history scope) is logged and the
    daily run carries on.
    """
    if not settings.slack_bot_token:
        return 0
    oldest = get_meta(conn, _CURSOR_KEY) or str(
        (datetime.now(UTC) - _FIRST_RUN_LOOKBACK).timestamp()
    )
    try:
        messages = await fetch_new_messages(oldest, client=slack_client)
    except SlackApiError:
        logger.exception(
            "Could not read the Slack channel -- is the history scope granted? "
            "Skipping direction amendments."
        )
        return 0
    if not messages:
        return 0

    llm = llm or OpenAILLMClient()
    arxiv = arxiv or ArxivSource()
    for message in messages:
        try:
            reply = await handle_message(
                conn, message, dry_run=dry_run, llm=llm, arxiv=arxiv, directory=directory
            )
        except Exception:
            logger.exception("Could not handle Slack message %s", message.ts)
            reply = "Sorry, I couldn't process that message. Try rephrasing it."
        if dry_run:
            print(f"--- dry run: message {message.ts!r}: {message.text[:200]!r}\n{reply}\n")
            continue
        if reply:
            await post_digest(reply, client=slack_client, thread_ts=message.ts)
        set_meta(conn, _CURSOR_KEY, message.ts)
        conn.commit()
    return len(messages)
