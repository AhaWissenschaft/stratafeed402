# StrataFeed402

**Deterministic Prediction-Market Execution & Structural Telemetry Engine** für Polymarket und Kalshi.

Während Standard-Oberflächen von Prediction Markets nur statische Top-of-Book-Preise anzeigen, liefert StrataFeed402 als hochperformante Python-FastAPI-Engine (< 25 ms Antwortzeit aus dem lokalen Snapshot-Cache) fünf deterministische, maschinenlesbare Struktur- und Ausführungs-Signale - **mit 0 EUR LLM-Kosten, 0 EUR bezahlten RPC-Kosten, ohne Playwright/Chromium, ohne Server-Private-Keys und ohne Halluzinationen**:

1. **Intra-Event-Zeitreihen-Monotonie (`monotonicity`)** - deterministische Preisbrüche zwischen gestaffelten Stichtagen innerhalb derselben `event_id` (`P(t_früh) > P(t_spät)` inklusive impliziter negativer Forward-Wahrscheinlichkeit), ohne fehleranfälliges Cross-Venue-Textmatching.
2. **`NegRisk`-Multi-Outcome-Strukturabweichung (`negrisk_sum`)** - reale Ask- und Bid-Summe exklusiver Outcome-Buckets gegen `1.00` inklusive Spread-Puffer.
3. **Mehrstufige VWAP-Impact-Kurve & 5-Minuten-`Depth-Drain` (`liquidity_profile`)** - exakte VWAP-Ausführungspreise, Marginal-Slippage und maximal füllbare Größe für `$500 / $2.500 / $10.000 / $50.000` direkt aus den Live-Orderbüchern plus 5-Minuten-Liquidity-Pull (`bid/ask_depth_drain_pct`); in den ersten `WARMUP_SEC` Sekunden nach Kaltstart sauber als `warming_up` markiert.
4. **Deterministischer Settlement-Trap-AST (`rule_risk`)** - regelbasierte Analyse offizieller Regeltexte auf UMA-Dispute-Marker, Zeitzonen-Fallen (`ET`/`UTC`/`EST`), mehrdeutige Quellen-Klauseln und kritische Restlaufzeit bei weitem Spread und dünner Gegenseite.
5. **Kryptografische Datenintegrität** - jeder bezahlte Response liefert eine deterministische `SHA-256`-Prüfsumme über den kanonischen JSON-Payload, `snapshot_age_sec` und Upstream-Timestamps.

---

## Quickstart (lokal, ohne Vorlauf)

```bash
cd stratafeed402
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env           # Empfaenger-Adressen eintragen
uvicorn app.main:app --reload  # http://localhost:8000
```

Selbsttest und Testsuite:

```bash
python scripts/self_test.py    # 9 End-to-End-Garantien, Exit-Code 0/1
pytest                         # 62 Unit- und Integrationstests
```

Die App ist Zero-Config-fähig: fehlen Empfaenger-Adressen, bootet sie trotzdem und alle bezahlten Endpoints antworten `503` (statt Zahlungen anzunehmen, die niemand empfangen kann).

## Deployment auf Render (Region Frankfurt)

1. Projekt auf GitHub pushen.
2. Render: **New + Web Service**, Repository wählen - `render.yaml` wird automatisch erkannt (Python, Frankfurt, Healthcheck `/health`).
3. Environment-Variablen setzen: `EVM_RECEIVER_ADDRESS` und/oder `SOLANA_RECEIVER_ADDRESS` (Zero-Custody, keine Private Keys!), optional `PAYPAL_CLIENT_ID`/`PAYPAL_CLIENT_SECRET`.
4. Deploy. Der Start-Befehl ist fix: `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` (`--workers 1` ist Pflicht: exakt ein Background-Poller, keine SQLite-Write-Kollisionen).

## Deployment auf Fly.io & SQLite-Persistenz

