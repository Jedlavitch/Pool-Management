# Mar A Lavitch Pool Management

Everything it takes to run a swim club, in one small Python server and two web apps —
a desktop console for management and a phone-first PWA for the guards on deck.

No frameworks, no build step, no database. `server.py` is pure Python standard library,
the apps are single HTML files, and all state lives in one `data.json`.

```sh
python3 server.py
```

Then open **http://localhost:8765**.

| App | URL | Who it's for |
|---|---|---|
| **Home** | `/` | Everybody: links for guests and for staff, and whether the pool and bar are open |
| **Management** | `/maralavitchmanagement` | Managers — staffing, compliance, reporting |
| **Mar A Lavitch Staff** | `/maralavitchstaff` | Lifeguards on their phones (installable PWA) |
| **Bar** | `/bar-stock` | Managers, bartenders, cashiers: stock, drinks, what moved and why |
| **Drinks screen** | `/kds?station=drinks` | The tablet behind the bar |
| **Food screen** | `/kds?station=food` | The tablet in the kitchen. Food only: water and soda go to the drinks screen, or here while the bar is closed |
| **Customer bar ordering** | `/bar` | Guests on their own phones, no sign-in |
| **Chair schedule** | `/book` | Guests check availability and reserve one or more chairs |
| **Scan-to-log QR** | `/print-qr` | A printable poster guards scan to clock in |

Guards on the same Wi-Fi reach it at the address the management app displays — the server
resolves its own LAN IP and `.local` hostname so you don't have to look either one up.

## What it does

**Pool operations**
- Chemical logs with automatic pass / warn / fail grading against free-chlorine, pH, and
  combined-chlorine ranges — plus CSV export for the health department
- NFC tags: once a pool has one (Water tests → NFC tags at the pool), staff must tap it
  before each water test. A tap lasts 15 minutes and covers one test. Managers are exempt
- Multiple pools, each with its own status, address, tax rate, and deck layout
- Resources and announcements pushed from management to every staff phone

**Staffing**
- Employees, per-employee passwords, and which pools each one is staffed at
- Shift scheduling, including bulk creation, shift requests, and confirmations
- Bartenders and cashiers skip the pool questions, pool cleaning jobs and deck photo when they clock in and out
- Clock in/out with an optional photo, a live "currently on site" board, and hours summaries
- Breaks: management assigns them, staff start and end them from their own phone

**Seat scheduling**
- Guests can check chair availability by date and time and reserve several chairs together
- Every online reservation gets a QR guest pass immediately, including advance bookings. Guests receive an email confirmation when SMTP is configured; text confirmations are optional and sent only after the guest opts in.
- Staff can add chairs to a booking from the deck map; checking a guest out also closes their pass view

**Deck & point of sale**
- A drag-to-arrange deck map — loungers, cabanas, daybeds, tables, umbrellas — rendered
  identically on a manager's desktop and a guard's phone by the shared `pos-shared.js`
- Reservations and a waitlist that seat straight onto the map
- A snack-bar POS: menu management, order tickets, payment, settle, and void

**Bar**
- Stock counted in ounces, cans or bottles, with a low-stock warning
- Staff photograph the liquor cabinet at `/cabinet` and the bottles go straight into stock, up to 10 photos at a time, with one-tap undo. Needs an `ANTHROPIC_API_KEY` variable on the host
- Stock, cabinet photos and barcodes are a tab in the staff app, for managers, bartenders and cashiers. Its order screen shows what each drink uses and what is running out
- Every order gets a ready time (`waits.py`), worked out from recent orders and how many are waiting. Staff can change one order's time, or the wait for new orders, on the kitchen and bar screens. A wait set by staff lasts until the end of that day
- The staff app shows each job its own work. Pool Owner, Owner, Manager and Staffer see everything. Bartender and Cashier get Order and Stock. Lifeguard, Head Guard and Maintenance get Pool (water tests, equipment, areas to check) and the bar's stock and recipes are never sent to their phones
- Lifeguards mark each piece of pool equipment as good, has a problem or missing. Managers get a notification when something new is wrong, and change the list in Management, Service rounds
- Every item on the staff Order screen has a Sold out switch. It stays on until staff turn it off, and guests can't order the item meanwhile. Lifeguards can switch food and snacks, not bar drinks
- If the count is wrong, managers, bartenders and cashiers can tap "We have it" on a sold-out drink. Lifeguards don't see bar drinks or stock. Guests can order it again until somebody counts that bottle or taps "We're out". Who did it is in History
- Cases are received at `/receive` by barcode. New barcodes are looked up in Open Food Facts, then remembered
- Drinks say what they pour by kind ("2 oz tequila"), show as sold out when the stock can't make one, and lower the count when they sell
- Each drink lists what it uses, so every sale lowers the count by itself. Voiding an
  order puts it back only if nobody had started making it
