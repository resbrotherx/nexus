# Nexus by Resbrotherx

**One browser. Any device. Complete control.**

A JSON API that opens a web page in a hidden browser, clicks and types in it, and
returns what the page shows and what its network tab receives. There is no user
interface apart from Swagger.

Live: https://nexus.resbrotherx.com/api/docs/

## APIs

These are `POST` with a JSON body.

| Address | What it does | Example body |
| --- | --- | --- |
| `/api/nexus/open/` | Text of a page, and everything that can be clicked | `{"url": "https://example.com"}` |
| `/api/nexus/run/` | Clicks and types, then returns the network answers and the pop-up | `{"url": "https://example.com", "clicks": ["More"], "filter": "api"}` |
| `/api/nexus/products/` | Only the products of a page, with paging | `{"url": "https://example.com", "search": "shirt", "page": 1}` |
| `/api/nexus/login/` | Saves your own login of a site on your own computer, and `send` copies it to your server | `{"action": "start", "url": "https://example.com"}` |

One product is a `GET`, with the fields in the address:

```
/api/nexus/product/?subjectId=2718124161808976184
/api/nexus/product/?subjectId=2718124161808976184&se=2&ep=12
```

Send `subjectId`, `detailPath` or both, from `products`. `se` and `ep` are optional.
The answer has the details, the pop-up, file sizes and subtitles. That takes a few
seconds the first time, because Nexus clicks through the real site. Add
`details_only=true` for only the details, which is very fast. If the pop-up cannot be
opened, the details still come, and `popup_error` says why.

Every error is JSON: `{"success": false, "error": "what went wrong"}`.

On a server, every request needs the access key:

```sh
curl https://nexus.resbrotherx.com/api/nexus/open/ \
  -H "X-API-Key: YOUR_KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://example.com"}'
```

In Swagger, press **Authorize** and paste the key.

## The access key

The key never expires: it works until you make a new one. It is saved in
`/srv/nexus/.env` on the server, and in `.env` in the project folder on your own
computer. Both files stay out of GitHub.

These work from any computer that can log in to the server with SSH:

```sh
# Show the key
ssh root@SERVER /srv/nexus/app/deploy/key.sh show

# Make a new key, save it on the server and restart Nexus
ssh root@SERVER /srv/nexus/app/deploy/key.sh new
```

**A new key stops the old one at once.** Put the new one in `.env` on your own
computer and in every app that uses Nexus.

Anyone with the key can use the API, including the logins saved on the server. Keep
it in the backend of your app, never in a web page, a mobile app or GitHub.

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

## Saved login on the server

A server has no screen to sign in on. Sign in on your own computer (`start`, then
`finish`) and the login is copied to the server, where every device uses it.
For this, copy `.env.example` to `.env` on your computer and fill in the key.

Answers show `signed_in` and `login_expires`.

## Server

The code is in `/srv/nexus/app`, the settings in `/srv/nexus/.env` (see
`deploy/env.example`), the service is `nexus`. After pushing to GitHub, update the
server with:

```sh
ssh root@SERVER /srv/nexus/app/deploy/update.sh
```

Logs: `journalctl -u nexus -n 50`
