"""Slack amendments: YAML editing, message filtering and the end-to-end flow,
with Slack, the LLM and arXiv replaced by fakes."""

from __future__ import annotations

import httpx
import pytest

from litagent.amend import AmendmentPlan, process_amendments
from litagent.db.connection import get_connection
from litagent.db.repository import get_meta, get_paper_direction_match
from litagent.directions import Amendment, edit_direction, load_direction
from litagent.discovery.arxiv import ArxivSource, extract_arxiv_ids
from litagent.slack import fetch_new_messages

_YAML = """\
id: voice
name: Voice Agents
research_question: >
  How should voice agents be served?

# Broad terms matched against arXiv.
search_terms:
  - voice agent
  - full duplex

scope:
  included:
    - voice serving
  excluded:
    - speech enhancement

seeds:
  positive: []
  negative: []

monitoring:
  enabled: true
"""


def _write(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "voice.yaml").write_text(_YAML)
    return tmp_path


def _amend(field, action, *values, direction_id="voice"):
    return Amendment(direction_id=direction_id, field=field, action=action, values=list(values))


def test_edit_adds_and_removes_keeping_comments(tmp_path) -> None:
    directory = _write(tmp_path)
    direction, changes = edit_direction(
        "voice",
        [
            _amend("search_terms", "add", "turn-taking", "Voice Agent"),
            _amend("scope.excluded", "remove", "speech enhancement", "nonexistent"),
            _amend("seeds.positive", "add", "Moshi"),
        ],
        directory=directory,
    )
    assert direction.search_terms == ["voice agent", "full duplex", "turn-taking"]
    assert changes[0].changed == ["turn-taking"] and changes[0].unchanged == ["Voice Agent"]
    assert changes[1].changed == ["speech enhancement"] and changes[1].unchanged == ["nonexistent"]

    text = (directory / "voice.yaml").read_text()
    assert "# Broad terms matched against arXiv." in text
    reloaded = load_direction("voice", directory=directory)
    assert reloaded.seeds.positive == ["Moshi"]
    assert reloaded.scope.excluded == []


def test_edit_sets_enabled_and_creates_missing_list(tmp_path) -> None:
    directory = _write(tmp_path)
    direction, _ = edit_direction(
        "voice",
        [_amend("enabled", "set", "false"), _amend("must_see", "add", "full-duplex")],
        directory=directory,
    )
    assert direction.monitoring.enabled is False
    assert direction.must_see == ["full-duplex"]


def test_dry_run_edit_leaves_file_untouched(tmp_path) -> None:
    directory = _write(tmp_path)
    direction, changes = edit_direction(
        "voice", [_amend("search_terms", "add", "latency")], directory=directory, write=False
    )
    assert "latency" in direction.search_terms and changes[0].changed == ["latency"]
    assert (directory / "voice.yaml").read_text() == _YAML


def test_extract_arxiv_ids_from_links_and_mentions() -> None:
    text = "see <https://arxiv.org/abs/2611.30157v2|this> and arXiv: 2612.00510, also arxiv.org/pdf/2611.30157"
    assert extract_arxiv_ids(text) == ["2611.30157", "2612.00510"]


@pytest.mark.asyncio
async def test_fetch_abs_reads_citation_meta_tags() -> None:
    page = (
        '<html><head><meta name="citation_title" content="UUBench &amp; Friends">'
        '<meta name="citation_author" content="Lovelace, Ada">'
        '<meta name="citation_date" content="2026/11/30">'
        '<meta name="citation_abstract" content="  Full-duplex   benchmark. "></head></html>'
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=page))
    async with httpx.AsyncClient(transport=transport) as client:
        paper = await ArxivSource(client).fetch_abs("2611.30157")
    assert paper is not None
    assert paper.title == "UUBench & Friends"
    assert paper.abstract == "Full-duplex benchmark."
    assert paper.published_at is not None and paper.published_at.year == 2026


class _FakeSlack:
    def __init__(self, messages) -> None:
        self.messages = messages
        self.posts: list[dict] = []

    async def auth_test(self):
        return {"user_id": "UBOT"}

    async def conversations_history(self, **kwargs):
        self.history_args = kwargs
        return {"messages": self.messages}

    async def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)


def _msg(ts, text, **extra):
    return {"ts": ts, "text": text, "user": "UME", **extra}


@pytest.mark.asyncio
async def test_fetch_new_messages_skips_bots_and_system_messages(monkeypatch) -> None:
    from litagent.config import settings

    monkeypatch.setattr(settings, "slack_channel_id", "C1")
    slack = _FakeSlack(
        [
            _msg("3.0", "mine, newest"),
            _msg("2.0", "digest", user="UBOT", bot_id="B1"),
            _msg("1.5", "joined", subtype="channel_join"),
            _msg("1.0", "mine &amp; oldest"),
        ]
    )
    messages = await fetch_new_messages("0", client=slack)
    assert [(m.ts, m.text) for m in messages] == [("1.0", "mine & oldest"), ("3.0", "mine, newest")]
    assert slack.history_args["oldest"] == "0"


