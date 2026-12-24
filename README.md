# Dropdex Tauschbörse

Live Trade-Finder für Dropdex-Sammler.  
**Web-App (GitHub Pages) + Discord-Bot** – beide laden bei jedem Vergleich die aktuellen JSON-Daten frisch (kein Cache).

## Live-Links

- **Web-App:** https://freeschok01.github.io/Dropdex-Tausch-B-rse/
- **Repo:** https://github.com/FreeSchok01/Dropdex-Tausch-B-rse

## Struktur

```
├── index.html                 # Web-Tauschbörse
├── data/
│   ├── cards.json             # Alle Karten
│   └── users/
│       ├── freeschok.json
│       └── ninjazocker.json
├── bot/
│   └── trade_bot.py           # Discord Slash-Command /trade
└── .github/workflows/
    └── deploy.yml
```

## Schnellstart

1. GitHub Pages aktivieren: **Settings → Pages → Branch `main` → `/ (root)`**
2. In `bot/trade_bot.py` den `DISCORD_TOKEN` eintragen (oder als Umgebungsvariable setzen)
3. Bot starten:
   ```bash
   pip install discord.py aiohttp
   python bot/trade_bot.py
   ```
4. In Discord: `/trade user1:freeschok user2:ninjazocker`

## Live-Daten

- Web: `fetch(..., { cache: "no-store" })` + `?t=<timestamp>`
- Bot: Cache-Control-Header + Timestamp-Query

Änderungen an den JSON-Dateien sind **sofort** sichtbar – kein erneutes Deployment nötig.

## Neuen User hinzufügen

Einfach `data/users/<slug>.json` anlegen (Format siehe Beispiele).  
Danach erscheinen sie sofort in Web und Bot.
