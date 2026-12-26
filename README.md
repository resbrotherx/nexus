# Nexus by Resbrotherx

**One browser. Any device. Complete control.**

A JSON API that opens a web page in a hidden browser, clicks and types in it, and
returns what the page shows and what its network tab receives. There is no user
interface apart from Swagger.

Live: https://nexus.resbrotherx.com/api/docs/

## APIs

All are `POST` with a JSON body.

| Address | What it does | Example body |
| --- | --- | --- |
| `/api/nexus/open/` | Text of a page, and everything that can be clicked | `{"url": "https://example.com"}` |
| `/api/nexus/run/` | Clicks and types, then returns the network answers and the pop-up | `{"url": "https://example.com", "clicks": ["More"], "filter": "api"}` |
| `/api/nexus/products/` | Only the products of a page, with paging | `{"url": "https://example.com", "search": "shirt", "page": 1}` |
| `/api/nexus/login/` | Saves your own login of a site (only on your own computer) | `{"action": "start", "url": "https://example.com"}` |

On a server, every request needs the access key:

```sh
curl https://nexus.resbrotherx.com/api/nexus/open/ \
  -H "X-API-Key: YOUR_KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://example.com"}'
```

In Swagger, press **Authorize** and paste the key once.

## Run it on your own computer

Needs Python 3.12 or newer.

```sh
git clone https://github.com/resbrotherx/nexus.git
cd nexus
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/playwright install chromium
venv/bin/python manage.py runserver 8010
```

Open http://127.0.0.1:8010/api/docs/. No key is needed there.

Tests: `venv/bin/python manage.py test`

## Server

The code is in `/srv/nexus/app`, the settings in `/srv/nexus/.env` (see
`deploy/env.example`), the service is `nexus`. After pushing to GitHub, update the
server with:

```sh
ssh root@SERVER /srv/nexus/app/deploy/update.sh
```

Logs: `journalctl -u nexus -n 50`
