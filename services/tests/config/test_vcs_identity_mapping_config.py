"""`vcs.require_identity_mapping_for_commands`: off by default, so an existing
apply-then-merge deployment keeps answering commenters who have linked nothing."""

from terrapod.config import VCSConfig


def test_the_switch_is_off_by_default():
    assert VCSConfig().require_identity_mapping_for_commands is False


def test_the_switch_can_be_turned_on():
    assert VCSConfig(
        require_identity_mapping_for_commands=True
    ).require_identity_mapping_for_commands


def test_the_description_states_what_off_leaves_open():
    """Off is the compatible default, not the safe one, and the key must say so."""
    text = VCSConfig.model_fields["require_identity_mapping_for_commands"].description or ""
    assert "unlink" in text
    assert "push access" in text
