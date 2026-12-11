from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SettingsFormState:
    base_version: int
    revision: int = 0
    dirty: bool = False


def rebase_form_after_save(
    *,
    state: SettingsFormState,
    committed_version: int,
) -> SettingsFormState:
    """保存済みの版へ安全に基準を更新し、未保存入力のdirty状態は維持する。"""
    if committed_version < 0:
        raise ValueError("設定バージョンが不正です")
    return SettingsFormState(
        base_version=committed_version,
        revision=state.revision,
        dirty=state.dirty,
    )