- `Dockerfile` und `fly.toml` sind für Fly.io vorbereitet (`min_machines_running = 0`, `auto_stop_machines = "stop"`, `--workers 1`).
- **Wichtiger Hinweis zu SQLite (`DATA_DIR=/app/data/stratafeed402.db`):** Die Datenbank speichert dauerhafte Zustände (`api_keys` inkl. `credits_remaining`, `used_payments` zur Replay-Protection, `snapshots`, `depth_history`, `webhooks`, `feed_events`). Ohne gemountetes Fly-Volume setzt `auto_stop_machines = "stop"` beim Stoppen/Neustart das ephemere Container-Dateisystem zurück, wodurch API-Keys, Restguthaben und `used_payments` verloren gehen. Für Produktivbetrieb mit Guthaben-Keys ist daher ein persistentes Volume erforderlich.

**Zahlungs-Sicherheitsgate:** API-Key-Credits, verwendete Zahlungstransaktionen und Replay-Schutz liegen in SQLite. Auf ephemerem Render-/Fly-Dateisystem können diese Daten nach Neustart/Stop verloren gehen. Deshalb ist `PERSISTENT_STORAGE_CONFIRMED=false` in beiden Deployment-Blueprints gesetzt und bezahlte Endpoints antworten fail-closed mit HTTP 503; Zahlungsrails werden auch nicht als aktiv beworben.

Für Produktion zuerst ein dauerhaftes Volume für `DATA_DIR` konfigurieren, Backup/Restore praktisch prüfen und erst danach `PERSISTENT_STORAGE_CONFIRMED=true` setzen. Ein bloß beschreibbares Verzeichnis oder ein erfolgreicher Healthcheck beweist keine Persistenz. Keine API-Key-/Credit-Verkäufe auf ephemerem Speicher freigeben.

## Endpoints

**Discovery (kostenlos):** `/.well-known/x402.json`, `/.well-known/agent.json` (A2A), `/openapi.json` (3.1 inkl. 402-Modelle), `/mcp` (Streamable-HTTP MCP: 1 kostenloses Proof-of-Work-Tool `get_public_sample_anomaly` + 3 bezahlte Forensik-Tools), `/feed.xml` (Atom + WebSub), `/sitemap.xml`.

**Öffentlich (kostenlos):**

| Endpoint | Zweck |
| --- | --- |
| `GET /v1/public/summary` | Live-Metriken (Anzahl Märkte, Top-Stärken ohne Ticker/IDs, Cache-Alter, Warmup) |
| `GET /v1/public/sample` | Rang #3 zu 100% unzensiert inkl. Markt-IDs, VWAP-Kurve, Rule-AST, SHA-256-Receipt |
| `POST /v1/public/check-url` | Ampelcheck GREEN/YELLOW/RED (strikte Hostname-Allowlist, SSRF-sicher, kein Fetch der Nutzer-URL) |
| `GET /v1/billing/status` | Pakete, Preise, aktive Zahlungsschienen |

**Bezahlt (x402 / Credits):**

| Endpoint | Preis |
| --- | --- |
| `GET /v1/anomalies/live` | 0.05 USDC / 5 Credits |
| `GET /v1/events/{event_id}/forensics` | 0.02 USDC / 2 Credits |
| `POST /v1/execution/impact` | 0.02 USDC / 2 Credits |
| `GET /v1/stream` (SSE) | 1 Credit pro Session-Start/Intervall, max. 25 Clients |

**Webhooks:** `POST/GET/DELETE /v1/webhooks` (API-Key, HMAC-SHA256-Signatur via `X-StrataFeed-Signature`, DNS-SSRF-Guard bei Registrierung und vor jedem Versand).

**UI:** `/` (Developer-Cockpit mit Live-Radar, URL-Check, 1-Klick-Wallet-Checkout), `/status` (Ops + 0.01 USDC Ignition-Check via `POST /v1/ops/ignition`), `/events/{event_id}` (Share-Seite mit OG-Metatags), `/og/{event_id}.svg` (dynamische SVG-Beweiskarte, strikt escaped).

## Zahlungen (Zero-Custody)

**Pre-Flight-Cache-Gate (FAIL-CLOSED):** Vor jeder Zahlungsprüfung wird der Snapshot-Cache geprüft. Ist er leer oder älter als `MAX_STALE_SEC` (300 s), antworten bezahlte Endpoints sofort `503` - kein Client zahlt jemals für einen Upstream-Ausfall.

