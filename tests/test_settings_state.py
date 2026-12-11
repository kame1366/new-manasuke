from ui.settings_state import (
    SettingsFormState,
    rebase_form_after_save,
)


def test_rebase_after_save_preserves_draft_dirty_state():
    state = SettingsFormState(
        base_version=3,
        revision=2,
        dirty=True,
    )

    rebased = rebase_form_after_save(
        state=state,
        committed_version=4,
    )

    assert rebased.base_version == 4
    assert rebased.revision == 2
    assert rebased.dirty
