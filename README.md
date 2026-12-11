# A.S.Y DOWNLOADER — deployable app

The working version of the downloader: one small Python server, one static page,
yt-dlp + ffmpeg doing the actual work. Sized for a Render Free instance
(0.1 CPU / 512 MB): one download at a time, 720p max, 20 minutes max, 150 MB max.

## What is in here

- `server.py` — Flask app. `GET /` serves the page, `GET /api/info?url=` returns
  the video's title/duration/thumbnail, `GET /api/download?url=&mode=720|360|audio`
  streams the file. No cookies, no logins, no bot-check workarounds.
- `index.html`, `style.css`, `app.js` — the Arabic RTL page. Dark theme, mint
  accents, phone first.
- `Dockerfile` — python:3.12-slim + ffmpeg + gunicorn (1 worker, 8 threads).
- `requirements.txt` — flask, gunicorn, yt-dlp (pinned).
- `render.yaml` — optional blueprint, if the repo is deployed through a Blueprint.

## Limits that are built in, on purpose

| Limit | Value | Why |
| --- | --- | --- |
| Concurrent downloads | 1 | 0.1 CPU cannot serve two transcodes |
| Max video length | 20 minutes | keeps the job inside a request timeout |
| Max quality | 720p, single MP4 | merging 1080p streams costs CPU and bandwidth |
| Max file size | 150 MB | protects the free instance's disk |
| Rate limit | 8 downloads / 10 min / IP | keeps one visitor from eating the month |
| Rate limit, preview | 20 previews / 10 min / IP | the preview route hits the network too |
| Concurrent previews | 2 | the preview route used to be unbounded |
| Destination check | public addresses only | caller-supplied URLs are never fetched from inside the network |
| Cookies / logins | none | no account access, no bot-check workarounds |

Environment overrides: `MAX_DURATION_SECONDS`, `MAX_FILESIZE_MB`, `PORT`,
`INFO_RATE_LIMIT_PER_10_MIN`, `MAX_INFO_CONCURRENCY`.

## Destination check (why it is here)

Both routes take a URL from whoever visits the page and fetch it from inside
Render's network. Without a check, `?url=http://169.254.169.254/...` or a
public link that redirects to an internal address turns the app into a way to
reach hosts it should never touch.

`server.py` now:

- refuses a URL whose host is not a public address, before yt-dlp sees it
  (`ensure_public_url`); loopback, private, link-local, multicast, CGNAT,
  reserved and cloud-metadata addresses are all rejected;
- installs a process-wide `socket.getaddrinfo` guard, so every connection
  yt-dlp opens is re-checked, including each redirect hop and every CDN
  request, and a host that re-resolves to a private address is caught;
- only allows ports 80, 443, 8080 and 8443;
- answers with HTTP 403 and the message "اللينك ده بيشاور على عنوان داخلي أو محجوز،
  والموقع مش بيسمح بيه."

Because the guard is installed when `server.py` is imported, run the app under
gunicorn (as the Dockerfile does), not the Flask dev server: the dev server
resolves its own bind address through the same guard.

## What works and what does not (tested, not guessed)

Tested from a datacenter IP on 11 December 2026 with yt-dlp 2026.10.21:

- Direct video files and sites the generic extractor handles: works end to end
  (tested: a plain MP4 over HTTPS, downloaded 2.8 MB, correct MP4, correct filename).
- YouTube: fails. "Sign in to confirm you're not a bot." Datacenter IPs are
  challenged; this app does not pass cookies or try to get around it, so expect
  YouTube to fail on this host.
- TikTok / Facebook: the extractor errored from this IP ("unexpected response",
  "cannot parse data"), consistent with a block. Not verified working.
- Instagram: most posts need a logged-in cookie; this app has none, so expect
  failures on private or rate-limited content.
- Vimeo: now needs a login for its web client, so it fails.

## Deploy on Render, free plan, no card

1. Put this folder in a **public** Git repository (GitHub is fine; the repo can be
   created from the browser with "uploading an existing file").
2. On render.com, create the account, confirm the email.
3. Dashboard → **New → Web Service** → **Public Git repository** → paste the repo
   URL → **Continue**.
4. Name it, set **Language: Docker**, **Instance Type: Free**, leave the Dockerfile
   path empty (it is in the root), **Create Web Service**.
5. First build takes a few minutes. The URL looks like
   `https://<name>.onrender.com`.
6. Optional: Settings → Custom Domain to point his own domain at it.

Free-plan facts that matter (render.com/docs/free, render.com/docs/your-first-deploy):

- No payment is required for free services.
- A free web service sleeps after 15 minutes without traffic; the next visit takes
  about a minute to wake.
- 750 free instance hours per month per workspace.
- If outbound bandwidth for the month runs out and no payment method is on file,
  Render suspends the free services until the next month.

## Run it locally

```bash
pip install -r requirements.txt
apt-get install ffmpeg            # or brew install ffmpeg
PORT=8099 gunicorn --workers 1 --threads 8 --bind 0.0.0.0:8099 server:app
```

## Keep it alive

yt-dlp needs updating when a site changes. Bump the pin in `requirements.txt` and
redeploy; or run `pip install -U yt-dlp` inside the image on a schedule.
