"""Saved logins, one per website, kept on this computer or server.

You sign in yourself, in a normal Chrome window with a separate profile. Then
the login of that website is saved in a private file, which the hidden browser
uses for that website only.
"""
import base64
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

FOLDER = Path(os.environ.get("NEXUS_DATA")
              or Path(__file__).resolve().parent.parent / "browser_data")
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

# The sign-in service's own login stays in the Chrome profile. The hidden
# browser only gets the login of the website itself.
SIGN_IN_SERVICES = re.compile(r"(^|\.)(google\.[a-z.]+|youtube\.com|googleapis\.com|gstatic\.com)$")

# Advertising services, which the login window does not load.
AD_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "googletagservices.com",
    "adtrafficquality.google", "googleadservices.com", "adservice.google.com",
)
NO_ADS = ", ".join(f"MAP {name} ~NOTFOUND" for host in AD_HOSTS for name in (host, f"*.{host}"))


def has_screen():
    """Whether a login window can be shown. A server has no screen."""
    return sys.platform == "darwin" or bool(os.environ.get("DISPLAY"))


def site_folder(url):
    parts = urlsplit(url)
    name = re.sub(r"[^a-z0-9.-]", "_", (parts.hostname or "").lower()).strip(".") or "unknown"
    return FOLDER / (f"{name}_{parts.port}" if parts.port else name)


def profile_folder(url):
    return site_folder(url) / "profile"


def saved_file(url):
    return site_folder(url) / "login.json"


def window_process(url):
    """Process id of the open login window. Checked, as ids get used again."""
    try:
        pid = int((site_folder(url) / "window.pid").read_text())
        running = subprocess.run(
            ["ps", "-ww", "-o", "stat=,command=", "-p", str(pid)],
            capture_output=True, text=True, check=False).stdout.strip()
    except (OSError, ValueError):
        return None
    if running.startswith("Z") or f"--user-data-dir={profile_folder(url)}" not in running:
        return None
    return pid


def open_window(url, program):
    folder = profile_folder(url)
    FOLDER.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    process = subprocess.Popen(
        [str(program), f"--user-data-dir={folder}", "--use-mock-keychain",
         # Slow sites open the sign-in pop-up seconds after the click, and Chrome
         # would then block it. This window is only used to sign in.
         "--disable-popup-blocking",
         f"--host-resolver-rules={NO_ADS}",
         "--no-first-run", "--no-default-browser-check", "--new-window", url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    (site_folder(url) / "window.pid").write_text(str(process.pid))


def window_age(url):
    """Seconds since the login window was opened."""
    with contextlib.suppress(OSError):
        return time.time() - (site_folder(url) / "window.pid").stat().st_mtime
    return 0


def notify(text):
    """Show a Mac notification. The text is passed as data, not as script."""
    with contextlib.suppress(OSError):
        subprocess.Popen(
            ["osascript", "-e", "on run argv", "-e",
             'display notification (item 1 of argv) with title "Nexus"',
             "-e", "end run", text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def was_signed_in(url):
    return (site_folder(url) / "signed_in").exists()


def remember_signed_in(url):
    (site_folder(url) / "signed_in").touch()


def close_window(url):
    """Ask the login window to quit normally, so that Chrome saves everything."""
    pid = window_process(url)
    if pid is None:
        return True
    os.kill(pid, signal.SIGTERM)
    for _ in range(100):
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        if window_process(url) is None:
            return True
        time.sleep(0.1)
    return False


def only_website(state):
    def keep(host):
        return not SIGN_IN_SERVICES.search(host.lstrip("."))
    return {
        "cookies": [c for c in state["cookies"] if keep(c["domain"])],
        "origins": [o for o in state["origins"] if keep(urlsplit(o["origin"]).hostname or "")],
    }


def only_site(state, url):
    """Only what belongs to the website itself, without advertisers' cookies."""
    site = (urlsplit(url).hostname or "").lower().removeprefix("www.")

    def keep(host):
        host = (host or "").lower().lstrip(".")
        return host == site or host.endswith(f".{site}")
    return {
        "cookies": [c for c in state["cookies"] if keep(c["domain"])],
        "origins": [o for o in state["origins"] if keep(urlsplit(o["origin"]).hostname)],
    }


def expires(url):
    """The day the website's login token ends, or None when it does not say."""
    state = only_site(load(url) or {"cookies": [], "origins": []}, url)
    values = [(c["name"], c["value"]) for c in state["cookies"]]
    values += [(i["name"], i["value"]) for o in state["origins"]
               for i in o.get("localStorage", [])]
    ends = []
    for name, value in values:
        token = re.search(r"eyJ[\w-]+\.(eyJ[\w-]+)\.[\w-]+", value)
        if token and re.search(r"auth|token|session|jwt", name, re.I):
            with contextlib.suppress(ValueError, KeyError, TypeError, OverflowError):
                part = token[1] + "=" * (-len(token[1]) % 4)
                ends.append(float(json.loads(base64.urlsafe_b64decode(part))["exp"]))
    return datetime.fromtimestamp(max(ends), UTC).strftime("%Y-%m-%d") if ends else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # The login and the key go to your own server only.


def server():
    """Your own Nexus server and its access key, from .env in the project folder."""
    try:
        lines = ENV_FILE.read_text().splitlines()
    except OSError:
        return None
    values = {k.strip(): v.strip() for k, _, v in (line.partition("=") for line in lines)}
    address, key = values.get("NEXUS_SERVER", ""), values.get("NEXUS_API_KEY", "")
    return {"address": address, "key": key} if address.startswith("https://") and key else None


def send(url):
    """Copy the saved login of the website to your server. Returns its answer."""
    to = server()
    body = {"action": "receive", "url": url, "login": only_site(load(url), url)}
    request = urllib.request.Request(
        to["address"].rstrip("/") + "/api/nexus/login/", json.dumps(body).encode(),
        {"Content-Type": "application/json", "X-API-Key": to["key"], "User-Agent": "Nexus/1.0"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=90) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as e:
        try:
            told = json.load(e)
            return {"success": False, "error": told.get("error") or told.get("detail") or str(told)}
        except (ValueError, AttributeError):
            return {"success": False, "error": f"The server answered {e.code}."}
    except (OSError, ValueError) as e:
        return {"success": False, "error": f"The server could not be reached: {e}"}


def save(url, state):
    """Write the login so that only this user can read it."""
    target = saved_file(url)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    draft = target.with_suffix(".new")
    with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        json.dump(only_website(state), file)
    draft.replace(target)


def load(url):
    try:
        return json.loads(saved_file(url).read_text())
    except (OSError, ValueError):
        return None


def forget(url):
    folder = site_folder(url)
    if folder.parent == FOLDER and folder.is_dir():
        shutil.rmtree(folder)
        return True
    return False
