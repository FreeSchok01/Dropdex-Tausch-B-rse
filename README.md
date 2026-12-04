# Dropdex – Tauschbörse (Desktop)

Die neue Anwendung ersetzt das bisherige Streamlit-System. Sie ist eine **Windows-Desktop-Anwendung mit pywebview** und startet lokal auf `127.0.0.1:8786`.

## Installation und Start

```powershell
py -m pip install -r requirements.txt
py -m playwright install chromium
py dropdex_tausch_matcher_app.py
```

Alternativ bleibt `app.py` als Start-Weiterleitung erhalten:

```powershell
py app.py
```

Unter Windows benötigt pywebview die Microsoft Edge WebView2 Runtime.

## Einmalige Login-Konfiguration

1. Kopiere `.env.example` nach `.env`.
2. Trage Twitch Client ID und Client Secret ein.
3. Registriere exakt diese Twitch OAuth Redirect URL: `http://127.0.0.1:8786/auth/twitch/callback`.
4. Lege den Firebase-Service-Account als `firebase-key.json` neben die Python-Dateien. Die Datei wird von Git ausgeschlossen. Alternativ kannst du `GOOGLE_APPLICATION_CREDENTIALS` auf einen lokalen Pfad setzen.
5. Starte die Anwendung erneut.

**Wichtig:** Verwende für Firebase dasselbe Projekt wie in der bisherigen Dropdex-Version. Die Anmeldung nutzt dieselben Firestore-Collections (`users`, `twitch_index`, `sessions`, `meta`). Bestehende Twitch-Konten, Rollen und Freigaben bleiben dadurch in derselben zentralen Datenbank erhalten. Firebase- und Twitch-Schlüssel niemals in GitHub hochladen.

## Login, Admin, Support und Freigabe

- Twitch OAuth mit dauerhafter Firestore-Sitzung.
- Neue Konten warten auf Freigabe; gesperrte oder nicht freigegebene Konten erhalten keinen Zugang.
- Die bisherigen Bootstrap-Admin- und Supporter-Twitch-IDs bleiben erhalten.
- Admins können Konten freigeben, sperren, entsperren, Freigaben entziehen, Admin-/Supporter-Rollen vergeben und alle Nicht-Admin-Freigaben gesammelt zurücksetzen.
- Supporter können normale Nutzer freigeben und moderieren, aber keine Rollen vergeben oder Konten mit gleichem/höherem Rang moderieren.
- Angemeldete Nutzer können Supportberichte erstellen. Diagnoseprotokolle und Ticketübersicht sind Admins und Supportern vorbehalten.
- Freigabe- und Rollenprüfungen liegen zusätzlich serverseitig an den API-Endpunkten.

## Datenhaltung und Betriebsgrenze

- **Konten und Freigaben:** zentral in Firestore.
- **Kartenarchiv, lokale Sammlungsdaten, Tauschlisten, Einstellungen und Backups:** im Datenordner `dropdex_archiv_daten` auf diesem Windows-PC.

Die neue pywebview-Anwendung ist kein Streamlit-Cloud-Dienst und bindet ihr Backend absichtlich nur an `127.0.0.1`. Lokale Archiv- und Community-Daten werden nicht automatisch zwischen mehreren PCs synchronisiert oder öffentlich bereitgestellt. Für eine gemeinsame Online-Tauschbörse über mehrere PCs wäre zusätzlich ein zentraler Server bzw. eine zentrale Datenablage erforderlich.
