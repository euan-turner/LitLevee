"""Keep tests off the real Slack workspace, whatever the developer's .env says."""

import pytest

from litagent.config import settings


@pytest.fixture(autouse=True)
def _no_real_slack(monkeypatch):
    monkeypatch.setattr(settings, "slack_bot_token", "")
    monkeypatch.setattr(settings, "slack_channel_id", "")