- Guests get a pass (`/mypass`). Once staff scan it, `/pass` opens photos, menu, events and information, all set under Management > Guest experience.
- Guests can save the site as an app and turn on alerts (order ready, event starting, manager messages). See `webpush.py`.
- Guests order from `/bar`, pick up or have it brought over, and watch its progress.
  Sold-out drinks can't be ordered, and alcohol needs a 21+ confirmation and an ID check

## How it's put together

| File | Role |
|---|---|
| `server.py` | Threaded stdlib HTTP server; the whole JSON API |
| `pool-manager.html` | Management console (single file, ~70 KB) |
| `worker.html` | Staff PWA (single file) |
| `pos-shared.js` | Deck-map renderer + money/seat helpers shared by both apps |
| `sw.js`, `manifest.json` | Service worker and manifest that make the staff app installable |
| `data.json` | All state. Gitignored — it's live data, not source |
| `index.html` | The home screen at `/`. The GitHub Pages copy links to the real site |
| `app-url.js` | The address of the real site |

Seat coordinates live in a fixed 1000×700 design space and render as percentages, so one
saved layout scales to any screen without re-saving. Money is stored in whole cents
everywhere; dollars only exist for display.

## Deploying

The `Procfile` runs it as-is on Railway or anything Procfile-shaped.

| Variable | Why |
|---|---|
| `PORT` | Defaults to `8765`. Railway sets this itself. |
| `DATA_DIR` | Optional. An attached Railway volume is found automatically; set this only to use a different folder. |
| `TZ` | Optional. A public deploy runs on US Eastern time unless this says otherwise. |
| `SECRET_KEY` | Signs session cookies. Generated automatically if unset, but then it lives on the volume — set it explicitly to keep sessions alive across volume changes. |
| `ADMIN_PASSWORD` | The way into a fresh deploy, before any employee has a password. Sign in as **Administrator**. |
| `SMTP_HOST`, `SMTP_FROM` | Enables reservation confirmation email. Also set `SMTP_PORT` (defaults to 587), `SMTP_USER`, `SMTP_PASSWORD`, and optionally `SMTP_USE_SSL=1` for implicit TLS. |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM` | Enables SMS confirmations for guests who check the text opt-in box. `TWILIO_FROM` is your Twilio sender number in E.164 format. |

`RAILWAY_PUBLIC_DOMAIN` (set automatically) is also how the app knows it's public: it starts
refusing blank passwords and marks the session cookie `Secure`.

### Deploying to Railway

1. **railway.app** → New Project → Deploy from GitHub repo → pick this one. It detects Python
   from `requirements.txt` and runs the `Procfile`.
2. Add a **Volume**, mount path `/data`.
3. Under **Variables**, set an `ADMIN_PASSWORD`, and a `SECRET_KEY` from:
   ```sh
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
4. Settings → Networking → **Generate Domain**.
5. Open the domain, choose **Management**, sign in as **Administrator** with your `ADMIN_PASSWORD`, then add your
   pool and staff and give each person a password.

A fresh deploy starts empty — `data.json` is gitignored and never leaves your own server, so
nothing is carried up with the code. To bring the club's real data across, open **Pools →
Backups → Load a backup file…** and choose your local `data.json`.

Before pushing, run `python3 tests/test_server.py`. It starts a throwaway copy and checks
sign-in, privacy, saving, stock and ordering.

Once real managers have passwords, remove `ADMIN_PASSWORD` to close the bootstrap door.

## Also in here

[`pour-decisions/`](pour-decisions/) — a separate side project: a voice-driven cocktail
coach that watches the glass through the camera and counts your pour. It has
[its own README](pour-decisions/README.md).

### Backups

A snapshot of `data.json` is written to `$DATA_DIR/backups/` every hour, and only when
something has changed. Every snapshot from the last two days is kept, then one a day for
a month. Managers can take one on demand and download any of them from the Pools page.

They live on the same volume as the live data, which is the limit of what they protect:
a bad edit or a deletion, not the loss of the disk. Download one off the box periodically.

To restore, use **Pools → Backups → Load a backup file…** with a downloaded snapshot. What
was there is snapshotted first, so a wrong file can be undone.
