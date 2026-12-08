# Jaw Crusher AI: Offline + Online Architecture Plan

**Product:** Jaw Crusher AI (feeder speed control + live monitoring)
**Owner:** Nithil Innovations
**Status:** Design agreed in discussion, not yet built
**Last updated:** 8 Dec 2026

---

## Contents

1. [Goal in one line](#1-goal-in-one-line)
2. [What we have today](#2-what-we-have-today)
3. [Target architecture](#3-target-architecture)
4. [How data moves: online, offline, reconnect](#4-how-data-moves-online-offline-reconnect)
5. [Connectivity options A to D](#5-connectivity-options-a-to-d)
6. [Smart add-ons](#6-smart-add-ons)
7. [Three layers of data safety](#7-three-layers-of-data-safety)
8. [Manual override: safe by design](#8-manual-override-safe-by-design)
9. [Hardware: fit and forget](#9-hardware-fit-and-forget)
10. [Software reliability on site](#10-software-reliability-on-site)
11. [Security](#11-security)
12. [Twice-a-year maintenance checklist](#12-twice-a-year-maintenance-checklist)
13. [Roadmap](#13-roadmap)
14. [Open items](#14-open-items)

---

## 1. Goal in one line

> The crusher must **run safely with zero internet**, and the owner must be able to **watch it live from a phone** whenever the site has any connection, with **no data lost** in between.

Three rules follow from this goal:

| Rule | Meaning |
|---|---|
| **Site device is the master** | AI, VFD control and data storage all run on the site device. Cloud is never in the control loop. |
| **Cloud is a mirror** | Supabase receives a copy of data for remote viewing and long-term history. If it is down, nothing on site changes. |
| **Phone never controls blindly** | The app can only do one thing to the drive: a short, PIN-protected manual speed for the EMPTY state. No start/stop from the app. |

---

## 2. What we have today

The code in this repository (imported in PR #1) already does most of the on-site work.

```mermaid
flowchart LR
    CAM["IP camera<br/>(RTSP)"] --> AI["YOLOv8s-cls<br/>empty / partial / full"]
    AI --> LOGIC["crusher_logic.py<br/>state machine + timers"]
    LOGIC --> VFD["vfd_controller.py<br/>Modbus RTU / RS485"]
    VFD --> DRIVE["ABB ACS580 VFD<br/>30 / 37 / 43 Hz"]
    LOGIC --> DB[("SQLite<br/>database.py")]
    LOGIC --> API["main.py<br/>FastAPI REST + WebSocket"]
    API --> PWA["PWA<br/>(static/)"]
    API --> APK["Flutter app<br/>(crusher_monitor_app/)"]
```

| Part | File(s) | Status |
|---|---|---|
| Camera capture + AI | `camera.py` | Working, needs `weights/best.pt` (not in repo) |
| State machine (stone stuck, no feed) | `crusher_logic.py` | Working, tested |
| VFD over Modbus RS485 | `vfd_controller.py` | Working, tested |
| Local database | `database.py` (SQLite WAL) | Working, tested |
| API + live WebSocket | `main.py` | Working, **control endpoints have no auth** |
| Web app (PWA) | `static/` | Working on LAN; Vercel copy cannot reach the device |
| Android app | `crusher_monitor_app/` | Code only; `android/` folder missing |

**Gaps this plan closes**

- No way to see the site from outside the plant network.
- The Vercel PWA (HTTPS) cannot talk to the device (HTTP on LAN).
- VFD control endpoints are open to anyone on the WiFi.
- Manual speed from the app is overwritten by the AI within 1 second.
- If the camera freezes, the drive silently holds its last speed.

---

## 3. Target architecture

```mermaid
flowchart TB
    subgraph SITE["Crusher site (works with zero internet)"]
        direction TB
        CAM["IP camera"] --> EDGE
        subgraph EDGE["Site device (fanless mini PC)"]
            AI["AI + crusher logic"]
            SQL[("SQLite<br/>main storage")]
            OUTBOX[("Outbox queue<br/>unsent data")]
            API["Local API + WebSocket<br/>+ PWA files"]
            SYNC["Sync agent"]
            AI --> SQL
            AI --> OUTBOX
            SQL --> API
            OUTBOX --> SYNC
        end
        AI -- "Modbus RS485" --> VFD["VFD"]
        WIFI["Site WiFi / device hotspot"] --- API
        PHONE_L["Phone on site<br/>(no internet needed)"] --- WIFI
        GSM["4G router / SIM<br/>(optional)"] --- SYNC
        SMS["GSM module<br/>(SMS alerts)"] --- AI
    end

    subgraph CLOUD["Cloud (when internet is available)"]
        SB[("Supabase<br/>Postgres + Realtime")]
        VERCEL["PWA on Vercel"]
    end

    SYNC -- "push when online" --> SB
    SB -- "Realtime" --> VERCEL
    VERCEL --> PHONE_R["Owner's phone<br/>(mobile data, anywhere)"]
    PHONE_R -. "IndexedDB backup" .- PHONE_R
    SMS -. "SMS" .-> PHONE_R
```

**In plain words**

- On site, everything happens inside the device. The phone can join the device's WiFi and see live data with no internet at all.
- When a SIM or site WiFi gives internet, the sync agent copies data to Supabase.
- The owner opens the same PWA from anywhere; it reads from Supabase in real time.
- Each phone keeps its own backup copy in IndexedDB.
- If there is no data network but there is SMS signal, critical alerts still reach the owner by SMS.

---

## 4. How data moves: online, offline, reconnect

### 4.1 Normal day, internet available

```mermaid
sequenceDiagram
    participant AI as AI + logic (site)
    participant DB as SQLite + Outbox
    participant SY as Sync agent
    participant SB as Supabase
    participant PH as Phone (PWA)

    loop every frame (~10 fps)
        AI->>DB: save state, VFD speed, alerts
    end
    loop every 2-3 s (adaptive)
        SY->>DB: read unsent rows
        SY->>SB: upsert live_status + insert history
        SB-->>SY: OK
        SY->>DB: mark rows as sent
        SB-->>PH: Realtime update
        PH->>PH: save to IndexedDB
    end
```

### 4.2 Internet goes down

```mermaid
sequenceDiagram
    participant AI as AI + logic (site)
    participant DB as SQLite + Outbox
    participant SY as Sync agent
    participant SB as Supabase
    participant PH as Phone (PWA)

    AI->>DB: keeps saving (no change on site)
    SY-xSB: push fails
    SY->>SY: back off: 5s, 10s, 30s, 60s...
    Note over DB: Outbox grows, nothing is lost
    SB--xPH: no new updates
    PH->>PH: show "Site offline, last update 12 min ago"<br/>(from IndexedDB)
```

### 4.3 Internet comes back

```mermaid
sequenceDiagram
    participant DB as SQLite + Outbox
    participant SY as Sync agent
    participant SB as Supabase
    participant PH as Phone (PWA)

    SY->>SB: push latest live_status first
    SB-->>PH: live view resumes immediately
    loop batches of 500 rows, oldest first
        SY->>SB: insert history batch
        SY->>DB: mark batch as sent
    end
    Note over SB,PH: Charts fill in the gap automatically
```

**Design choices behind these flows**

- **Live first, history after.** On reconnect the owner sees the current state at once; the backlog uploads in the background.
- **Idempotent upload.** Every row has a unique id (`site_id + timestamp + seq`), so re-sending after a timeout never creates duplicates.
- **Outbox size limit.** If a site is offline for weeks, the outbox keeps detailed rows for 7 days and minute summaries beyond that, so the disk never fills.

---

## 5. Connectivity options A to D

We compared four ways to reach the site from outside. They are not exclusive; the recommendation combines them.

### Option A: Supabase relay (main path)

```mermaid
flowchart LR
    D["Site device"] -- "HTTPS push" --> S[("Supabase")]
    S -- "Realtime" --> P["PWA anywhere"]
```

- Device only makes **outgoing** connections, so it works behind any 4G SIM or router (no port forwarding).
- One cloud dashboard can show **many sites** together.
- History is stored long-term in Postgres.
- Limit: no remote view if the cloud or the site's internet is down (local view still works).

### Option B: Direct tunnel (Cloudflare Tunnel or Tailscale)

```mermaid
flowchart LR
    P["Engineer laptop/phone"] -- "secure tunnel" --> D["Site device<br/>full local UI + camera"]
```

- Opens the device's own web UI from anywhere, including **live camera video**.
- Best for **your support team**: remote debugging, log checks, updates.
- Limit: if the site is offline, nothing is visible, not even history. Not for customers.

### Option C: MQTT broker (future scale-up)

```mermaid
flowchart LR
    D["Site device"] -- "publish (tiny messages)" --> B["MQTT broker"]
    B -- "subscribe" --> P["PWA / dashboards"]
    B -. "Last Will: site offline" .-> P
```

- Industrial standard for weak links; messages are a few bytes, works on 2G/edge 4G.
- **Last Will** message tells every viewer "site offline" the moment the device drops.
- Limit: one more service to run; history still needs a database (Supabase).

### Option D: SMS alerts (safety net)

```mermaid
flowchart LR
    D["Site device"] -- "AT commands" --> G["GSM module"]
    G -- "SMS" --> O["Owner / operator"]
```

- Works where there is **voice/SMS signal but no usable data**.
- Only for critical events: stone stuck, no feed for long time, VFD fault, camera down, device restarted.
- Rate-limited (for example max 1 SMS per alert type per 15 minutes) so phones are not flooded.

### Comparison

| | A: Supabase | B: Tunnel | C: MQTT | D: SMS |
|---|---|---|---|---|
| Live remote view | Yes | Yes (incl. video) | Yes | No (alerts only) |
| History when site was offline | Yes (after sync) | No | Needs DB | No |
| Works on weak signal | OK | Poor | Very good | Best |
| Multi-site dashboard | Yes | No | Yes | No |
| Setup effort | Medium | Low | Medium-high | Low-medium |
| Who uses it | Customers + owner | Your support team | Large fleets | Owner + operator |

### Recommendation

1. **A** first, as the main product path.
2. **D** next, essential for sites with poor network.
3. **B** for internal remote support only.
4. **C** when the number of sites grows (around 10 or more), replacing A's live channel while Supabase keeps the history.

---

## 6. Smart add-ons

### 6.1 Adaptive sending speed

The sync agent watches how its uploads are going and changes speed by itself.

```mermaid
stateDiagram-v2
    [*] --> Good
    Good: Good signal<br/>live every 2 s
    Weak: Weak signal<br/>summary every 30 s
    Offline: No signal<br/>queue only
    Good --> Weak: 3 slow/failed pushes
    Weak --> Good: 5 fast pushes
    Weak --> Offline: 3 failed pushes
    Offline --> Weak: 1 successful push
```

Also: send **only when something changes**, plus a heartbeat every 10 to 15 seconds. This cuts mobile data a lot.

*Rough data estimate (to verify on site):* live updates every 2 seconds come to about 0.5 to 1.5 GB per month; change-only sending with a heartbeat is far less. A basic data SIM plan should be enough.

### 6.2 Local-first app

The same PWA decides by itself where to read from.

```mermaid
flowchart TD
    O["App opens"] --> L{"Can reach site device<br/>on local WiFi?"}
    L -- Yes --> LV["Live from device<br/>(fastest, no internet)"]
    L -- No --> C{"Internet available?"}
    C -- Yes --> CV["Live from Supabase"]
    C -- No --> IV["Show IndexedDB backup<br/>+ 'offline' banner"]
```

### 6.3 Camera snapshots, not video

Full video over 4G is expensive. Instead, the device uploads **one snapshot photo when an alert fires** (stone stuck, no feed). The owner sees what happened without streaming.

### 6.4 Heartbeat and "last seen"

- Device sends a heartbeat every 10 to 15 seconds.
- App always shows **"Last seen: 8 s ago"** in the header.
- If no heartbeat for **5 minutes**, the app and SMS both raise **"Site offline"**.

---

## 7. Three layers of data safety

```mermaid
flowchart LR
    subgraph L1["Layer 1: Site device"]
        S1[("SQLite<br/>main storage")]
    end
    subgraph L2["Layer 2: Cloud"]
        S2[("Supabase<br/>remote + long-term")]
    end
    subgraph L3["Layer 3: Phone"]
        S3[("IndexedDB<br/>backup + offline view")]
    end
    S1 -- "sync when online" --> S2
    S2 -- "Realtime" --> S3
    S3 -. "re-upload missing rows<br/>(extra safety)" .-> S2
```

| Layer | Where | Keeps | Purpose |
|---|---|---|---|
| 1. SQLite | Site device SSD | Full detail, configurable retention (default 90 days) | **Source of truth.** Works with zero internet. |
| 2. Supabase | Cloud | Full history, long-term | Remote view, multi-site reports, backup if device dies |
| 3. IndexedDB | Each phone's browser | Last 30 days (setting) | Offline viewing, personal backup, export |

### IndexedDB backup details

- Everything the PWA receives (live status, alerts, shift summaries) is saved in IndexedDB.
- Old rows beyond the retention window are deleted automatically so the phone never fills up.
- **"Backup download"** button exports IndexedDB data as Excel/CSV.
- The app asks the browser for **persistent storage** (`navigator.storage.persist()`), which stops the browser from clearing it when space is low.
- **Caution:** browsers can still clear site data (for example iPhone Safari after about 7 days without opening the app, or when the user clears browser data). IndexedDB is a **backup**, never the main store.

---

## 8. Manual override: safe by design

The only control the app gets is a short manual speed when the feeder is EMPTY.

```mermaid
stateDiagram-v2
    [*] --> Auto
    Auto: AUTO<br/>AI sets 30 / 37 / 43 Hz
    Manual: MANUAL (EMPTY only)<br/>operator sets 40-50 Hz
    Auto --> Manual: AI says EMPTY<br/>+ correct PIN<br/>+ server login
    Manual --> Auto: timer ends (e.g. 5 min)
    Manual --> Auto: AI says PARTIAL or FULL
    Manual --> Auto: operator taps "Back to AI"
    Manual --> Auto: camera / AI stops
```

Rules enforced **on the device**, not just in the app:

- Manual is accepted only while the AI state is EMPTY.
- Speed is clamped to the configured manual range (default 40 to 50 Hz).
- Override expires automatically; the AI takes back control.
- No start, stop or fault-reset from the app.
- Every override is written to the audit log (who, when, what Hz, how long).

**Camera failure safety.** If no new AI frame arrives for a set time (for example 30 seconds), the device moves the drive to a **safe speed** (to be agreed, likely the FULL speed of 30 Hz) and raises an alert, instead of holding the last speed silently.

---

## 9. Hardware: fit and forget

Target: install once, visit **twice a year**.

### 9.1 Computer

| Item | Recommended | Why |
|---|---|---|
| Type | **Fanless industrial mini PC** or custom fanless build | No fan to clog with dust |
| CPU | Intel N100 / N97 / N150 (or i3 T-series in a custom build) | 6 to 10 W, cool, enough for YOLOv8s-cls at 10 fps |
| RAM | 8 GB | Comfortable headroom |
| Storage | 128 to 256 GB SSD (industrial grade preferred) | No SD-card corruption on power cuts |
| Serial | **Built-in COM / RS485** (or RS485 card on the motherboard header) | USB adapters work loose with vibration |
| Network | 2x LAN + WiFi (+ optional 4G slot) | Camera LAN, site LAN, hotspot, SIM |
| Power input | 12 to 24 V DC wide range | Survives voltage swings |
| Temperature | -10 to 60 °C rated | Hot EB-room conditions |
| BIOS | "Power on after AC loss" ON, hardware watchdog ON | Restarts by itself |

**Not recommended:** used i5 7th-gen office mini PCs. They are fast enough, but have fans, office temperature ratings, no COM port and ageing parts.

*Prices vary a lot by seller; a fanless N100 industrial box was roughly ₹18k to ₹30k at the time of writing. Check current quotes.*

### 9.2 Around the computer

```mermaid
flowchart LR
    MAINS["Mains supply"] --> SPD["Surge protector"] --> UPS["Small DC UPS"]
    UPS --> PC["Fanless PC"]
    UPS --> RTR["4G router"]
    PC --- BOX["IP54 enclosure<br/>+ filtered vent"]
    PC -- "RS485 twisted pair" --> VFD["VFD terminal"]
    PC -- "LAN" --> CAM["IP camera<br/>+ hood / air-purge housing"]
```

- **Enclosure:** IP54 or better, with a filtered vent (filter cleaned twice a year).
- **UPS:** small DC UPS; at 10 W the PC runs a long time on battery.
- **Camera:** dust on the lens is the biggest real-world risk for the AI. Use a sun/dust hood, ideally an air-purge housing.
- **RS485:** shielded twisted pair, proper termination, tight terminals.

---

## 10. Software reliability on site

| Risk | Protection |
|---|---|
| Program crashes | systemd service with automatic restart |
| Whole PC hangs | Hardware watchdog reboots it |
| Power cut during write | SQLite WAL mode + ext4 journaling; optional read-only system partition |
| Disk fills up | Log rotation, data retention limits, outbox summarising |
| Camera stream freezes | Watchdog restarts camera thread; drive goes to safe speed |
| Bad update | Versioned releases; one-command rollback |
| Clock drift (wrong timestamps) | NTP when online; RTC battery on the PC |

Boot sequence target: **power on → app running and controlling within about 60 seconds**, with no keyboard, screen or login needed.

---

## 11. Security

- **Login on the device API**, not just in the app. All control endpoints require a valid session/token.
- **PIN for manual override**, checked on the device, with lockout after repeated wrong attempts.
- **Restrict CORS** to the PWA's own origins instead of `*`.
- **Supabase Row Level Security:** each customer sees only their own sites.
- **Device keys:** each site device has its own key for pushing to Supabase; revocable if a device is lost.
- **Secrets stay in `.env`** on the device; never committed to Git.
- **Tunnel (Option B)** restricted to your support team accounts.

---

## 12. Twice-a-year maintenance checklist

| # | Task | Time |
|---|---|---|
| 1 | Clean enclosure filter and check for dust inside the box | 10 min |
| 2 | **Clean camera lens and hood**; check camera angle has not shifted | 10 min |
| 3 | Check RS485 and power terminals are tight | 5 min |
| 4 | Check UPS battery health | 5 min |
| 5 | Check app: last seen, sync status, disk space (one screen) | 5 min |
| 6 | Install pending software update, confirm it runs | 10 min |

A "Health" page in the app will show items 4 to 6 so most checks can be done remotely before the visit.

---

## 13. Roadmap

```mermaid
flowchart LR
    P0["Phase 0<br/>Baseline<br/>(PR #1)"] --> P1["Phase 1<br/>Safety + auth"]
    P1 --> P2["Phase 2<br/>Supabase sync<br/>+ live PWA"]
    P2 --> P3["Phase 3<br/>IndexedDB backup<br/>+ local-first app"]
    P3 --> P4["Phase 4<br/>SMS alerts<br/>+ heartbeat"]
    P4 --> P5["Phase 5<br/>Mini PC installer<br/>+ reliability"]
    P5 --> P6["Phase 6<br/>Flutter APK<br/>+ Play Store"]
```

| Phase | What gets built | Done when |
|---|---|---|
| 0 | Code imported into this repo, CI green | PR #1 merged |
| 1 | API login on device, PIN-checked EMPTY-only manual override with timeout, camera-freeze safe speed, CORS fix | Tested on the test rig with the VFD |
| 2 | Outbox + sync agent, Supabase tables + RLS, PWA reads Realtime | Owner sees live data on mobile data |
| 3 | IndexedDB store + retention + export, local-first switching, offline banner | App usable with phone offline |
| 4 | GSM SMS alerts, heartbeat, "site offline" alert, alert snapshots | SMS received on test |
| 5 | Ubuntu installer for mini PC, systemd, watchdog, log rotation, update/rollback | Power-cut test passes 10/10 |
| 6 | Flutter `android/` setup, same features as PWA, Play Store listing | App live on Play Store |
| Later | Option B tunnel for support; Option C MQTT when fleet grows | As needed |

Every phase lands as a pull request. Nothing changes on a running machine until it is reviewed and tested on site.

---

## 14. Open items

| Item | Needed from | Why |
|---|---|---|
| `weights/best.pt` model file | Nithil Innovations | AI cannot run without it |
| `pip freeze` output from the current Pi | Nithil Innovations | Pin exact library versions |
| VFD nameplate photo | Nithil Innovations | Confirm drive model and register map |
| Safe speed on camera failure (30 Hz?) | Nithil Innovations | Phase 1 |
| Manual override timeout (5 min?) and range (40 to 50 Hz?) | Nithil Innovations | Phase 1 |
| Supabase project (new or existing) | Nithil Innovations | Phase 2 |
| GSM module / 4G router choice | Joint decision | Phase 4 |
| Final PC model (bought or custom build) | Joint decision | Phase 5 |
