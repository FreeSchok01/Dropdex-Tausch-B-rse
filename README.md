# Dropdex Kartenarchiv – Streamlit Cloud

Die Online-Anwendung verwendet die **Originaloberfläche des Dropdex-Kartenarchivs** aus der Desktop-Fassung. `app.py` ist der Haupt-Einstiegspunkt; `dropdex_tausch_matcher_app.py` bleibt als kompatibler Alternativname erhalten. Beide starten dieselbe Anwendung in Streamlit Community Cloud. Es wird keine Windows-Desktop-App und kein lokaler HTTP-Server gestartet.

## Online-Betrieb

Die bestehende Adresse bleibt erhalten:

https://dropdex-tausch-b-rse-mnxhl4aekwsmstyejkba3n.streamlit.app/

`app.py` bindet die Twitch-Anmeldung ein und zeigt die originale dunkle Dropdex-Weboberfläche über `dropdex_streamlit_ui.py` an. `dropdex_tausch_matcher_app.py` importiert denselben Einstiegspunkt. Die API-Aufrufe der Oberfläche werden serverseitig verarbeitet.

## Originaloberfläche und Bereiche

Die Online-Oberfläche übernimmt die Navigation und die Ansichten aus dem Kartenarchiv, unter anderem:

- Kartenarchiv: Suche, Kartenbilder, Seltenheiten und Deck-Zuordnungen
- Decks und Streamer, neue Karten
- Alle User, User-Finder und Sammlungs-Scraper
- Profil-Sammlungen mit vorhandenen, fehlenden und doppelten Karten
- Tausch-Finder, Gruppenvergleiche und Tauschketten
- Wunschlisten, Marktplatz, Angebote und Tauschpläne
- Watchlist, Sammlungsverlauf, Nachfrage-Radar und Alarme
- Admin: Nutzerverwaltung, Scraper-Steuerung, Datenprüfung, Monitoring und Backups
- Support und Diagnose

## Dauerhafte Cloud-Daten

Die Community- und Katalogdaten werden in Firestore gespeichert. Das gilt für Karten, Decks, öffentliche Profile, Sammlungen, Wunschlisten, Angebote, Tauschpläne, Verlauf, Alarme, Supporttickets und Backups.

`/tmp` wird nur für temporäre Laufzeitdaten wie den lokalen Suchindex und Scraper-Warteschlangen verwendet. Diese temporären Dateien sind nicht die Datenquelle und können bei einem Neustart neu erstellt werden.

## Cloud-spezifische Einschränkung

Die optionale Desktop-Browser-Bridge aus der Windows-Version greift auf `127.0.0.1` des lokalen Rechners zu. Ein Streamlit-Cloud-Server kann diesen lokalen Port des Nutzers nicht erreichen. Diese Loopback-Erweiterung wird daher in der Cloud-Oberfläche nicht verwendet. Stattdessen werden die öffentlichen Dropdex-Seiten über die Cloud-Scraper verarbeitet. Die Cloud-App kann keine private lokale Browser-Sitzung des Nutzers übernehmen.

## Streamlit-Cloud-Secrets

Zugangsdaten gehören **nicht** in GitHub. Sie werden im Streamlit-Cloud-Dashboard unter **App settings → Secrets** hinterlegt.

Beispiel für Twitch:

```toml
TWITCH_CLIENT_ID = "DEINE_TWITCH_CLIENT_ID"
TWITCH_CLIENT_SECRET = "DEIN_TWITCH_CLIENT_SECRET"
TWITCH_REDIRECT_URI = "https://dropdex-tausch-b-rse-mnxhl4aekwsmstyejkba3n.streamlit.app"
```

Der Firebase-Service-Account kann wie bisher als `firebase_json` (vollständiges JSON als String) oder als `[firebase]`-Block in den Secrets hinterlegt werden. Eine nicht geheime Strukturvorlage liegt unter `.streamlit/secrets.toml.example`.

**Twitch Developer Console:** Die OAuth Redirect URL muss exakt mit `TWITCH_REDIRECT_URI` übereinstimmen. Verwende die Streamlit-Adresse ohne zusätzlichen Pfad.

## Lokaler Entwicklungstest

```powershell
py -m pip install -r requirements.txt
py -m streamlit run app.py
```

Die Anwendung benötigt keine Windows-Desktop-Oberfläche und startet keinen separaten HTTP-Server. Dauerhafte Cloud-Daten benötigen die vorhandenen Twitch- und Firebase-Secrets.
