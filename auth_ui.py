# -*- coding: utf-8 -*-
"""
auth_ui.py
==========
Verbindet db.py + twitch_auth.py zu fertigen Streamlit-Bausteinen:

  - render_login_gate()     -> in main() ganz oben aufrufen.
                                Gibt True zurück, wenn der Nutzer eingeloggt
                                UND nicht gesperrt ist. Bei False: einfach
                                `return` in main(), der Rest der App läuft
                                dann nicht.
  - render_admin_dashboard() -> irgendwo in main() aufrufen (z.B. direkt nach
                                dem Login-Gate). Rendert sich nur, wenn der
                                eingeloggte Nutzer is_admin == True hat.
"""

from typing import Any, Dict, Set
import html as html_lib
import logging

import streamlit as st

import db
import maintenance
import twitch_auth

# ---------------------------------------------------------------------------
# Twitch-IDs (nicht Usernamen!), die beim ersten Login automatisch
# is_admin = True bekommen. So kommst du selbst initial ins Admin-Dashboard,
# ohne direkt in der SQLite-Datei herumzueditieren.
# Deine Twitch-ID findest du z.B. über https://streamscharts.com/tools/convert-username
# ---------------------------------------------------------------------------
BOOTSTRAP_ADMIN_TWITCH_IDS: Set[str] = {
     "171478372",
     "133037208",
}

# ---------------------------------------------------------------------------
# Twitch-IDs, die beim ersten Login automatisch is_supporter = True bekommen
# (gleiches Muster wie BOOTSTRAP_ADMIN_TWITCH_IDS oben, nur für den Rang
# Supporter statt Admin). Einfach die Twitch-ID hier eintragen.
# ---------------------------------------------------------------------------
BOOTSTRAP_SUPPORTER_TWITCH_IDS: Set[str] = {
      "564392933",
}


def _show_database_error(exc: Exception, context: str = "Anmeldung") -> None:
    """Zeigt bei Firestore-Quota-Fehlern den dynamischen Tages-Reset in deutscher Zeit."""
    from datetime import datetime, time as datetime_time, timedelta
    from zoneinfo import ZoneInfo

    details = f"{type(exc).__name__} {exc}".lower()
    quota_error = any(term in details for term in (
        "resourceexhausted", "resource exhausted", "quota exceeded",
        "quota_failure", "daily quota", "maximum number of"
    ))

    if quota_error:
        now_pt = datetime.now(ZoneInfo("America/Los_Angeles"))
        next_reset_pt = datetime.combine(
            now_pt.date() + (timedelta(days=1) if now_pt.time() >= datetime_time(0, 0) else timedelta()),
            datetime_time.min,
            tzinfo=ZoneInfo("America/Los_Angeles"),
        )
        reset_de = next_reset_pt.astimezone(ZoneInfo("Europe/Berlin"))
        st.error(
            "🚧 **Dropdex ist gerade stark ausgelastet**\n\n"
            "Das tägliche kostenlose Firebase-/Firestore-Kontingent ist ausgeschöpft. "
            "Anmeldung und Registrierung sind deshalb vorübergehend nicht möglich. "
            "Bitte versuche es nach der täglichen Aktualisierung erneut."
        )
        st.info(
            f"🕒 **Voraussichtlicher Kontingent-Reset: {reset_de:%d.%m.%Y um %H:%M Uhr} "
            "deutscher Zeit**"
        )
    else:
        st.error(
            f"🚧 **Die Dropdex-Datenbank ist momentan nicht erreichbar.** "
            f"{context} konnte gerade nicht abgeschlossen werden. "
            "Bitte versuche es in einigen Minuten erneut."
        )

    if st.button("🔄 Erneut versuchen", key="retry_database_error"):
        st.rerun()


def _handle_oauth_callback() -> None:
    """Wird bei jedem Rerun aufgerufen; reagiert nur, wenn Twitch uns per
    Redirect ?code=...&state=... zurückgeschickt hat."""
    params = st.query_params
    code = params.get("code")
    state = params.get("state")
    if not code:
        return

    if not twitch_auth.verify_state(state):
        st.error("⚠️ Login fehlgeschlagen (ungültiger oder abgelaufener Login-Versuch). Bitte erneut versuchen.")
        st.query_params.clear()
        return

    access_token = twitch_auth.exchange_code_for_token(code)
    if not access_token:
        st.error("⚠️ Login bei Twitch fehlgeschlagen (Token konnte nicht abgerufen werden).")
        st.query_params.clear()
        return

    twitch_user = twitch_auth.get_twitch_user(access_token)
    if not twitch_user:
        st.error("⚠️ Twitch-Nutzerdaten konnten nicht abgerufen werden.")
        st.query_params.clear()
        return

    user = db.get_or_create_user(**twitch_user)
    if user["twitch_id"] in BOOTSTRAP_ADMIN_TWITCH_IDS and not user["is_admin"]:
        db.set_admin(user["id"], True)  # setzt intern auch is_approved = True
        user = db.get_user_by_twitch_id(user["twitch_id"])
    if user["twitch_id"] in BOOTSTRAP_SUPPORTER_TWITCH_IDS and not user["is_supporter"]:
        db.set_supporter(user["id"], True)
        user = db.get_user_by_twitch_id(user["twitch_id"])

    st.session_state["auth_user"] = user

    # "Eingeloggt bleiben": Session-Token erzeugen und in der URL mitführen, statt sie
    # zu leeren. Bei einem Reload (F5) schickt der Browser genau diese URL erneut mit,
    # wir erkennen das Token unten in _restore_session_from_url() und loggen automatisch
    # wieder ein - ganz ohne erneuten Twitch-Redirect.
    session_token = db.create_session(user["twitch_id"])
    st.query_params.clear()
    st.query_params["session"] = session_token
    st.session_state["session_token"] = session_token
    st.rerun()


