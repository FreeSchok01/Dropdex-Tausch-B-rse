# -*- coding: utf-8 -*-
"""Dropdex Kartenarchiv – Streamlit Cloud entry point.

The visual interface and application features are provided by the original
Dropdex Cloud UI in dropdex_streamlit_ui.py and dropdex_cloud_core.py.
"""
from __future__ import annotations

import streamlit as st

import auth_ui
import db


def main() -> None:
    st.set_page_config(
        page_title="Dropdex Kartenarchiv",
        page_icon="🎴",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
    st.markdown(
        """
        <style>
        #MainMenu,footer,[data-testid="stHeader"],[data-testid="stToolbar"]{visibility:hidden;height:0}
        .block-container{max-width:100%!important;padding:0!important}
        [data-testid="stAppViewContainer"]{background:#0b0e16}
        [data-testid="stMain"]{padding:0!important}
        iframe{border:0}
        </style>
        """,
        unsafe_allow_html=True,
    )

    # Twitch-Login, Freigabe und Sperrprüfung vor dem Laden der Anwendung.
    if not auth_ui.render_login_gate():
        return

    user = st.session_state.get("auth_user") or {}
    if not user:
        st.error("Deine Twitch-Sitzung konnte nicht geladen werden. Bitte melde dich erneut an.")
        return

    try:
        db.touch_last_seen(user["id"])
    except Exception:
        pass

    # Originaloberfläche mit Firestore-Backend.
    try:
        from dropdex_streamlit_ui import render_cloud_ui
        render_cloud_ui(user)
    except Exception as exc:  # noqa: BLE001
        st.error("Die Dropdex-Cloud-Oberfläche konnte nicht geladen werden.")
        if user.get("is_admin"):
            st.exception(exc)


if __name__ == "__main__":
    main()
