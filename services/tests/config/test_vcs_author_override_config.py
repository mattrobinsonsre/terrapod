"""`vcs.allow_author_override`: whether a PR author may override the gates on their own PR."""

from terrapod.config import VCSConfig


def test_an_author_is_refused_by_default():
    assert VCSConfig().allow_author_override is False


def test_the_switch_can_be_turned_on():
    assert VCSConfig(allow_author_override=True).allow_author_override is True


def test_the_description_says_what_true_allows_and_that_the_default_refuses():
    text = VCSConfig.model_fields["allow_author_override"].description or ""
    assert "author" in text and "own" in text
    assert "refuse" in text.lower()
