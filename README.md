# Dropdex – Tauschbörse

## Starten

Die Streamlit-Anwendung startet über **app.py**:

```bash
pip install -r requirements.txt
streamlit run app.py
```

Der frühere Startdateiname `dropdex_tausch_matcher_app.py` bleibt als Weiterleitung erhalten, damit bereits bestehende Streamlit-Deployments mit diesem Dateipfad weiter starten können.

## Streamlit-Cloud-Secrets

Unter **App settings → Secrets** müssen die folgenden Werte als oberste Schlüssel eingetragen werden:

```toml
TWITCH_CLIENT_ID = "DEINE_TWITCH_CLIENT_ID"
TWITCH_CLIENT_SECRET = "DEIN_TWITCH_CLIENT_SECRET"
TWITCH_REDIRECT_URI = "https://DEINE-APP.streamlit.app"
```

Die Redirect-URL muss exakt mit der OAuth-Redirect-URL in der Twitch Developer Console übereinstimmen.

Für Firestore kann der Service Account als `[firebase]`-Block hinterlegt werden:

```toml
[firebase]
type = "service_account"
project_id = "DEIN_FIREBASE_PROJEKT"
private_key_id = "..."
private_key = """-----BEGIN PRIVATE KEY-----
...
-----END PRIVATE KEY-----"""
client_email = "..."
client_id = "..."
token_uri = "https://oauth2.googleapis.com/token"
```

Alternativ kann der vollständige Service-Account-JSON-Inhalt als `firebase_json`-Secret gespeichert werden. Zugangsdaten gehören niemals in GitHub.

## Login, Rollen und Freigabe

- Anmeldung erfolgt über Twitch OAuth.
- Benutzerkonten, Freigaben, Rollen und Login-Sitzungen bleiben in der bestehenden Firestore-Datenbank gespeichert.
- Neue Konten sind zunächst nicht freigegeben und sehen bis zur Entscheidung nur den Wartehinweis.
- Admins können Benutzer verwalten, Admin-/Supporter-Rollen vergeben, freigeben, sperren, entsperren und Freigaben gesammelt entziehen.
- Supporter können normale Benutzer freigeben und moderieren. Sie können keine Admin- oder Supporter-Rechte vergeben und keine Benutzer auf ihrem Rang oder darüber moderieren.
- Gesperrte Konten erhalten keinen Zugang zur Tauschbörse.
- Der Wartungsmodus bleibt erhalten; Admins können währenddessen weiterarbeiten.

## Wichtiger Hinweis zur Datenübernahme

Die neue `app.py` verwendet dieselben Firestore-Module und dieselbe Datenstruktur wie der bisherige Stand. Es wird keine neue Benutzer-Datenbank angelegt. Bestehende Konten und Freigaben bleiben dadurch in derselben Datenquelle erhalten.