**Schiene A - x402 Pay-per-Call (Maschinen & Agenten):**
- `X-PAYMENT` (v1) oder `PAYMENT-SIGNATURE` (v2): strikte Facilitator-Reihenfolge `POST {X402_FACILITATOR_URL}/verify` -> `POST {X402_FACILITATOR_URL}/settle` (settle muss `success == true` liefern), erst danach Datenauslieferung.
- `X-TX-PROOF: base:<tx_hash>` oder `solana:<signature>`: direkter On-Chain-Nachweis ohne Facilitator.
- Ohne/gültige Zahlung: `402 Payment Required` mit `PAYMENT-REQUIRED`-Header und vollem `accepts`-Array:
  - Base Mainnet (Chain `8453`), USDC `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`, Empfänger `EVM_RECEIVER_ADDRESS`
  - Solana Mainnet, SPL-USDC `EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v`, Empfänger `SOLANA_RECEIVER_ADDRESS`

**Schiene B - API-Key-Credit-Buckets:**

| Paket | Credits | Preis | Gültigkeit |
| --- | --- | --- | --- |
| `starter_500` | 500 | 2.00 USDC / 2.49 EUR | 30 Tage |
| `pro_2500` | 2500 | 8.00 USDC / 8.99 EUR | 30 Tage |

- `POST /v1/billing/crypto/provision`: verifiziert On-Chain-USDC-Zahlungen über **öffentliche RPCs ohne schwere Krypto-SDKs**:
  - Base: `eth_getTransactionReceipt` (`status == 0x1`, nicht-leerer `blockNumber`, ERC-20 `Transfer`-Log mit korrektem Topic0/Contract/Empfänger/Betrag) **plus** `eth_getBlockByNumber`-TX-Freshness (`MAX_TX_AGE_SEC`, Default 3600 s) gegen historische BaseScan-Replays.
  - Solana: `getTransaction` mit `jsonParsed` + `maxSupportedTransactionVersion: 0` (Phantom-v0-fähig), `meta.err is None`, `blockTime`-Freshness, Netto-USDC-Delta ausschließlich über `preTokenBalances` vs. `postTokenBalances` nach Owner+Mint (keine ATA-Ableitung).
  - **Atomarer Replay-Schutz:** jeder verifizierte Hash landet atomar in `used_payments (tx_ref UNIQUE)` - doppelte TX -> `409 REPLAY_BLOCKED`.
  - Key-Format `sf402_live_...`, gespeichert wird nur der SHA-256-Hash, Klartext genau einmal.
- **Atomare Abbuchung:** `UPDATE api_keys SET credits_remaining = credits_remaining - ? WHERE key_hash = ? AND credits_remaining >= ? AND expires_at > ?`
- **PayPal Orders v2 (fail-closed):** nur aktiv, wenn beide Credentials gesetzt sind; sonst `501` und im UI ausgeblendet. Serverseitige Prüfung von `COMPLETED`, EUR und exaktem Paketbetrag.

## Upstream-Härtung (Polymarket & Kalshi)

- **Top-50-Event-Cap** pro Venue nach 24h-Volumen (`MAX_EVENTS_PER_VENUE`), `httpx.AsyncClient` mit hartem Timeout 8 s, `asyncio.Semaphore(8)`, Circuit-Breaker mit exponentiellem Backoff bei 429/5xx.
- **Polymarket Batch-Orderbooks** ausschließlich über `POST https://clob.polymarket.com/books` in Chunks à 25-50 Token-IDs.
- **JSON-String-Normalisierung** (`parse_string_or_list`): Gamma liefert `clobTokenIds`/`outcomes`/`outcomePrices` teils als JSON-Strings oder doppelt gekapselt - defensiv normalisiert, defekte Felder werden übersprungen.
- **Kalshi Orderbook-Inversion:** die öffentliche API liefert nur Bids für `yes`/`no` (Cent- oder Dollar-Notation); die Engine berechnet echte Ask-Levels deterministisch: `no`-Bid `p_no` mit Menge `q` = `yes`-Ask `1.0 - p_no` mit `q`. Sowohl das Legacy-Format (`orderbook.yes/no`) als auch das aktuelle `orderbook_fp.yes_dollars/no_dollars`-Format wird verstanden.

