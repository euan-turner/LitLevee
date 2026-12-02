"""Search-term matching used on arXiv's unfiltered feed."""

from litagent.db.models import ResearchDirection
from litagent.directions import matches_search_terms

_DIRECTION = ResearchDirection(
    id="d",
    name="D",
    research_question="Q?",
    search_terms=["voice agent", "speech + serving"],
    must_see=["full-duplex"],
)


def test_matches_ignoring_case_and_hyphens() -> None:
    assert matches_search_terms(_DIRECTION, "A Full Duplex Model", None)
    assert matches_search_terms(_DIRECTION, "Title", "We study a Voice Agent.")


def test_plus_terms_need_both_parts() -> None:
    assert matches_search_terms(_DIRECTION, "Speech models", "now with serving")
    assert not matches_search_terms(_DIRECTION, "Speech models", "no match here")


def test_unrelated_paper_does_not_match() -> None:
    assert not matches_search_terms(_DIRECTION, "Protein folding", "Biology only.")


def test_zenodo_uploads_are_flagged_unreviewed() -> None:
    from litagent.discovery.base import DiscoveredPaper, is_unreviewed_upload

    assert is_unreviewed_upload(DiscoveredPaper(title="x", doi="10.5281/zenodo.24627290", source="openalex"))
    assert not is_unreviewed_upload(DiscoveredPaper(title="x", doi="10.1145/3828523", source="openalex"))
    assert not is_unreviewed_upload(DiscoveredPaper(title="x", source="arxiv"))
