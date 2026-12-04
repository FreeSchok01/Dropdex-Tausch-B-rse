# Dropdex – Online-Tauschbörse

Dropdex läuft als **Streamlit-Webanwendung**. Die beiden Einstiegspfade `app.py` und `dropdex_tausch_matcher_app.py` starten dieselbe Online-Anwendung, damit die bestehende Streamlit-Cloud-Konfiguration mit beiden Dateinamen funktioniert.

## Online-Betrieb

Die Streamlit Community Cloud verwendet dieses GitHub-Repository als Quelle. `app.py` ist nur der Start-Launcher; die eigentliche Online-Anwendung liegt in `dropdex_tausch_matcher_app.py`. Änderungen an den Dateien und an `requirements.txt` werden von Streamlit erkannt; bei geänderten Abhängigkeiten wird die App neu gebaut.

**Streamlit-Adresse:**

`https://dropdex-tausch-b-rse-mnxhl4aekwsmstyejkba3n.streamlit.app/`

## Enthaltene Funktionen

- Twitch-Anmeldung und dauerhafte Sitzung
- Bestehende Firestore-Konten, Rollen und Freigaben
- Admin- und Supporter-Bereiche mit getrennter Rechteverwaltung
- Eigenes Dropdex-Profil und Sammlungsfortschritt
- Karten-/Deck-Parser für Dropdex-Profile
- Globaler öffentlicher Kartenkatalog mit Kartenbildern, Namenssuche und Filtern nach fehlenden Karten / eigenem Bestand / Dubletten
- Firestore-Speicherung der Katalogkarten, damit der Bestand Server-Neustarts übersteht
- Fehlende Karten, Duplikate und 1:1-Tauschvergleich
- Öffentliche Wunschlisten und Angebotsboard
- Chat zwischen registrierten Nutzern
- Benachrichtigungen und automatische Tauschbeobachtung
- Bestenliste und Profilverwaltung

## Streamlit-Cloud-Secrets

Zugangsdaten gehören **nicht** in GitHub. Sie werden im Streamlit-Cloud-Dashboard unter **App settings → Secrets** hinterlegt.

Beispiel für Twitch:

```toml
TWITCH_CLIENT_ID = "DEINE_TWITCH_CLIENT_ID"
TWITCH_CLIENT_SECRET = "DEIN_TWITCH_CLIENT_SECRET"
TWITCH_REDIRECT_URI = "https://dropdex-tausch-b-rse-mnxhl4aekwsmstyejkba3n.streamlit.app"
```

Der Firebase-Service-Account kann wie bisher als `firebase_json` (vollständiges JSON als String) oder als `[firebase]`-Block in den Secrets hinterlegt werden. Eine nicht geheime Strukturvorlage liegt unter `.streamlit/secrets.toml.example`.

**Twitch Developer Console:** Die OAuth Redirect URL muss exakt mit dem Wert von `TWITCH_REDIRECT_URI` übereinstimmen. Verwende die Streamlit-Adresse ohne zusätzlichen Pfad.

## Lokaler Test

```powershell
py -m pip install -r requirements.txt
py -m streamlit run app.py
```

Die Anwendung benötigt keine Windows-Desktop-Oberfläche und startet keinen separaten lokalen Webserver. Konten, Wunschlisten, Angebote, Chat und Benachrichtigungen werden über Firestore geteilt, sodass angemeldete Nutzer dieselben Online-Daten sehen.
