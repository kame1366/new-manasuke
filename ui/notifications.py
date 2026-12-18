from typing import Literal

import streamlit as st
from streamlit.delta_generator import DeltaGenerator

NotificationKind = Literal["success", "info"]

_ICONS = {
    "success": ":material/check_circle:",
    "info": ":material/info:",
}


def show_toast(
    message: str,
    *,
    kind: NotificationKind = "success",
    long: bool = False,
    container: DeltaGenerator | None = None,
) -> None:
    toast = st.toast if container is None else container.toast
    toast(message, icon=_ICONS[kind], duration="long" if long else "short")


def show_flash(
    key: str,
    *,
    message: str | None = None,
    kind: NotificationKind = "success",
    container: DeltaGenerator | None = None,
) -> None:
    """Consume a participant-specific flash after the operation's rerun."""
    flash = st.session_state.pop(key, None)
    if flash:
        show_toast(
            message if message is not None else flash,
            kind=kind,
            container=container,
        )