## Tech-Stack & Persistenz

Python 3.12+, FastAPI, uvicorn, httpx, pydantic v2, pydantic-settings, Jinja2, pytest/pytest-asyncio. Persistenz über eingebautes `sqlite3` im WAL-Mode (`journal_mode=WAL; synchronous=NORMAL; busy_timeout=5000`), thread-safe über `asyncio.to_thread` mit eigenem Lock. Schreibbares `DATA_DIR` mit fail-safe Fallback auf `/tmp/stratafeed_data`.

Tabellen: `api_keys`, `used_payments` (Replay-Schutz), `snapshots` (Audit-Trail), `depth_history` (5-Minuten-Drain-Baseline, Index auf `(market_key, ts)`, Pruning > 2 h), `webhooks`, `feed_events` (Atom-Feed, `event_uid UNIQUE`).

## Projektstruktur

```text
stratafeed402/
├── pyproject.toml  ├── requirements.txt  ├── render.yaml  ├── .env.example
├── scripts/self_test.py            # End-to-End-Selbsttest (PASS/FAIL, Exit-Code)
├── app/
│   ├── main.py                    # FastAPI-App, Lifespan (DB-Init + 1 Poller), 402-Handler
│   ├── config.py                  # Settings + Capability Detection + DATA_DIR-Fallback
│   ├── db.py  ├── security.py  ├── models.py
│   ├── fetchers/polymarket.py     # Gamma + CLOB-Batch + Normalizer
│   ├── fetchers/kalshi.py         # Public Markets + Orderbook-Inversion
│   ├── engine/                    # monotonicity, negrisk, liquidity, rule_ast, worker, synthetic
│   ├── payments/                  # evm_verify, solana_verify, paypal, x402
│   ├── routers/                   # discovery, mcp, telemetry, billing, webhooks, ui
│   └── templates/                 # index.html, event.html, status.html
└── tests/                         # test_engine, test_security_and_gates, test_payments
```

## Sicherheitsgarantien

- **SSRF:** `check-url` fetcht niemals die Nutzer-URL (Hostname-Allowlist, Slug-Extraktion per Regex, lookup nur gegen lokalen Snapshot); Webhook-Ziele nur `https://`, DNS-Auflösung mit Block aller privaten/Loopback/Link-Local/Multicast/Reserved-IPs - bei Registrierung **und** vor jedem Versand (DNS-Rebinding-Schutz).
- **XSS/XML:** alle externen Strings werden in `/og/{id}.svg` und `/feed.xml` via `html.escape(..., quote=True)` escaped; HTML-Templates auto-escaped durch Jinja2.
- **Zero-Custody:** der Server hält keine Private Keys und kein Custody - USDC fließen direkt an die konfigurierten Empfänger-Adressen.
- **Rate-Limiting** auf öffentlichen Endpoints; **Replay-Schutz** über alle Zahlungsschienen hinweg.

## Umweltvariablen

Siehe `.env.example`. Pflicht für den Betrieb der Bezahl-Schiene: mindestens eine gültige Empfänger-Adresse (`EVM_RECEIVER_ADDRESS` 0x...40 Hex / `SOLANA_RECEIVER_ADDRESS` Base58). Alles andere hat produktive Defaults.

## Hinweise

- Der Poller läuft genau einmal pro Prozess (`--workers 1`), 24/7, mit Circuit-Breaker pro Venue und kurzer Wiederverwendung letzter guter Daten (max. 15 Min) bei Upstream-Ausfällen; danach greift das 503-Gate.
- Harte Anomalien (Monotonie-Delta >= 3%, Depth-Drain >= 50%, NegRisk-Abweichung >= 3%, Rule-Risk >= 70/100) landen automatisch im Atom-Feed inkl. WebSub-Publish-Ping (`hub.mode=publish`), Webhook-Dispatch und SSE-Broadcast.
- Alle Zahlen sind deterministisch aus den Live-Orderbüchern berechenbar - genau dafür existiert der unzensierte Rang-#3-Proof in `GET /v1/public/sample`.