def _restore_session_from_url() -> bool:
    """Stellt die URL-Session wieder her; temporäre Firestore-Fehler beenden nicht die App."""
    if st.session_state.get("auth_user"):
        return True
    token = st.query_params.get("session")
    if not token:
        return True
    try:
        user = db.get_user_by_session_token(token)
    except Exception:  # noqa: BLE001
        # ResourceExhausted/UNAVAILABLE sind vorübergehende Backend-Probleme.
        # Das Token bleibt absichtlich in der URL und wird nicht als ungültig gelöscht.
        logging.exception("Dropdex-Session konnte vorübergehend nicht aus Firestore geladen werden")
        st.warning(
            "Deine gespeicherte Anmeldung kann gerade nicht geprüft werden, weil Firestore "
            "vorübergehend ausgelastet ist. Deine Sitzung bleibt erhalten. Bitte versuche es erneut."
        )
        if st.button("🔄 Erneut versuchen", key="retry_session_restore"):
            st.rerun()
        return False
    if user:
        st.session_state["auth_user"] = user
        st.session_state["session_token"] = token
    else:
        # Nur ein sicher als ungültig/abgelaufen bestätigtes Token entfernen.
        st.query_params.clear()
    return True


def _render_center_login() -> None:
    """Cinematic Dropdex TauschBörse intro with delayed Twitch login."""
    st.markdown(
        r"""
        <style>
        @keyframes ddxIntroFade {
            0%, 78% { opacity: 1; visibility: visible; }
            100% { opacity: 0; visibility: hidden; }
        }
        @keyframes ddxLogoRise {
            0% { opacity: 0; transform: translateY(36px) scale(.78) rotateX(24deg); filter: blur(16px); }
            62% { opacity: 1; transform: translateY(-5px) scale(1.035) rotateX(0); filter: blur(0); }
            100% { opacity: 1; transform: translateY(0) scale(1); filter: blur(0); }
        }
        @keyframes ddxOrbit { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
        @keyframes ddxOrbitReverse { from { transform: rotate(360deg); } to { transform: rotate(0deg); } }
        @keyframes ddxFloatA { 0%,100% { transform: translate3d(0,0,0) rotate(-13deg); } 50% { transform: translate3d(-17px,-24px,0) rotate(-5deg); } }
        @keyframes ddxFloatB { 0%,100% { transform: translate3d(0,0,0) rotate(13deg); } 50% { transform: translate3d(18px,-19px,0) rotate(6deg); } }
        @keyframes ddxFloatC { 0%,100% { transform: translate3d(0,0,0) rotate(1deg) scale(1); } 50% { transform: translate3d(0,-16px,0) rotate(-2deg) scale(1.045); } }
        @keyframes ddxPulse { 0%,100% { opacity: .58; transform: scale(.93); } 50% { opacity: 1; transform: scale(1.1); } }
        @keyframes ddxShimmer { 0% { background-position: -220% 0; } 100% { background-position: 220% 0; } }
        @keyframes ddxBeam { 0% { transform: translateX(-120%) skewX(-18deg); opacity: 0; } 25% { opacity: .8; } 70% { opacity: .5; } 100% { transform: translateX(220%) skewX(-18deg); opacity: 0; } }
        @keyframes ddxLoginReveal {
            0% { opacity: 0; transform: translateY(28px) scale(.92); filter: blur(9px); }
            72% { opacity: 1; transform: translateY(-4px) scale(1.035); filter: blur(0); }
            100% { opacity: 1; transform: translateY(0) scale(1); filter: blur(0); }
        }
        .ddx-intro {
            position: fixed; inset: 0; z-index: 999999; overflow: hidden;
            display: grid; place-items: center; text-align: center;
            background:
              radial-gradient(ellipse at 50% 48%, rgba(116,76,255,.32), transparent 34%),
              radial-gradient(ellipse at 15% 82%, rgba(18,210,190,.15), transparent 33%),
              radial-gradient(ellipse at 87% 14%, rgba(119,75,255,.2), transparent 34%),
              linear-gradient(135deg,#050610 0%,#0b1020 48%,#080713 100%);
            animation: ddxIntroFade 8s cubic-bezier(.7,0,.2,1) forwards;
            pointer-events: none;
        }
        .ddx-intro:before, .ddx-intro:after {
            content:""; position:absolute; width:min(78vw,850px); aspect-ratio:1;
            border:1px solid rgba(164,139,255,.2); border-radius:50%;
            box-shadow:0 0 90px rgba(111,75,255,.16), inset 0 0 100px rgba(111,75,255,.1);
            animation:ddxOrbit 28s linear infinite;
        }
        .ddx-intro:after {
            width:min(59vw,640px); border-style:dashed; border-color:rgba(95,226,218,.22);
            animation:ddxOrbitReverse 36s linear infinite;
        }
        .ddx-stars {
            position:absolute; inset:-50%; opacity:.75;
            background-image:
              radial-gradient(2px 2px at 12% 18%, #fff 50%, transparent 60%),
              radial-gradient(1px 1px at 34% 72%, #b8a5ff 50%, transparent 60%),
              radial-gradient(2px 2px at 68% 32%, #fff 50%, transparent 60%),
              radial-gradient(1px 1px at 83% 81%, #72e6dd 50%, transparent 60%),
              radial-gradient(1px 1px at 52% 12%, #fff 50%, transparent 60%),
              radial-gradient(2px 2px at 21% 59%, #8d78ff 50%, transparent 60%);
            background-size:370px 310px; animation:ddxOrbit 100s linear infinite;
        }
        .ddx-beam {
            position:absolute; top:0; bottom:0; left:0; width:24%;
            background:linear-gradient(90deg,transparent,rgba(168,145,255,.13),rgba(99,231,221,.1),transparent);
            filter:blur(9px); animation:ddxBeam 5.5s ease-in-out 1.1s infinite;
        }
        .ddx-intro-content {
            position:relative; z-index:2; width:min(760px,94vw); padding:22px 18px 30px;
            animation:ddxLogoRise 1.5s cubic-bezier(.16,1,.3,1) both;
        }
        .ddx-card-stage {
            position:relative; width:230px; height:174px; margin:0 auto 10px;
            perspective:900px; filter:drop-shadow(0 22px 35px rgba(0,0,0,.48));
        }
        .ddx-card {
            position:absolute; left:50%; top:13px; width:104px; height:142px;
            margin-left:-52px; border-radius:15px; overflow:hidden;
            border:1px solid rgba(216,207,255,.74);
            background:
              radial-gradient(circle at 50% 38%,rgba(180,164,255,.45),transparent 40%),
              linear-gradient(145deg,#292052 0%,#111a31 55%,#102b36 100%);
            box-shadow:0 0 28px rgba(139,105,255,.34),inset 0 0 0 5px rgba(255,255,255,.045);
        }
        .ddx-card:before {
            content:""; position:absolute; inset:8px; border:1px solid rgba(205,194,255,.35);
            border-radius:9px; background:repeating-linear-gradient(135deg,transparent 0 12px,rgba(255,255,255,.035) 13px 14px);
        }
        .ddx-card:after {
            content:"✦"; position:absolute; inset:0; display:grid; place-items:center;
            color:#eeeaff; font-size:57px; text-shadow:0 0 12px #b19dff,0 0 32px #8b70ff;
        }
        .ddx-card--left { transform:translateX(-78px) rotate(-17deg) rotateY(18deg); animation:ddxFloatA 4s ease-in-out infinite; }
        .ddx-card--right { transform:translateX(78px) rotate(17deg) rotateY(-18deg); animation:ddxFloatB 4.6s ease-in-out infinite; }
        .ddx-card--center { z-index:2; top:0; width:116px; height:158px; margin-left:-58px;
            border-color:#d8ceff; background:
              radial-gradient(circle at 50% 42%,rgba(118,232,224,.35),transparent 42%),
              linear-gradient(145deg,#5945a4 0%,#20214a 54%,#123b4a 100%);
            box-shadow:0 0 30px rgba(145,113,255,.65),0 0 90px rgba(107,83,255,.3),inset 0 0 0 5px rgba(255,255,255,.07);
            animation:ddxFloatC 3.8s ease-in-out infinite;
        }
        .ddx-card--center:after { font-size:68px; color:#fff; text-shadow:0 0 15px #8bfff0,0 0 38px #ad91ff; }
        .ddx-title {
            margin:7px 0 0; color:#fff; font-size:clamp(43px,8vw,82px); line-height:.94;
            font-weight:1000; letter-spacing:-.075em;
            text-shadow:0 0 22px rgba(156,126,255,.8),0 0 75px rgba(104,76,255,.56);
        }
        .ddx-title em { color:#bbaaff; font-style:normal; }
        .ddx-market-title {
            margin:12px 0 0; font-size:clamp(19px,3.8vw,34px); line-height:1;
            font-weight:950; letter-spacing:.22em; text-transform:uppercase;
            background:linear-gradient(90deg,#77e9df 5%,#fff 42%,#c2aaff 75%,#77e9df 100%);
            background-size:220% 100%; -webkit-background-clip:text; background-clip:text;
            color:transparent; animation:ddxShimmer 3.2s linear infinite;
            filter:drop-shadow(0 0 15px rgba(132,111,255,.36));
        }
        .ddx-subtitle { margin:17px 0 0; color:#c0c6dc; font-size:clamp(10px,1.5vw,14px);
            letter-spacing:.25em; font-weight:800; text-transform:uppercase; }
        .ddx-tagline { margin:9px 0 0; color:#7f8ca9; font-size:11px; letter-spacing:.16em; }
        .ddx-loading { width:min(290px,66vw); height:4px; margin:29px auto 0; overflow:hidden;
            border-radius:9px; background:#ffffff19; box-shadow:0 0 18px rgba(132,111,255,.18); }
        .ddx-loading:after { content:""; display:block; height:100%; width:42%;
            background:linear-gradient(90deg,transparent,#a99aff,#69e7db,transparent);
            background-size:220% 100%; animation:ddxShimmer 1.35s linear infinite; }
        .ddx-loading-label { margin-top:10px; color:#67738f; font-size:9px; letter-spacing:.3em; text-transform:uppercase; }
        div[data-testid="stLinkButton"], .stLinkButton {
            opacity:0; transform:translateY(24px) scale(.95);
            animation:ddxLoginReveal 1.2s cubic-bezier(.16,1,.3,1) 5s both;
        }
        @media (max-width:600px) {
            .ddx-card-stage { transform:scale(.82); margin-bottom:-5px; }
            .ddx-title { font-size:clamp(40px,14vw,64px); }
            .ddx-market-title { letter-spacing:.13em; }
            .ddx-subtitle { letter-spacing:.12em; }
        }
        @media (prefers-reduced-motion: reduce) {
            .ddx-intro { animation:ddxIntroFade .01s linear .01s forwards; }
            .ddx-intro-content, .ddx-card, .ddx-stars, .ddx-beam, .ddx-intro:before, .ddx-intro:after { animation:none; }
            div[data-testid="stLinkButton"], .stLinkButton { opacity:1; transform:none; animation:none; }
        }
        </style>
        <div class="ddx-intro" aria-hidden="true">
          <div class="ddx-stars"></div>
          <div class="ddx-beam"></div>
          <div class="ddx-intro-content">
            <div class="ddx-card-stage">
              <div class="ddx-card ddx-card--left"></div>
              <div class="ddx-card ddx-card--right"></div>
              <div class="ddx-card ddx-card--center"></div>
            </div>
            <h1 class="ddx-title">DROP<em>DEX</em></h1>
            <div class="ddx-market-title">TAUSCHBÖRSE</div>
            <p class="ddx-subtitle">Sammeln · Entdecken · Tauschen</p>
            <p class="ddx-tagline">DEINE KARTEN · DEINE COMMUNITY · DEIN TRADE</p>
            <div class="ddx-loading"></div>
            <div class="ddx-loading-label">Dein nächster Tausch beginnt gleich</div>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.markdown("<div style='height: 8vh;'></div>", unsafe_allow_html=True)
    col_l, col_mid, col_r = st.columns([1, 1.4, 1])
    with col_mid:
        st.markdown(
            "<div style='text-align:center; font-size:2.4rem;'>👋</div>",
            unsafe_allow_html=True,
        )
        st.markdown(
            "<h3 style='text-align:center; margin-top:0;'>Willkommen bei Dropdex TauschBörse</h3>"
            "<p style='text-align:center; color:#a2a4bd;'>"
            "Deine Sammlung. Deine Tauschpartner. Deine Community.</p>",
            unsafe_allow_html=True,
        )
        if twitch_auth.is_configured():
            login_url = twitch_auth.get_login_url()
            st.link_button(
                "🟣 Mit Twitch anmelden",
                login_url,
                type="primary",
                use_container_width=True,
            )
        else:
            st.error(
                "Der Twitch-Login ist noch nicht konfiguriert. "
                "Hinterlege TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET und "
                "TWITCH_REDIRECT_URI in den Streamlit-Secrets."
            )


def _render_maintenance_page(show_admin_login: bool = False) -> None:
    """Vollbild-Wartungsseite mit dauerhaft laufender Animation."""
    login_html = ""
    if show_admin_login and twitch_auth.is_configured():
        login_url = html_lib.escape(str(twitch_auth.get_login_url()), quote=True)
        login_html = (
            '<a class="ddx-maintenance-admin" href="' + login_url + '">'
            '🛡️ Admin-Anmeldung mit Twitch</a>'
            '<p class="ddx-maintenance-note">Nur freigeschaltete Admin-Konten können die Wartung umgehen.</p>'
        )
    elif show_admin_login:
        login_html = '<p class="ddx-maintenance-note">Die Admin-Anmeldung ist momentan nicht konfiguriert.</p>'

    st.markdown(
        r"""
        <style>
        @keyframes ddxMaintSpin { to { transform:rotate(360deg); } }
        @keyframes ddxMaintSpinBack { to { transform:rotate(-360deg); } }
        @keyframes ddxMaintPulse { 0%,100% { opacity:.45; transform:scale(.94); } 50% { opacity:1; transform:scale(1.06); } }
        @keyframes ddxMaintSweep { 0% { transform:translateX(-130%); } 100% { transform:translateX(360%); } }
        @keyframes ddxMaintFloat { 0%,100% { transform:translateY(0) rotate(-8deg); } 50% { transform:translateY(-13px) rotate(5deg); } }
        .ddx-maintenance {
          position:fixed;inset:0;z-index:2147483647;display:grid;place-items:center;overflow:hidden;
          padding:24px;color:#f5f6ff;text-align:center;
          background:radial-gradient(ellipse at 50% 43%,#282456 0%,#11172d 42%,#060914 82%);
          font-family:Inter,Segoe UI,Arial,sans-serif;
        }
        .ddx-maintenance:before {
          content:"";position:absolute;inset:-45%;
          background:repeating-linear-gradient(90deg,transparent 0 59px,#aab4ff0b 60px),
                     repeating-linear-gradient(0deg,transparent 0 59px,#aab4ff0b 60px);
          transform:perspective(520px) rotateX(62deg) scale(1.7);transform-origin:50% 70%;
          animation:ddxMaintSweep 12s linear infinite;
        }
        .ddx-maintenance:after {
          content:"";position:absolute;inset:0;pointer-events:none;
          background:radial-gradient(ellipse at center,transparent 25%,#030610bd 100%);
        }
        .ddx-maintenance-card {
          position:relative;z-index:2;width:min(670px,96vw);padding:clamp(28px,5vw,54px) 25px;
          border:1px solid #9891ff42;border-radius:26px;
          background:linear-gradient(145deg,#161b35eF,#0d1426ee);
          box-shadow:0 28px 100px #0009,0 0 90px #776aff1b,inset 0 1px #ffffff18;
          backdrop-filter:blur(18px);
        }
        .ddx-maintenance-orbits {
          position:relative;width:170px;height:170px;margin:0 auto 23px;border:1px solid #a99cff42;
          border-radius:50%;box-shadow:0 0 52px #8d7aff25,inset 0 0 44px #8d7aff17;
          animation:ddxMaintSpin 16s linear infinite;
        }
        .ddx-maintenance-orbits:before,.ddx-maintenance-orbits:after {
          content:"";position:absolute;inset:13px;border:1px dashed #77e7df5c;border-radius:50%;
          animation:ddxMaintSpinBack 11s linear infinite;
        }
        .ddx-maintenance-orbits:after { inset:34px;border-style:solid;border-color:#d8c68a65;animation-duration:8s; }
        .ddx-maintenance-core {
          position:absolute;inset:50px;display:grid;place-items:center;border-radius:22px;
          background:linear-gradient(135deg,#9686ff,#4b4c9f 68%,#257d83);
          box-shadow:0 0 42px #9686ff9c,0 10px 32px #0009;font-size:43px;
          animation:ddxMaintPulse 2.4s ease-in-out infinite;
        }
        .ddx-maintenance-kicker { color:#aaa4ff;font-size:10px;font-weight:900;letter-spacing:.34em;text-transform:uppercase; }
        .ddx-maintenance-title {
          margin:13px 0 9px;font-size:clamp(29px,5.6vw,49px);line-height:1.04;font-weight:950;letter-spacing:-.045em;
          background:linear-gradient(100deg,#fff 10%,#c9c1ff 48%,#7ce4dc 84%);
          color:transparent;background-clip:text;-webkit-background-clip:text;
        }
        .ddx-maintenance-copy { margin:0 auto;color:#bec8e0;font-size:14px;line-height:1.7;max-width:480px; }
        .ddx-maintenance-loader {
          position:relative;width:min(360px,78vw);height:5px;margin:28px auto 13px;
          overflow:hidden;border-radius:99px;background:#ffffff1a;
        }
        .ddx-maintenance-loader:after {
          content:"";position:absolute;inset:0;width:38%;border-radius:inherit;
          background:linear-gradient(90deg,transparent,#a99aff,#6ce0d7,transparent);
          box-shadow:0 0 20px #9f91ff;animation:ddxMaintSweep 2s ease-in-out infinite;
        }
        .ddx-maintenance-state { color:#8f9dbd;font-size:10px;font-weight:800;letter-spacing:.19em;text-transform:uppercase; }
        .ddx-maintenance-admin {
          display:inline-flex;align-items:center;justify-content:center;gap:8px;margin-top:27px;
          padding:12px 19px;border:1px solid #8277d9;border-radius:12px;
          background:linear-gradient(135deg,#5d52ad,#343b78);color:#fff!important;
          font-weight:800;text-decoration:none!important;box-shadow:0 8px 28px #5344b744;
        }
        .ddx-maintenance-admin:hover { border-color:#c5bbff;filter:brightness(1.13); }
        .ddx-maintenance-note { margin:10px 0 0;color:#7f8cad;font-size:11px; }
        @media(prefers-reduced-motion:reduce) {
          .ddx-maintenance:before,.ddx-maintenance-orbits,.ddx-maintenance-orbits:before,
          .ddx-maintenance-orbits:after,.ddx-maintenance-core,.ddx-maintenance-loader:after { animation:none!important; }
        }
        </style>
        <div class="ddx-maintenance" role="status" aria-live="polite">
          <div class="ddx-maintenance-card">
            <div class="ddx-maintenance-orbits" aria-hidden="true"><div class="ddx-maintenance-core">🎴</div></div>
            <div class="ddx-maintenance-kicker">Dropdex TauschBörse</div>
            <h1 class="ddx-maintenance-title">Sorry, wir warten gerade die Seite.</h1>
            <p class="ddx-maintenance-copy">Wir bringen die TauschBörse auf den neuesten Stand. Decks, Karten und Community werden gewartet und geprüft. Gleich geht es weiter.</p>
            <div class="ddx-maintenance-loader" aria-hidden="true"></div>
            <div class="ddx-maintenance-state">Wartungsarbeiten laufen · Bitte habe einen Moment Geduld</div>
            __ADMIN_LOGIN_SLOT__
          </div>
        </div>
        """.replace("__ADMIN_LOGIN_SLOT__", login_html),
        unsafe_allow_html=True,
    )


def render_login_gate() -> bool:
    """Login-Button / Bann-Meldung in der Sidebar.

    Rückgabewert:
        True  -> Nutzer ist eingeloggt und NICHT gesperrt -> App darf rendern
        False -> Nutzer ist ausgeloggt ODER gesperrt -> main() sollte returnen
    """
    try:
        db.init_db()
    except Exception as exc:  # noqa: BLE001
        logging.exception("Dropdex-Firestore konnte nicht initialisiert werden")
        _show_database_error(exc, "Der Seitenaufruf")
        return False

    # Die Bereinigung ist nicht Teil der Anmeldung und darf einen Login nicht blockieren.
    try:
        db.delete_expired_sessions()
    except Exception:  # noqa: BLE001
        logging.exception("Abgelaufene Dropdex-Sessions konnten nicht bereinigt werden")

    try:
        _handle_oauth_callback()
    except Exception as exc:  # noqa: BLE001
        logging.exception("Twitch-Anmeldung konnte wegen eines Datenbankfehlers nicht abgeschlossen werden")
        _show_database_error(exc, "Die Anmeldung")
        return False

    if not _restore_session_from_url():
        return False

    user = st.session_state.get("auth_user")

    # Während der Wartung bleibt die Seite öffentlich erreichbar; nicht angemeldete
    # Besucher sehen die Wartungsanimation und einen ausschließlich für Admins
    # gedachten Twitch-Login. Bei einem Firestore-Ausfall bleibt der sichere Login-Gate
    # geschlossen; es wird niemals aus einem Fehler ein Admin- oder Nutzerzugang abgeleitet.
    try:
        maintenance_enabled = maintenance.is_maintenance_mode()
    except Exception as exc:  # noqa: BLE001
        logging.exception("Dropdex-Wartungsstatus konnte nicht aus Firestore gelesen werden")
        # Bei Datenbank-/Kontingentfehlern keine falsche Wartungsseite anzeigen.
        # Admins mit bereits bestehender Session dürfen wie bisher weiterarbeiten.
        if user and user.get("is_admin"):
            maintenance_enabled = False
        else:
            _show_database_error(exc, "Die Datenbankprüfung")
            return False
    if maintenance_enabled and (not user or not user.get("is_admin")):
        _render_maintenance_page(show_admin_login=not bool(user))
        return False

    # Status frisch aus der DB nachladen (ein Admin könnte ihn inzwischen
    # geändert haben, z.B. gerade eben gesperrt).
    if user:
        try:
            fresh = db.get_user_by_twitch_id(user["twitch_id"])
        except Exception:  # noqa: BLE001
            logging.exception("Dropdex-Kontostatus konnte nicht aus Firestore geprüft werden")
            st.error("Dein Kontostatus kann gerade nicht geprüft werden, weil die Datenbank ausgelastet ist. Bitte erneut versuchen.")
            return False
        if fresh:
            user = fresh
            st.session_state["auth_user"] = user
        else:
            user = None
            st.session_state.pop("auth_user", None)

    with st.sidebar:
        st.markdown('<div class="side-nav-label">ACCOUNT</div>', unsafe_allow_html=True)
        if user:
            if user.get("profile_image_url"):
                avatar_html = f'<img class="account-avatar" src="{html_lib.escape(user["profile_image_url"])}" alt="">'
            else:
                avatar_html = '<div class="account-avatar account-avatar--fallback">👤</div>'
            if user["is_admin"]:
                badge_html = '<div class="account-badge account-badge--admin">🛡️ Admin</div>'
            elif user["is_supporter"]:
                badge_html = '<div class="account-badge account-badge--supporter">🧡 Supporter</div>'
            else:
                badge_html = ""
            st.markdown(
                f'<div class="account-card">{avatar_html}'
                f'<div class="account-meta">'
                f'<div class="account-name">{html_lib.escape(user["twitch_username"])}</div>'
                f'{badge_html}</div></div>',
                unsafe_allow_html=True,
            )
            # Der Wartungsschalter befindet sich zentral unter Admin > Monitoring.
            if st.button("🚪  Ausloggen", key="btn_logout", use_container_width=True):
                token = st.session_state.get("session_token")
                if token:
                    db.delete_session(token)
                st.session_state.pop("auth_user", None)
                st.session_state.pop("session_token", None)
                st.query_params.clear()
                st.rerun()
        else:
            if twitch_auth.is_configured():
                login_url = twitch_auth.get_login_url()
                st.link_button("🟣 Mit Twitch anmelden", login_url, type="primary", use_container_width=True)
                st.caption("Login erforderlich, um die Tauschbörse zu nutzen.")
            else:
                st.warning("Twitch-Login ist noch nicht konfiguriert. Bitte Admin informieren.")
        st.markdown('<hr class="side-divider">', unsafe_allow_html=True)

    if not user:
        _render_center_login()
        return False

    if user["is_banned"]:
        st.error("🚫 Dein Account ist für dieses Tool gesperrt.")
        return False

    if not user["is_approved"]:
        st.warning(
            "⏳ Dein Account wartet noch auf Freigabe durch einen Admin oder Supporter. "
            "Schau gleich nochmal vorbei – sobald du freigegeben bist, hast du automatisch Zugriff."
        )
        return False

    # ---- Wartungsmodus: nur Admins kommen durch, alle anderen sehen nur diese
    # Meldung statt der eigentlichen App (siehe maintenance.py + Toggle oben). ----
    if maintenance.is_maintenance_mode() and not user["is_admin"]:
        _render_maintenance_page(show_admin_login=True)
        return False

    return True


ADMIN_CSS = """
<style>
.admin-shell { display:flex; gap:0; border-radius:18px; overflow:hidden;
    border:1px solid #2a2c45; margin: 6px 0 26px 0; background:#0d0e18; }
.admin-nav {
    background: linear-gradient(180deg, #1c1030 0%, #120c1f 100%);
    padding: 18px 12px; min-width: 190px; border-right: 1px solid #2a2c45;
}
.admin-nav-title { font-weight:800; color:#eceef8; font-size:0.95rem;
    padding: 4px 6px 14px 6px; }
.admin-col { padding: 20px 22px; }
.admin-col-right { border-left: 1px solid #2a2c45; min-width: 260px; max-width: 300px; }
.admin-header-row { display:flex; align-items:center; justify-content:space-between;
    margin-bottom: 14px; }
.admin-header-row h3 { margin:0; font-size:1.15rem; color:#eceef8; }
.admin-count { color:#8b8d9e; font-size:0.82rem; margin-left:8px; }
.admin-row {
    display:flex; align-items:center; gap:12px; padding:9px 10px; border-radius:10px;
    border:1px solid transparent;
}
.admin-row:hover { background: rgba(255,255,255,0.03); border-color:#2a2c45; }
.admin-avatar { width:34px; height:34px; border-radius:50%; object-fit:cover;
    border:1px solid #2a2c45; flex-shrink:0; background:#1c1d2c; }
.admin-name { font-weight:700; color:#e7e7ef; font-size:0.92rem; }
.admin-sub { color:#7d7f97; font-size:0.72rem; }
.admin-badge {
    display:inline-block; padding:2px 9px; border-radius:6px; font-size:0.68rem;
    font-weight:800; white-space:nowrap; text-transform:uppercase; letter-spacing:0.02em;
}
.admin-badge-admin { background: rgba(245,158,11,0.18); color:#f59e0b; border:1px solid #f59e0b; }
.admin-badge-supporter { background: rgba(192,38,211,0.18); color:#d94ded; border:1px solid #c026d3; }
.admin-badge-viewer { background: rgba(156,163,175,0.18); color:#b7bac4; border:1px solid #9ca3af; }
.admin-badge-approved { background: rgba(34,197,94,0.18); color:#34d399; border:1px solid #22c55e; }
.admin-badge-pending { background: rgba(59,130,246,0.18); color:#5b9bff; border:1px solid #3b82f6; }
.admin-badge-banned { background: rgba(239,68,68,0.18); color:#f87171; border:1px solid #ef4444; }
.admin-detail-card { text-align:center; padding: 6px 4px 18px 4px; }
.admin-detail-card img { width:64px; height:64px; border-radius:50%; object-fit:cover;
    border:2px solid #2a2c45; margin-bottom:8px; }
.admin-detail-name { font-weight:800; font-size:1.05rem; color:#eceef8; }
.admin-info-label { color:#7d7f97; font-size:0.72rem; text-transform:uppercase;
    letter-spacing:0.04em; margin-top:12px; }
.admin-info-value { color:#e2e3f2; font-size:0.9rem; font-weight:600; margin-top:2px; }
.admin-empty { color:#7d7f97; font-size:0.85rem; padding: 20px 6px; text-align:center; }
.admin-stats-row { display:flex; gap:14px; margin: 10px 0 18px 0; }
.admin-stat {
    flex:1; background: linear-gradient(180deg, #1c1030 0%, #120c1f 100%);
    border:1px solid #2a2c45; border-radius:14px; padding: 14px 18px;
}
.admin-stat-label { color:#8b8d9e; font-size:0.78rem; text-transform:uppercase;
    letter-spacing:0.04em; margin-bottom:4px; }
.admin-stat-value { color:#eceef8; font-size:1.6rem; font-weight:800; }
.admin-stat-value.online { color:#3ecf72; }
.admin-stat-value.offline { color:#9ca3af; }
</style>
"""


def _rank(u: Dict[str, Any]) -> int:
    """Rang-Stufe für den Vergleich: Admin > Supporter > Zuschauer."""
    if u.get("is_admin"):
        return 3
    if u.get("is_supporter"):
        return 2
    return 1


def _can_ban(actor: Dict[str, Any], target: Dict[str, Any]) -> bool:
    """Admins dürfen jeden sperren/entsperren (außer sich selbst). Supporter dürfen das nur bei
    Nutzern, die im Rang UNTER ihnen stehen – also weder Admin noch Supporter sind."""
    if actor.get("id") == target.get("id"):
        return False
    if actor.get("is_admin"):
        return True
    return _rank(target) < _rank(actor)


def _can_revoke(actor: Dict[str, Any], target: Dict[str, Any]) -> bool:
    """Freigabe entziehen: nur bei freigegebenen, nicht gesperrten Nutzern, nie bei Admins,
    nie bei sich selbst, und Supporter nur bei Nutzern unter ihrem Rang (wie _can_ban)."""
    if not target.get("is_approved") or target.get("is_banned") or target.get("is_admin"):
        return False
    return _can_ban(actor, target)


def _rang_badge_html(u: Dict[str, Any]) -> str:
    if u.get("is_admin"):
        return '<span class="admin-badge admin-badge-admin">🛡️ Admin</span>'
    if u.get("is_supporter"):
        return '<span class="admin-badge admin-badge-supporter">🧡 Supporter</span>'
    return '<span class="admin-badge admin-badge-viewer">Zuschauer</span>'


def _status_badge_html(u: Dict[str, Any]) -> str:
    if u.get("is_banned"):
        return '<span class="admin-badge admin-badge-banned">🚫 Gesperrt</span>'
    if not u.get("is_approved"):
        return '<span class="admin-badge admin-badge-pending">⏳ Wartet</span>'
    return '<span class="admin-badge admin-badge-approved">✅ Freigegeben</span>'


def _online_dot_html(u: Dict[str, Any]) -> str:
    """Kleiner grüner/grauer Punkt für den Online-Status in der Admin-Nutzerliste,
    basierend auf db.is_user_online() (gleiche Schwelle wie im Chat)."""
    if db.is_user_online(u.get("last_seen")):
        return '<span title="online" style="color:#3ecf72;">🟢</span>'
    return '<span title="offline" style="color:#6b6d80;">⚪</span>'


def render_admin_dashboard() -> None:
    """Moderations-Dashboard im Stil „Nutzerübersicht / Freigaben / Gesperrt“ mit
    Detail-Panel rechts. Freigeben+Bannen für Admin + Supporter, volle Rechteverwaltung
    (Admin-/Supporter-Vergabe) nur für Admins. Rendert sich nur, wenn der eingeloggte
    Nutzer is_admin ODER is_supporter hat."""
    user = st.session_state.get("auth_user")
    if not user or not (user.get("is_admin") or user.get("is_supporter")):
        return

    is_full_admin = bool(user.get("is_admin"))
    st.markdown(ADMIN_CSS, unsafe_allow_html=True)

    st.markdown('<div class="section-title">🛠️ Moderations-Dashboard</div>', unsafe_allow_html=True)
    st.caption("auth_ui · Widerruf-Version 2")

    # ---- Statistik-Zeile: wie viele Profile gibt es insgesamt und wie viele davon sind
    # GERADE (siehe db.ONLINE_THRESHOLD_SECONDS) online bzw. offline. ----
    all_users_stats = db.get_all_users()
    online_n = sum(1 for u in all_users_stats if db.is_user_online(u.get("last_seen")))
    total_n = len(all_users_stats)
    st.markdown(
        '<div class="admin-stats-row">'
        f'<div class="admin-stat"><div class="admin-stat-label">👥 Profile hinterlegt</div>'
        f'<div class="admin-stat-value">{total_n}</div></div>'
        f'<div class="admin-stat"><div class="admin-stat-label">🟢 Gerade online</div>'
        f'<div class="admin-stat-value online">{online_n}</div></div>'
        f'<div class="admin-stat"><div class="admin-stat-label">⚪ Offline</div>'
        f'<div class="admin-stat-value offline">{total_n - online_n}</div></div>'
        '</div>',
        unsafe_allow_html=True,
    )

    with st.container(border=True):
        all_users = db.get_all_users()
        pending_count = sum(1 for u in all_users if not u["is_approved"] and not u["is_banned"])
        banned_count = sum(1 for u in all_users if u["is_banned"])

        # ---- Navigation: Admins UND Supporter sehen alle 3 Bereiche (inkl. voller
        # Nutzerübersicht) – wer davon wen sperren/entsperren darf, regelt _can_ban() unten. ----
        sections = [
            ("overview", "👥 Nutzerübersicht"), ("pending", f"🟢 Freigaben ({pending_count})"),
            ("banned", f"🚫 Gesperrt ({banned_count})"),
        ]
        active = st.session_state.get("admin_nav_section", sections[0][0])
        if active not in dict(sections):
            active = sections[0][0]

        nav_col, list_col, detail_col = st.columns([1, 2.6, 1.3])

        with nav_col:
            st.markdown('<div class="admin-nav-title">Bereich</div>', unsafe_allow_html=True)
            for key, label in sections:
                if st.button(
                    label, key=f"admin_nav_{key}", use_container_width=True,
                    type="primary" if key == active else "secondary",
                ):
                    st.session_state["admin_nav_section"] = key
                    st.session_state.pop("admin_page", None)
                    st.rerun()

        # ---- Liste je nach aktivem Bereich filtern ----
        if active == "pending":
            filtered = [u for u in all_users if not u["is_approved"] and not u["is_banned"]]
            title = "Freigaben"
        elif active == "banned":
            filtered = [u for u in all_users if u["is_banned"]]
            title = "Gesperrte User"
        else:
            filtered = all_users
            title = "Aktuelle User"

        with list_col:
            st.markdown(
                f'<div class="admin-header-row"><h3>{title}</h3>'
                f'<span class="admin-count">{len(filtered)} gesamt</span></div>',
                unsafe_allow_html=True,
            )
            search = st.text_input(
                "User suchen", key="admin_search", placeholder="🔍 User suchen …",
                label_visibility="collapsed",
            )
            if search.strip():
                needle = search.strip().lower()
                filtered = [u for u in filtered if needle in u["twitch_username"].lower()]

            if not filtered:
                st.markdown('<div class="admin-empty">Keine User in diesem Bereich.</div>', unsafe_allow_html=True)
            else:
                page_size = 10
                total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
                page = min(st.session_state.get("admin_page", 1), total_pages)
                start = (page - 1) * page_size
                page_users = filtered[start:start + page_size]

                selected_id = st.session_state.get("admin_selected_user_id")
                if page_users and selected_id not in {u["id"] for u in page_users} and selected_id not in {u["id"] for u in all_users}:
                    st.session_state["admin_selected_user_id"] = page_users[0]["id"]
                    selected_id = page_users[0]["id"]
                elif selected_id is None and page_users:
                    st.session_state["admin_selected_user_id"] = page_users[0]["id"]
                    selected_id = page_users[0]["id"]

                for u in page_users:
                    c_img, c_name, c_view, c_ok, c_ban = st.columns([0.6, 2.6, 0.7, 0.7, 0.7])
                    with c_img:
                        if u.get("profile_image_url"):
                            st.markdown(
                                f'<img class="admin-avatar" src="{html_lib.escape(u["profile_image_url"])}" />',
                                unsafe_allow_html=True,
                            )
                    with c_name:
                        st.markdown(
                            f'<div class="admin-name">{_online_dot_html(u)} {html_lib.escape(u["twitch_username"])}</div>'
                            f'<div style="margin-top:2px;">{_rang_badge_html(u)} {_status_badge_html(u)}</div>',
                            unsafe_allow_html=True,
                        )
                    with c_view:
                        if st.button("👁️", key=f"admin_view_{u['id']}", help="Details anzeigen"):
                            st.session_state["admin_selected_user_id"] = u["id"]
                            st.rerun()
                    with c_ok:
                        # Freigeben (unbanned + nicht freigegeben) darf jeder Moderator; Entbannen
                        # (is_banned) nur, wenn der Rang des Ziels unter dem eigenen liegt.
                        show_ok = (not u["is_approved"] and not u["is_banned"]) or \
                            (u["is_banned"] and _can_ban(user, u))
                        if show_ok:
                            if st.button("✅", key=f"admin_approve_{u['id']}", help="Freigeben / entbannen"):
                                db.set_approved(u["id"], True)
                                db.set_banned(u["id"], False)
                                st.rerun()
                        elif _can_revoke(user, u):
                            if st.button("↩️", key=f"admin_revoke_{u['id']}", help="Freigabe entziehen"):
                                db.set_approved(u["id"], False)
                                st.rerun()
                    with c_ban:
                        if not u["is_banned"] and _can_ban(user, u):
                            if st.button("🚫", key=f"admin_ban_{u['id']}", help="Bannen"):
                                db.set_banned(u["id"], True)
                                st.rerun()

                if total_pages > 1:
                    p_prev, p_info, p_next = st.columns([1, 3, 1])
                    with p_prev:
                        if st.button("‹", key="admin_page_prev", disabled=page <= 1, use_container_width=True):
                            st.session_state["admin_page"] = page - 1
                            st.rerun()
                    with p_info:
                        st.markdown(
                            f'<div style="text-align:center; color:#8b8d9e; font-size:0.82rem; padding-top:6px;">'
                            f'Zeige {start + 1}–{min(start + page_size, len(filtered))} von {len(filtered)}'
                            f"</div>",
                            unsafe_allow_html=True,
                        )
                    with p_next:
                        if st.button("›", key="admin_page_next", disabled=page >= total_pages, use_container_width=True):
                            st.session_state["admin_page"] = page + 1
                            st.rerun()

        # ---- Detail-Panel rechts für den ausgewählten User ----
        with detail_col:
            selected_id = st.session_state.get("admin_selected_user_id")
            selected = next((u for u in all_users if u["id"] == selected_id), None)
            if not selected:
                st.markdown('<div class="admin-empty">Wähle links einen User aus.</div>', unsafe_allow_html=True)
            else:
                avatar = selected.get("profile_image_url") or ""
                st.markdown(
                    '<div class="admin-detail-card">'
                    + (f'<img src="{html_lib.escape(avatar)}" />' if avatar else "")
                    + f'<div class="admin-detail-name">{html_lib.escape(selected["twitch_username"])}</div>'
                    + f'<div style="margin-top:6px;">{_status_badge_html(selected)}</div>'
                    + "</div>",
                    unsafe_allow_html=True,
                )
                st.markdown('<div class="admin-info-label">Rang</div>', unsafe_allow_html=True)
                st.markdown(f'<div class="admin-info-value">{_rang_badge_html(selected)}</div>', unsafe_allow_html=True)
                st.markdown('<div class="admin-info-label">Letzter Login</div>', unsafe_allow_html=True)
                st.markdown(
                    f'<div class="admin-info-value">{html_lib.escape(selected.get("last_login") or "–")}</div>',
                    unsafe_allow_html=True,
                )
                st.markdown('<div class="admin-info-label">Twitch-ID</div>', unsafe_allow_html=True)
                st.markdown(f'<div class="admin-info-value">{html_lib.escape(selected["twitch_id"])}</div>', unsafe_allow_html=True)

                st.markdown("<div style='margin-top:18px;'></div>", unsafe_allow_html=True)

                if selected["is_banned"]:
                    if _can_ban(user, selected):
                        if st.button("✅ Entbannen", key="admin_detail_unban", use_container_width=True, type="primary"):
                            db.set_banned(selected["id"], False)
                            st.rerun()
                    else:
                        st.caption("Dieser Nutzer steht in deinem Rang oder darüber – du kannst ihn nicht entbannen.")
                else:
                    if not selected["is_approved"]:
                        if st.button("✅ Freigeben", key="admin_detail_approve", use_container_width=True, type="primary"):
                            db.set_approved(selected["id"], True)
                            st.rerun()
                    elif _can_revoke(user, selected):
                        if st.button("↩️ Freigabe entziehen", key="admin_detail_revoke", use_container_width=True):
                            db.set_approved(selected["id"], False)
                            st.rerun()
                    else:
                        if selected["id"] == user["id"]:
                            st.caption("↩️ Bei dir selbst kannst du die Freigabe nicht entziehen.")
                        elif selected.get("is_admin"):
                            st.caption("↩️ Bei Admins kann die Freigabe nicht entzogen werden. Erst „Admin entziehen“.")
                        else:
                            st.caption("↩️ Freigabe kann bei diesem Nutzer nicht entzogen werden (Rang).")
                    if _can_ban(user, selected):
                        if st.button("🚫 Bannen", key="admin_detail_ban", use_container_width=True):
                            db.set_banned(selected["id"], True)
                            st.rerun()
                    elif selected["id"] != user["id"]:
                        st.caption("Dieser Nutzer steht in deinem Rang oder darüber – du kannst ihn nicht bannen.")

                if is_full_admin and selected["id"] != user["id"]:
                    st.markdown("<div style='margin-top:10px;'></div>", unsafe_allow_html=True)
                    if selected.get("is_admin"):
                        if st.button("🛡️ Admin entziehen", key="admin_detail_unadmin", use_container_width=True):
                            db.set_admin(selected["id"], False)
                            st.rerun()
                    else:
                        if st.button("🛡️ Zum Admin machen", key="admin_detail_admin", use_container_width=True):
                            db.set_admin(selected["id"], True)
                            st.rerun()
                    if selected.get("is_supporter"):
                        if st.button("🧡 Supporter entziehen", key="admin_detail_unsupp", use_container_width=True):
                            db.set_supporter(selected["id"], False)
                            st.rerun()
                    else:
                        if st.button("🧡 Zum Supporter machen", key="admin_detail_supp", use_container_width=True):
                            db.set_supporter(selected["id"], True)
                            st.rerun()

    # ---- Massen-Widerruf (nur Admins) ----
    if is_full_admin:
        with st.expander("🚨 Alle Freigaben auf einmal entziehen"):
            st.warning(
                "Entzieht **allen** Nutzern und Supportern die Freigabe (Admins ausgenommen). "
                "Alle Betroffenen müssen danach neu freigegeben werden."
            )
            confirm = st.checkbox("Ja, wirklich allen die Freigabe entziehen.", key="admin_confirm_mass_revoke")
            if st.button("💥 Alle Freigaben entziehen", type="primary", disabled=not confirm,
                         key="admin_mass_revoke_btn"):
                count = db.revoke_all_approvals_except_admins()
                st.success(f"Bei {count} Accounts wurde die Freigabe entzogen.")
                st.rerun()