class _FakeLLM:
    def __init__(self, plan: AmendmentPlan) -> None:
        self.plan = plan
        self.prompts: list[str] = []

    async def structured(self, *, system, prompt, response_model):
        self.prompts.append(prompt)
        return self.plan


class _FakeArxiv:
    async def fetch_abs(self, arxiv_id):
        from litagent.discovery.base import DiscoveredPaper

        return DiscoveredPaper(
            title="Duplex Thing", abstract="A model that listens while talking.",
            arxiv_id=arxiv_id, paper_url=f"https://arxiv.org/abs/{arxiv_id}", source="arxiv",
        )


@pytest.fixture
def slack_settings(monkeypatch):
    from litagent.config import settings

    monkeypatch.setattr(settings, "slack_bot_token", "xoxb-test")
    monkeypatch.setattr(settings, "slack_channel_id", "C1")


_PLAN = AmendmentPlan(
    intent="amend",
    amendments=[
        Amendment(direction_id="voice", field="search_terms", action="add", values=["listens while"]),
        Amendment(direction_id="voice", field="seeds.positive", action="add", values=["Duplex Thing"]),
    ],
)


@pytest.mark.asyncio
async def test_process_amendments_applies_replies_in_thread_and_advances_cursor(
    tmp_path, slack_settings
) -> None:
    directory = _write(tmp_path / "directions")
    conn = get_connection(tmp_path / "t.db")
    slack = _FakeSlack([_msg("10.0", "missed this https://arxiv.org/abs/2611.30157")])
    llm = _FakeLLM(_PLAN)

    count = await process_amendments(
        conn, llm=llm, slack_client=slack, arxiv=_FakeArxiv(), directory=directory
    )

    assert count == 1
    direction = load_direction("voice", directory=directory)
    assert "listens while" in direction.search_terms
    assert direction.seeds.positive == ["Duplex Thing"]
    # The model was shown why the paper was missed.
    assert "does NOT match its search_terms" in llm.prompts[0]
    # One threaded reply, naming the change and the new match status.
    (post,) = slack.posts
    assert post["thread_ts"] == "10.0"
    assert "listens while" in post["text"] and "matches its search_terms" in post["text"]
    assert get_meta(conn, "slack_cursor") == "10.0"
    # A pasted paper added as an example is queued for the next digest.
    assert "Queued for the next digest" in post["text"]
    match = get_paper_direction_match(conn, _only_paper_id(conn), "voice")
    assert match is not None and match.relevance_category.value == "core"
    assert match.digested_at is None


def _only_paper_id(conn) -> str:
    return conn.execute("SELECT id FROM papers").fetchone()["id"]


@pytest.mark.asyncio
async def test_process_amendments_dry_run_changes_nothing(tmp_path, slack_settings, capsys) -> None:
    directory = _write(tmp_path / "directions")
    conn = get_connection(tmp_path / "t.db")
    slack = _FakeSlack([_msg("10.0", "add this https://arxiv.org/abs/2611.30157")])

    await process_amendments(
        conn, dry_run=True, llm=_FakeLLM(_PLAN), slack_client=slack, arxiv=_FakeArxiv(),
        directory=directory,
    )

    assert (directory / "voice.yaml").read_text() == _YAML
    assert slack.posts == []
    assert get_meta(conn, "slack_cursor") is None
    assert get_paper_direction_match(conn, _only_paper_id(conn), "voice") is None
    assert "listens while" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_ignored_message_gets_no_reply_but_advances_cursor(tmp_path, slack_settings) -> None:
    directory = _write(tmp_path / "directions")
    conn = get_connection(tmp_path / "t.db")
    slack = _FakeSlack([_msg("10.0", "thanks!")])

    await process_amendments(
        conn, llm=_FakeLLM(AmendmentPlan(intent="ignore")), slack_client=slack,
        arxiv=_FakeArxiv(), directory=directory,
    )

    assert slack.posts == []
    assert get_meta(conn, "slack_cursor") == "10.0"


@pytest.mark.asyncio
async def test_missing_history_scope_is_survivable(tmp_path, slack_settings) -> None:
    from slack_sdk.errors import SlackApiError

    class _NoScope(_FakeSlack):
        async def conversations_history(self, **kwargs):
            raise SlackApiError("missing_scope", response={"error": "missing_scope"})

    conn = get_connection(tmp_path / "t.db")
    count = await process_amendments(
        conn, llm=_FakeLLM(_PLAN), slack_client=_NoScope([]), directory=tmp_path
    )
    assert count == 0
    assert get_meta(conn, "slack_cursor") is None
