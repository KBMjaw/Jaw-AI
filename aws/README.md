# Jaw Crusher AI: AWS cloud sync

Same design as the **Offline Stock Sync Implementation Guide**, applied to the crusher:

```
Pi / mini PC: crusher backend -> crusher_data.db (SQLite, works with zero internet)
                                    |
                    sync_agent.py -> sync_tracking.db (PENDING / SYNCED)
                                    |  internet available
              HTTPS POST /sync -> API Gateway -> Lambda (CrusherSync) -> DynamoDB (CrusherData)
Phone / admin: HTTPS GET /live, /records, /sites -> API Gateway -> Lambda -> DynamoDB
```

The cloud is only a **mirror**. There are no control routes: the VFD can only be changed on site.

## What is different from the stock guide

| Stock guide | Crusher | Why |
|---|---|---|
| Table key `id` only, `GET /records` scans everything | Key `pk` + `sk` (site + table, time + row id), `GET /records` queries | VFD logs come every 5 s (about 500k rows/month). A scan would get slow and costly. |
| `dynamodb:PutItem`, `Scan` | `PutItem`, `BatchWriteItem`, `GetItem`, `Query` | Batch upload, no scans |
| One `stock` table | Five crusher tables + live status + site list | Matches `database.py` |
| `status` column in the app's own DB | Separate `sync_tracking.db` (guide step 24) | The crusher database is never modified |

Stable ids `<SITE>-<table>-<row id>` (for example `KBM-1-vfd_logs-1234`) mean a re-sent row overwrites itself: no duplicates.

## API

