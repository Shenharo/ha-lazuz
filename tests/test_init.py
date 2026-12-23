"""Tests for entry setup helpers."""
from custom_components.lazuz import _options_changed


def test_token_save_does_not_count_as_options_change():
    # A token refresh updates entry.data only; options stay identical, so the
    # update listener must see no change and skip the reload. This is the race
    # we are guarding against: two accounts refreshing at once must not reload.
    options = {"club_id": "136"}
    assert _options_changed(options, dict(options)) is False
    # Empty options on both sides (the common case) also must not reload.
    assert _options_changed({}, {}) is False


def test_real_options_change_triggers_reload():
    assert _options_changed({}, {"club_id": "136"}) is True
    assert _options_changed({"club_id": "136"}, {"club_id": "137"}) is True
    assert _options_changed({"club_id": "136"}, {}) is True
