"""First admin key of the operator panel. Runs on the owner's computer, not on the server.

  python ops/panel_admin_key.py new <private file>
      writes a new key to the file (only the current user can read it) and
      prints one line with its SHA-256 for the kofe.service environment
  python ops/panel_admin_key.py check <private file> [base URL]
      signs in with the key from the file and prints the HTTP code and the role

The key itself is never printed and never appears in command arguments.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.panel_auth import BOOTSTRAP_ENV, KEY, digest, new_key  # noqa: E402

BASE = "https://xn--h1aaqp8c.xn--p1ai"


def private(path):
    if os.name != "nt":
        path.chmod(0o600)
        return
    who = subprocess.run(["whoami"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", who + ":F"], capture_output=True, check=True)


def create(path):
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never overwrites a key
    os.close(handle)
    try:
        private(path)  # before the key is written
        key = new_key()
        path.write_text(key + "\n", encoding="ascii")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    print(f"{BOOTSTRAP_ENV}={digest(key)}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would repeat the Authorization header to the redirect target."""

    def redirect_request(self, *_):
        return None


def check(path, base):
    key = path.read_text(encoding="ascii").strip()
    if not KEY.fullmatch(key):
        raise SystemExit("В файле нет ключа панели.")
    if not base.startswith(("https://", "http://127.0.0.1:")):
        raise SystemExit("Адрес должен быть https.")
    request = urllib.request.Request(base.rstrip("/") + "/kofe-operator/api/v1/getAccount", data=b"{}", method="POST",
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
            role = json.load(response)["data"]["role"]
            print("HTTP", response.status, "role", role if role in ("admin", "operator") else "?")
            return 0 if role == "admin" else 1
    except urllib.error.HTTPError as error:
        print("HTTP", error.code)
    except urllib.error.URLError:
        print("Сервер не ответил.")
    return 1


def main(argv):
    if len(argv) == 2 and argv[0] == "new":
        return create(Path(argv[1])) or 0
    if len(argv) in (2, 3) and argv[0] == "check":
        return check(Path(argv[1]), argv[2] if len(argv) == 3 else BASE)
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