| Route | Token | Use |
|---|---|---|
| `POST /sync` | WRITE | Site device: `{"site": "KBM-1", "live": {...}, "records": [max 100]}`. Returns the acknowledged `ids`. |
| `GET /sites` | READ | All sites with `last_seen` and `online` (seen in the last 5 minutes) |
| `GET /live?site=KBM-1` | READ | Latest dashboard status (same shape as the device's `/api/v1/live`) plus `docs`: `analytics_today` (runtime, downtime, feeder state time, OEE, VFD avg/max), `config` (VFD settings) and `camera` (camera status), refreshed every 60 s |
| `GET /records?site=KBM-1&kind=vfd_logs&since=2026-12-10T00:00&limit=500` | READ | History, oldest first (`order=desc` for newest first). Use `next` from the response for the next page. |

`kind` is one of `alerts`, `vfd_logs`, `oee_history`, `shift_reports`, `audit_log`, `jaw_states`.

## What the app screens get from the cloud

| Screen | Data | Source in AWS |
|---|---|---|
| Dashboard | Crusher status, AI state + confidence, VFD command/output, mode | `GET /live` → `live` |
| Dashboard / Analytics "Today" | Runtime, downtime, feeder state time, OEE, alerts count | `GET /live` → `docs.analytics_today` |
| Machine Control | Drive output trend | `GET /records?kind=vfd_logs` |
| Alerts | All alerts, including resolved | `GET /records?kind=alerts` |
| Analytics & Reports | Shift reports, OEE history | `GET /records?kind=shift_reports` / `oee_history` |
| Audit Log | Who changed what, when, from which IP | `GET /records?kind=audit_log` |
| Live Camera | Camera status | `GET /live` → `docs.camera` |

Not in the cloud yet: camera snapshot images (need S3, planned as one photo per alert) and live video (stays on the site network or a support tunnel).

## Setup, step by step (AWS console)

**1. Account and region.** Sign in, turn on MFA, use an IAM user (not root). Pick **Asia Pacific (Sydney) ap-southeast-2**, the same as the stock prototype. (Mumbai `ap-south-1` is closer to Tamil Nadu if you want lower delay; everything below works the same there.)

**2. Make the two tokens** (PowerShell, same as the guide). Keep the file private.

```powershell
python -c "import secrets; from pathlib import Path; p=Path.home() / 'AWS_TOKENS_CRUSHER.txt'; p.write_text('WRITE_TOKEN='+secrets.token_hex(32)+'\nREAD_TOKEN='+secrets.token_hex(32))"
notepad "$HOME\AWS_TOKENS_CRUSHER.txt"
```

Use **new** tokens, not the stock app's tokens.

**3. Create everything in one go with CloudFormation.**
CloudFormation > Create stack > With new resources > Upload a template file > `aws/template.yaml`.
Stack name `crusher-sync`. Fill `WriteToken`, `ReadToken`, and (recommended) `BudgetEmail` for a cost alert.
Tick "I acknowledge that AWS CloudFormation might create IAM resources with custom names" > Submit. Wait for `CREATE_COMPLETE`.

This creates: DynamoDB table `CrusherData` (on-demand, point-in-time backup on, kept even if the stack is deleted), IAM role with only the 4 permissions above, Lambda `CrusherSync` (Python 3.12, 128 MB, 30 s), HTTP API `CrusherSyncAPI` with the 4 routes, CORS, throttling (10 req/s), 30-day logs, and an optional monthly budget alert.

**4. Put the code in the Lambda.** Lambda > `CrusherSync` > Code > open `lambda_function.py`, replace everything with [`aws/lambda_function.py`](lambda_function.py) > **Deploy**.
(With the AWS CLI instead: `bash aws/deploy.sh` does steps 3 and 4.)

**5. Copy the API URL.** CloudFormation > `crusher-sync` > Outputs > `ApiUrl`.

**6. Test (PowerShell).** No token must give 401, READ token must give 200:

```powershell
$url = "YOUR_API_URL"
Invoke-RestMethod "$url/sites"            # expect 401
$token = Read-Host "Enter READ_TOKEN" -AsSecureString
$plain = [System.Net.NetworkCredential]::new('', $token).Password
Invoke-RestMethod "$url/sites" -Headers @{Authorization = "Bearer $plain"} | ConvertTo-Json -Depth 10
Remove-Variable plain, token
```

**7. Site device (Pi).** In `~/kannan_backend/.env` add:

```
AWS_API_URL=YOUR_API_URL
AWS_WRITE_TOKEN=YOUR_WRITE_TOKEN
SITE_ID=KBM-1
```

Then:

```bash
cd ~/kannan_backend
./venv/bin/python sync_agent.py --once      # one upload, prints pending/synced
sudo cp deploy/crusher-sync.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now crusher-sync
journalctl -u crusher-sync -f               # watch it
./venv/bin/python sync_agent.py --status    # pending / synced / online
```

Check DynamoDB > Explore items > `CrusherData`: you should see `KBM-1#vfd_logs`, `KBM-1#live` and `SITES` rows.

## Offline test (guide step 20, for this app)

1. Let it sync; `--status` shows `pending: 0`.
2. Unplug internet for 5 minutes. The crusher keeps running. `--status` shows `pending` growing and `online: false`.
3. Plug it back. Within about a minute `pending` returns to 0, live status first, backlog after.
4. Restart the Pi while offline: pending rows are still there after boot and upload later.
5. DynamoDB item count for `KBM-1#vfd_logs` equals the number of rows in the Pi's `vfd_logs` table (no duplicates).

## Cost (estimate, check the AWS pricing pages)

Per site, with the default tables (no `jaw_states`): about 1 million DynamoDB writes and about 300k API calls a month. On-demand pricing puts that at roughly **1 to 3 USD a month per site**, and Lambda stays inside the free tier. Turning on `jaw_states` (one row per second) roughly triples the writes. The budget alert from step 3 emails you at 80% of the limit.

## Security notes

- The WRITE token lives only on site devices; the READ token only in the dashboard. Neither goes into Git (`.env`, `AWS_TOKENS*.txt` are git-ignored).
- If a device is lost or a token leaks: make a new token, update the Lambda environment variable, update the other devices.
- Set `CorsOrigin` to the real dashboard URL once the mobile app is hosted.
- Shared static tokens are fine for the prototype. Before customers use it, replace the READ token with per-user login (for example Amazon Cognito), as the guide's Phase 07 says.

## Mobile app from anywhere (cloud mode)

The same web app reads from AWS when it is opened from an internet address (anything that is not the Pi / a local IP). It is **read-only**: no VFD control from the cloud.

1. Build: zip the contents of `static/` (without `tests/`, `docs/`, `README.md`, `index.html.bak`), with `index.html` at the top of the zip.
2. AWS console > **AWS Amplify** > Create new app > **Deploy without Git** > App name `crusher-monitor`, branch `main` > drag the zip > Save and deploy. Amplify gives an HTTPS link like `https://main.xxxx.amplifyapp.com`.
3. Open the link on the phone > log in (username, password, and the **READ** key as "Cloud access key") > browser menu > **Add to Home screen**.
4. Once it works, set the API's CORS allowed origin to the Amplify link instead of `*`.

The app shows the site that uploaded most recently. To fix one site, open the link once with `?site=KBM-1`.
The last data is kept on the phone, so the app still opens without signal and shows "Site offline · last update …".
