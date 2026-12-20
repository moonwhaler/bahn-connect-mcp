# bahn-connect-mcp

Plan German train trips from the **Claude app** (Android, iOS, web and desktop), with live delays, and share it with a few friends.

This is a remote [MCP](https://modelcontextprotocol.io) server. You host it on your own server behind Caddy, and everyone adds it to Claude as a **custom connector**. Timetables and live data come from [Transitous](https://transitous.org), a community-run public transport service.

The Docker image is on the GitHub container registry:

```sh
docker pull ghcr.io/moonwhaler/bahn-connect-mcp:latest     # or pin a release, e.g. :0.1.1
```

Access works like this:
- **Personal accounts:** every person gets their own account through an invite link.
- **Admin console:** a separate, 2FA-protected console controls who may use which tool, how much, and until when.

<p align="center">
  <img src="docs/screenshots/public-login-light.png" alt="Sign-in page shown when connecting Claude" width="720">
</p>

| Tool | What it does |
|---|---|
| `plan_trip` | Connections between stations or addresses, with delays, platforms, disruptions and a safety rating for every transfer. Filters: via, changes, transfer time, Deutschlandticket, step-free. |
| `station_board` | Departures and arrivals at a station, by line, direction or train type. |
| `train_status` | One train with all its stops and where it is now, or a planned trip checked again. |
| `rescue_trip` | When a train is late or cancelled: works out where you are, checks whether the trip still works and finds the best ways on. Saved ticket and step-free preferences apply, saved limits on changes and transfer time do not. |
| `find_station` | Station lookup for ambiguous names. |
| `my_travel` | Saved trips with live status, saved places and preferences. |
| `save_travel` / `delete_travel` | Save or delete a trip, a place such as "home", or preferences such as "at most one change". |

Station names and alerts are in **German** by default. Trips come with a **bahn.de link** and a **DB Navigator link**, which opens the app on a phone, to see fares and book.

> **Personal, non-commercial use only.** Transitous is run by volunteers; its [usage policy](https://transitous.org/api/) applies. This project is not affiliated with Deutsche Bahn.

---

## Contents

1. [What's inside](#whats-inside)
2. [How it works](#how-it-works)
3. [What you need](#what-you-need)
4. [Server setup](#server-setup)
5. [Admin console](#admin-console)
6. [Inviting friends](#inviting-friends)
7. [Connect Claude](#connect-claude)
8. [Updating](#updating)
9. [Troubleshooting](#troubleshooting)
10. [Configuration reference](#configuration-reference)
11. [Security](#security)
12. [Limitations](#limitations)
13. [Development & releasing](#development--releasing)

---

## What's inside

### For your friends: sign-in and invite pages

| Invite link (phone) | Password saved | Sign-in when connecting Claude (dark mode) |
|---|---|---|
| <img src="docs/screenshots/public-invite-mobile.png" width="240" alt="Invite page"> | <img src="docs/screenshots/public-invite-done-mobile.png" width="240" alt="Invite done with connector steps"> | <img src="docs/screenshots/public-login-dark.png" width="360" alt="Sign-in page, dark mode"> |

### For you: the admin console

| Users at a glance | One user: access, devices, activity |
|---|---|
| <img src="docs/screenshots/admin-users.png" width="420" alt="Users list"> | <img src="docs/screenshots/admin-user-detail.png" width="420" alt="User detail"> |
| **Invite someone** | **Activity log** |
| <img src="docs/screenshots/admin-new-user.png" width="420" alt="New user form"> | <img src="docs/screenshots/admin-activity.png" width="420" alt="Activity log"> |
| **Sign-in: password + authenticator code** | **Dark mode** |
| <img src="docs/screenshots/admin-login.png" width="420" alt="Admin login"> | <img src="docs/screenshots/admin-users-dark.png" width="420" alt="Users list in dark mode"> |

What the admin console can do:
- **Per-user tool access:** for example, allow only `plan_trip` and `find_station`. Claude only sees the tools a person may use.
- **Daily quota:** most calls cost one, a rescue two, and `my_travel` one per trip checked live, as far as the quota allows. Station lookups and saving are free.
- **Access end date:** optional, e.g. just for a trip.
- **Connected devices:** see each Claude connection per person and sign out any of them.
- **Disable access:** takes effect immediately and signs out all of the person's devices.
- **Invite and password-reset links:** single use and time-limited.
- **Activity log:** records who used which tool and when, with city names only, plus sign-ins and admin actions. It keeps 90 days by default.

---

## How it works

```
 Claude app ──▶ Anthropic cloud ──HTTPS──▶ Caddy ──▶ container :8000  (public)
 (any device)   (calls the connector)               ├─ /mcp            MCP endpoint (needs a token)
                                                    ├─ /login          sign-in when connecting Claude
                                                    ├─ /invite/<link>  friends choose their password
                                                    ├─ /authorize /token /register /revoke, /.well-known/…
                                                    └─ /healthz

 Your browser ──HTTPS──▶ Caddy ──▶ container :8001  (admin console, only if ADMIN_URL is set)

 container ──HTTPS──▶ api.transitous.org   (timetable and live data)
```

- **Who connects:** Anthropic's servers call the connector, not the phone. The public site must therefore be reachable from the internet over HTTPS.
- **Connecting Claude:** Claude registers itself as an OAuth client and opens the sign-in page. The person signs in with **their own** username and password.
- **Tokens:** Claude receives a token bound to that person. It lasts 1 hour and is refreshed automatically for up to 90 days.
- **Per-request checks:** every request checks the person's status, expiry, tool permissions and quota.
- **Transfer ratings:** the time between expected arrival and expected departure is compared with the timetable's minimum transfer time. 5 or more spare minutes are *comfortable*, 0–4 *tight*, less than the minimum *at risk*, and a departure before the arrival is *missed*.
- **Live data:** delays appear only where Transitous has live data. Other trains are marked `live: false` instead of "on time".
- **Storage:** everything lives in one SQLite database on a Docker volume. Tokens and links are stored only as hashes, and passwords as argon2id hashes.

---

## What you need

- A **vserver** (amd64) with **Docker + Docker Compose** and **Caddy**.
- **Two DNS names** pointing at it:
  - one for the public site, e.g. `bahn.example.com`
  - one for the admin console, e.g. `bahn-admin.example.com`
- An **authenticator app** for the admin login, e.g. 1Password, Aegis, or Google Authenticator.
- A Claude plan that supports **custom connectors**, for everyone who wants to use it.

> Throughout this guide, replace **`bahn.example.com`** and **`bahn-admin.example.com`** with your own domains.

---

## Server setup

### 1. DNS

Create `A`/`AAAA` records for both names and check them:

```sh
dig +short bahn.example.com
dig +short bahn-admin.example.com
```

### 2. Check that Transitous answers your vserver

This also pulls the image:

```sh
docker run --rm ghcr.io/moonwhaler/bahn-connect-mcp:latest probe
# Searching Köln Hbf -> Berlin Hbf ...
# OK: 4 connections
```

### 3. Compose file and `.env`

```sh
sudo mkdir -p /opt/bahn-connect-mcp && cd /opt/bahn-connect-mcp
```

Create **`compose.yaml`** (same as `compose.example.yaml`). Use `:latest` to follow releases, or pin a version such as `:0.1.1` and change it when you update:

```yaml
services:
  bahn-connect-mcp:
    image: ghcr.io/moonwhaler/bahn-connect-mcp:latest
    container_name: bahn-connect-mcp
    restart: unless-stopped
    env_file: .env
    environment:
      # Only Caddy on this host can reach the ports below, so its X-Forwarded-For is trusted.
      FORWARDED_ALLOW_IPS: "*"
    ports:
      - "127.0.0.1:8010:8000"   # public: MCP endpoint + Claude sign-in + invite pages
      - "127.0.0.1:8011:8001"   # admin console (only served when ADMIN_URL is set)
    volumes:
      - bahn-data:/data      # users, OAuth clients + tokens, saved trips, activity (SQLite)
    read_only: true
    tmpfs:
      - /tmp
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true

volumes:
  bahn-data:
```

Create **`.env`** (see `.env.example`) and protect it with `chmod 600 .env`:

```dotenv
PUBLIC_URL=https://bahn.example.com
ADMIN_URL=https://bahn-admin.example.com
DEFAULT_LANGUAGE=de
DEFAULT_DAILY_QUOTA=100
TIMEZONE=Europe/Berlin
```

Both URLs are origins only: no path and no trailing slash. They must use **different** host names.

### 4. Start

```sh
docker compose up -d
docker compose ps        # "healthy" after ~15 s
docker compose logs -f
```

### 5. Caddy

Add both sites to your Caddyfile (see `Caddyfile.example`), then run `sudo systemctl reload caddy`:

```caddyfile
bahn.example.com {
	encode zstd gzip
	reverse_proxy 127.0.0.1:8010
}

bahn-admin.example.com {
	encode zstd gzip
	# Optional: only allow your own networks
	# @blocked not remote_ip 203.0.113.0/24
	# respond @blocked 403
	reverse_proxy 127.0.0.1:8011
}
```

Caddy handles TLS, streaming responses and `X-Forwarded-For` automatically. Don't put basic auth in front of the public site: Anthropic's servers have to reach it.

### 6. Verify

```sh
curl https://bahn.example.com/healthz                                   # {"status":"ok","version":"0.1.1"}
curl -si -X POST https://bahn.example.com/mcp | grep -i www-authenticate  # 401 + resource_metadata=…
curl -si https://bahn-admin.example.com/login | head -1                  # HTTP/2 200
```

---

## Admin console

### Create your admin account

The admin account is created from the server shell. There is never an open sign-up page.

```sh
docker compose exec bahn-connect-mcp python -m bahn_connect create-admin captain
# Open this link within 15 minutes to set the password and authenticator for captain:
#   https://bahn-admin.example.com/setup/…
```

Open the link and complete the setup:
1. Choose a password of at least 14 characters.
2. Scan the QR code with your authenticator app.
3. Enter the current 6-digit code.

<img src="docs/screenshots/admin-setup.png" width="420" alt="Admin setup with QR code">

From then on, signing in at `https://bahn-admin.example.com` requires **username + password + authenticator code** in one form.

- **Lost your phone or password?** Run `docker compose exec bahn-connect-mcp python -m bahn_connect reset-admin captain` to get a fresh setup link.
- **More admins:** run `create-admin` with another name.

### Daily use

| Task | Where |
|---|---|
| See who is active, their tools and quota usage today | **Users** |
| Change tools, quota or end date | **Users → person → Access → Save changes** |
| Sign out one Claude connection | **Users → person → Connected devices → Sign out** |
| Block someone immediately | **Users → person → Disable access**. All their devices are signed out. |
| Someone forgot their password | **Users → person → Create password-reset link** (needs an authenticator code) |
| Delete someone | **Users → person → Delete user** (needs an authenticator code) |
| Who used what, failed sign-ins, admin actions | **Activity** (filter by person, event, result) |
| Change admin password, sign out all admin sessions | **Account** |

---

## Inviting friends

1. In the admin console, click **Invite someone**.
2. Enter a username (e.g. `alice`) and optionally a display name. Choose the tools, the daily quota and an optional end date.
3. Click **Create invite link** and send the link to your friend over a channel you trust. It is valid for **72 hours** and works **once**.

   <img src="docs/screenshots/admin-invite-link.png" width="520" alt="Invite link ready to copy">

4. Your friend opens the link, chooses their own password (at least 12 characters, not a common one), and gets step-by-step instructions to add the connector in Claude.

You never see their password.

Headless alternative:

```sh
docker compose exec bahn-connect-mcp python -m bahn_connect create-user alice --name "Alice" --tools plan_trip,find_station --quota 50
```

---

## Connect Claude

Each person does this once, on the web. It then works in every Claude app they're signed in to, including Android.

1. Go to **claude.ai → Settings → Connectors → Add custom connector**.
2. Fill in:
   - **Name:** `Bahn Connect`
   - **URL:** `https://bahn.example.com/mcp`
   - **Advanced settings:** leave empty.
3. Click **Connect**. The boarding-pass sign-in page opens. Enter your **own** username and password.
4. **Android:** restart the app if it was open, then enable *Bahn Connect* in the chat's tools menu.

Example requests:
- *„Wie komme ich morgen früh von Köln nach München, höchstens ein Umstieg?"*
- *"Save that trip as Grandma, and remember my address as home."*
- *"Is ICE 521 on time? Which platform in Frankfurt?"*
- *"My train is 25 minutes late. Do I still get my connection, and what if not?"*

---

## Updating

New versions are published to the same image. On the vserver:

```sh
cd /opt/bahn-connect-mcp
docker compose pull && docker compose up -d && docker image prune -f
```

All state lives on the `bahn-data` volume. The volume is named `<folder>_bahn-data`; check with `docker volume ls`. To back it up, stop the server so that the database files are complete:

```sh
docker compose stop
docker run --rm -v bahn-connect-mcp_bahn-data:/data -v "$PWD":/backup alpine tar czf /backup/bahn-data.tgz -C /data .
docker compose start
```

---

## Troubleshooting

Check the logs first: `docker compose logs --tail 100 bahn-connect-mcp`.

### Sign-in and access

| Symptom | Cause / fix |
|---|---|
| Claude: *"couldn't connect"* | Check [step 6](#6-verify) from outside. Common causes: DNS, firewall (80/443), Caddy not reloaded, or a URL without `/mcp`. |
| Log: `Rejected client registration with redirect_uris=[…]` | Claude used a new callback URL. Add it to `ALLOWED_REDIRECT_URIS` (comma-separated, keep the defaults). |
| *"Sign-in link expired"* | The sign-in page is valid for 10 minutes. Click **Connect** in Claude again. |
| *"Too many failed attempts from your network"* | 5 failed sign-ins from one IP within 15 minutes. Wait, or run `docker compose restart`. |
| *"Your access is disabled / has expired"* | Enable the person or change the end date in the admin console. |
| A person sees fewer tools than expected | Tools are filtered per person. Check **Users → person → Access**. |
| Tool error *"Daily limit reached"* | Quota used up. It resets at midnight (`TIMEZONE`), or raise the quota. |
| *"This link no longer works"* | Invite and reset links work once and expire after 72 h. Create a new one. |
| Admin console says *"Misdirected request"* (421) | The browser's host doesn't match the `ADMIN_URL` host exactly. |
| Admin console: *"Cross-origin request blocked"* (403) | Forms must be submitted from `ADMIN_URL` itself. Check that Caddy passes the original `Host` header (it does by default). |
| Lost access to the authenticator | `docker compose exec bahn-connect-mcp python -m bahn_connect reset-admin <name>` |
| Log out every Claude connection | `docker compose exec bahn-connect-mcp python -m bahn_connect revoke-all` |

### Train data

| Symptom | Cause / fix |
|---|---|
| *"…timetable service is busy…"* | Transitous is limiting requests. Try again in a minute. |
| *"…could not be reached"* | Transitous is down or the server has no outgoing HTTPS. Check with `docker compose exec bahn-connect-mcp python -m bahn_connect probe`. |
| *"This server has used up its routing requests…"* | The server-wide limit `SERVER_DAILY_ROUTING_CAP` is reached. It resets at midnight. |
| *"…matches several stations…"* | The name exists in several cities. Add the city. |
| A train is not found | Without a station, only eight large stations are checked. Name a station the train serves. |
| `live: false` | Transitous has no live data for this train. DB Navigator shows DB's own data. |

---

## Configuration reference

| Variable | Default | Description |
|---|---|---|
| `PUBLIC_URL` | **required** | Public origin. Used as the OAuth issuer; tokens are bound to `PUBLIC_URL/mcp`. |
| `ADMIN_URL` | – | Admin console origin. If unset, the admin console is disabled. Must use a different host than `PUBLIC_URL`. |
| `ADMIN_PORT` | `8001` | Port of the admin console inside the container. |
| `DEFAULT_LANGUAGE` | `de` | Language of station names and alerts. |
| `DEFAULT_DAILY_QUOTA` | `100` | Quota for new users, in requests per day. |
| `TIMEZONE` | `Europe/Berlin` | Day boundary for quotas and the times shown in the console. |
| `ACTIVITY_RETENTION_DAYS` | `90` | How long the activity log is kept. |
| `ACCESS_TOKEN_TTL` / `REFRESH_TOKEN_TTL` | `3600` / `7776000` | Seconds. After the refresh lifetime (90 days), people sign in again. |
| `CACHE_TTL` | `60` | Seconds that identical requests are served from memory. |
| `SERVER_DAILY_ROUTING_CAP` | `600` | Routing requests per day for all users together. Transitous asks to be contacted above 720. |
| `TRIP_RETENTION_DAYS` | `30` | Days after arrival until a saved trip is deleted. |
| `TRANSITOUS_URL` | `https://api.transitous.org` | Any MOTIS 2 server with the same API works. |
| `CONTACT_URL` | this repository | Sent in the `User-Agent` so that Transitous can reach the operator. Set it to your own page or repository. |
| `ALLOWED_REDIRECT_URIS` | Claude callbacks | Allowlist for OAuth client registration. |
| `ALLOW_LOCALHOST_REDIRECTS` | `0` | `1` allows localhost redirects and origins. For local testing only. |
| `FORWARDED_ALLOW_IPS` | `*` | Which proxies may set `X-Forwarded-For`. Safe only when nothing but Caddy can reach the ports. |
| `EXTRA_ALLOWED_HOSTS` | – | Additional host names accepted on `/mcp`. |
| `MAX_CLIENTS` | `50` | Stored OAuth client registrations; the oldest unused ones are evicted. |
| `DATA_DIR` | `/data` | SQLite location. Keep the image default. |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Listen address of the public site inside the container. |
| `LOG_LEVEL` | `INFO` | |

CLI (inside the container):

```sh
python -m bahn_connect create-admin <name>     # one-time admin setup link
python -m bahn_connect reset-admin <name>      # new setup link (password + authenticator)
python -m bahn_connect create-user <name> [--name "Display"] [--tools a,b] [--quota N]
python -m bahn_connect revoke-all              # sign out every Claude connection
python -m bahn_connect probe [--origin "Köln Hbf" --destination "Berlin Hbf"]
```

---

## Security

### Accounts

- **Personal accounts:** every person has their own account. Passwords are hashed with **argon2id**. Hashing runs at limited concurrency, so a burst of attempts can't exhaust memory.
- **Password rules:** at least 12 characters (14 for admins). Passwords must not be among the 10,000 most common or contain the username.
- **Invite and reset links:** these and the sign-in pages use random tokens that are **stored only as SHA-256 hashes**. They are single use and expire (invites 72 h, sign-in 10 min, admin setup 15 min).
- **Sign-in throttling:**
  - 5 failures per IPv4 address or IPv6 /64 network in 15 minutes.
  - Repeated failures on one account are slowed down progressively. There is no hard lock, so nobody can lock a friend out.
  - Unknown usernames take the same time as wrong passwords.

### Tokens and access checks

- **Tokens:** random and stored hashed. They are bound to `PUBLIC_URL/mcp` (RFC 8707). Refresh tokens rotate on every use, and a replayed refresh token is rejected.
- **Devices:** each Claude connection is a "device". Signing it out invalidates all of its tokens at once.
- **Checks on every request:** each request re-checks the user's status and expiry, so disabling someone is instant.
  - Tool permissions are enforced on the server: forbidden tools are hidden from the tool list and rejected when called.
  - Quota is charged atomically before a search starts.
- **Client registration:** OAuth clients may register only with Claude's callback URLs. Registrations are rate-limited per IPv4 address or IPv6 /64 network.

### Admin console

- **Separate site:** its own host name and port. Requests with a different `Host` are rejected.
- **Sign-in:** password + **TOTP** (RFC 6238, codes can't be replayed).
- **Sessions:** server-side, with a `__Host-` cookie set to `Secure`, `HttpOnly` and `SameSite=Strict`. Idle timeout is 30 minutes, absolute limit 12 hours.
- **Forms:** every one carries a CSRF token, and the request must come from the exact admin origin.
- **Sensitive actions:** deleting a user or creating a password-reset link needs a fresh authenticator code.
- **Audit:** every admin action is written to the activity log.

### Travel data

- **What leaves the server:** stations, addresses and times of a search are sent to Transitous. Names, accounts and IP addresses of users are not.
- **What is stored per user:** saved trips, places and preferences, available only to that user's account. The admin console does not show them; the database holds them in plain text, so protect the volume and its backups. Trips are deleted 30 days after arrival, references to unsaved trips after 48 hours, and everything when the user is deleted.
- **Logs:** the activity log and the container log contain city names and train numbers, never addresses or typed text.

### Browser and container hardening

- **Web pages:** strict CSP (no inline scripts or styles, no third-party resources), HSTS, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: same-origin`, `no-store`. All dynamic content is HTML-escaped.
- **Container:** runs as non-root uid 10001 with a read-only root filesystem and all capabilities dropped. Ports are published on `127.0.0.1` only.

### Things to know

- **Proxy trust:** the IP throttles trust `X-Forwarded-For` from Caddy. If you put a CDN or another proxy in front of Caddy, configure Caddy's `trusted_proxies`. Otherwise clients can spoof their IP.
- **Links in logs:** invite, setup and sign-in links appear in Caddy's and the container's access logs. They are single use and short-lived, but treat the logs accordingly.
- **Authenticator secrets:** stored in the database, just like the password hashes. Protect the volume and its backups.

---

## Limitations

- **No fares:** prices and booking are on bahn.de or in DB Navigator, through the links of each trip. FlixTrain and some other operators are not sold there.
- **Live data:** it depends on what operators publish openly and can be less complete than DB Navigator.
- **Trains by number:** without a station, only long-distance trains that stop at one of eight large stations are found (about 93 % of them).
- **Deutschlandticket:** the filter keeps local and regional transport. A few regional trains do not accept the ticket.
- **Step-free trips:** the data on step-free paths is incomplete and does not include broken lifts.
- **Via:** at most two stations.

---

## Development & releasing

```sh
uv sync
uv run pytest -W error     # unit, OAuth, access control, admin console (no network)
uv run pytest -m live      # a few requests to Transitous
```

Local run:

```sh
export PUBLIC_URL=http://localhost:8000 ADMIN_URL=http://localhost:8001 ALLOW_LOCALHOST_REDIRECTS=1 DATA_DIR=./data
uv run python -m bahn_connect create-admin me     # open the printed link
uv run python -m bahn_connect serve
npx @modelcontextprotocol/inspector               # Streamable HTTP → http://localhost:8000/mcp
```

Screenshots in this README use fictional demo data. To regenerate them (uses Playwright with the system Chromium):

```sh
uv run python scripts/screenshots.py
```

### Release

Releases are built with podman for amd64 and pushed to `ghcr.io/moonwhaler/bahn-connect-mcp` (maintainer only):

```sh
podman login ghcr.io -u moonwhaler            # once; token needs write:packages
# 1. bump version in pyproject.toml and commit; the script refuses published versions and local changes
scripts/release.sh                            # tests → build → push :<version> and :latest
```

`scripts/release.sh --no-push` tests and builds only.

### Project layout

```
src/bahn_connect/
  server.py          app assembly, both servers, shutdown
  tools.py           the eight MCP tools: validation, quota, results
  planner.py         trip search, live refresh, rescue
  journeys.py        itineraries → compact results, transfer ratings
  trains.py          station boards, finding a train by number
  rescue.py          where a traveller is during a trip
  places.py          text → saved place, station or address
  motis.py           Transitous client: cache, pacing, retries, daily budget
  travel.py          saved trips, places, preferences, trip references
  links.py           bahn.de and DB Navigator search links
  access.py          per-user tool filtering, quota, activity logging (MCP middleware)
  users.py           users, invites, quotas, activity
  db.py              SQLite + versioned migrations
  auth/              OAuth provider + token store (token families = devices)
  public/pages.py    sign-in and invite pages
  admin/             admin console (app, sessions, setup links)
  security/          argon2id + password policy, TOTP
  templates/ static/ shared design system (boarding pass, light/dark)
```

## Data sources

Timetable and live data: [Transitous and its sources](https://transitous.org/sources/). DB station numbers: [Trainline stations](https://github.com/trainline-eu/stations) (ODbL), updated with `python3 scripts/update_stations.py`. Addresses and map data: © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.

## License

MIT. The removal of duplicate trains is based on [bahn-mcp](https://github.com/biacz/bahn-mcp) (MIT), see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The station list in `src/bahn_connect/data` is under the ODbL. Common-password list: SecLists (MIT).
