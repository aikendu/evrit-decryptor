#!/usr/bin/env python3
"""
Evrit (עברית) EPUB DRM decryptor — user-friendly CLI (offline + online).

Back up ebooks you own in the e-vrit ("עברית") service as clean, DRM-free EPUB
files, for personal use / interoperability. Works two ways:

  OFFLINE (macOS app):  decrypt books already downloaded by the macOS Evrit
      app, straight from its container. No network, no credentials.
  ONLINE  (any OS):     log in to the e-vrit API with your email + password and
      fetch + decrypt any book on your shelf. No macOS app needed.

One unified recipe (verified):
    concat = token + deviceSerial + rosetaKey     (no separators, this order)
    key    = sha256(concat).hexdigest()[:32]      # first 32 hex chars, as 32 ASCII bytes
    AES-256-CBC, PKCS#7, fixed IV = 722040121a03e922d9c11b22008d1504

  - ``token``        : per-download (offline: read from the app's SQLite DB;
                       online: returned by the API's GetBook call).
  - ``deviceSerial`` : your device serial (offline: the app's deviceID;
                       online: reuse your phone's serial or auto-generate one).
  - ``rosetaKey``    : a GLOBAL, versioned salt served by e-vrit's Firebase —
                       same for every user. Auto-fetched; a known value is also
                       bundled as a fallback. (In the app's Keychain it appears
                       as the ``evritSIDKey`` item.)

Nothing in the app container is modified. The rosetaKey / deviceSerial and any
online auth tokens are stored per-user in ~/.config/evrit/config.json (0600).

Quick start
-----------
  offline:  python3 evrit.py setup              # enter/migrate your deviceSerial
            python3 evrit.py list               # books downloaded in the app
            python3 evrit.py decrypt "title"    # -> ~/Documents/Evrit/
  online:   python3 evrit.py login --email you@example.com [--random-device]
            python3 evrit.py list --online
            python3 evrit.py fetch <id|title>   # fetch + decrypt from the API
  watcher:  python3 evrit.py watch              # auto-decrypt new local downloads

Requires Python 3.8+ and pycryptodome:
    python3 -m pip install pycryptodome
"""

import argparse
import base64
import contextlib
import getpass
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    _HAS_CRYPTO = True
except ImportError:  # pragma: no cover
    _HAS_CRYPTO = False

APP_NAME = "evrit"

# --- fixed app-wide constants ------------------------------------------- #
# IV + rosetaKey are hardcoded/global in the e-vrit clients. rosetaKey is
# versioned and served by Firebase; we bundle the known value as a fallback
# and auto-fetch to refresh it.
IV = bytes.fromhex("722040121a03e922d9c11b22008d1504")
ROSETA_KEY = "YSGcIf0eoTwZvSkjT0+Tk6kkj7RR/FCHnN+M8eCLveX74cxs/tNicCKw2v"
ROSETA_KEY_VERSION = "1"

API = "https://api.e-vrit.co.il/api/"
FB_API_KEY = "AIzaSyC0eFGRwq2PoAlF758t8viVYMZBIkAqRZE"   # from the app's resources
FB_PROJECT = "evrit-fff8f"
_DEVICE_META = {"DeviceModel": "iPhone", "DeviceBrand": "Apple",
                "DeviceManufacturer": "Apple", "SamsungSerial": ""}
NICK = "evrit-backup"

# --- per-user overrides ------------------------------------------------ #
DEVICE_SERIAL = os.environ.get("EVRIT_DEVICE_SERIAL") or os.environ.get("EVRIT_DEVICE_ID")
EMAIL = os.environ.get("EVRIT_EMAIL")

CONFIG_PATH = os.environ.get("EVRIT_CONFIG", os.path.expanduser("~/.config/evrit/config.json"))

# App container locations (macOS, offline mode only).
CONTAINER = os.environ.get(
    "EVRIT_CONTAINER",
    os.path.expanduser("~/Library/Containers/com.yit.evrit/Data/Documents"),
)
DB_PATH = os.path.join(CONTAINER, "User_library")
BOOKS_DIR = os.path.join(CONTAINER, "Books")
OUTPUT_DIR = os.environ.get("EVRIT_OUTPUT", os.path.expanduser("~/Documents/Evrit"))


# --------------------------------------------------------------------------- #
# Crypto — one unified routine for offline and online
# --------------------------------------------------------------------------- #
def derive_key(token, device_serial, roseta):
    concat = token + device_serial + roseta
    return hashlib.sha256(concat.encode("utf-8")).hexdigest()[:32].encode("ascii")


def _is_aes_encrypted(data):
    s = data.lstrip()
    return not (s[:1] == b"<" or s[:3] == b"\xef\xbb\xbf")


def _decrypt_aes(data, key):
    if not _HAS_CRYPTO:
        raise RuntimeError(
            "pycryptodome is required. Install it with:\n"
            "    python3 -m pip install pycryptodome"
        )
    return unpad(AES.new(key, AES.MODE_CBC, IV).decrypt(data), AES.block_size)


# --- OPF / IDPF-2008 font de-obfuscation ------------------------------- #
def _opf_unique_id(zin):
    try:
        opf = next(n for n in zin.namelist() if n.lower().endswith(".opf"))
        xml = zin.read(opf).decode("utf-8", "replace")
        uid_attr = re.search(r'unique-identifier="([^"]+)"', xml)
        if not uid_attr:
            return None
        m = re.search(
            r'<dc:identifier[^>]*\bid="%s"[^>]*>(.*?)</dc:identifier>'
            % re.escape(uid_attr.group(1)), xml, re.S)
        return m.group(1).strip() if m else None
    except Exception:
        return None


def _idpf_deobfuscate(data, uid):
    key = hashlib.sha1(re.sub(r"[\x20\x09\x0d\x0a]", "", uid).encode("utf-8")).digest()
    b = bytearray(data)
    for i in range(min(1040, len(b))):
        b[i] ^= key[i % len(key)]
    return bytes(b)


def _inject_rtl(data):
    try:
        txt = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    m = re.search(r"<html\b([^>]*)>", txt, re.I)
    if not m or "dir=" in m.group(1).lower():
        return data
    txt = txt[:m.start()] + '<html' + m.group(1) + ' dir="rtl" lang="he">' + txt[m.end():]
    return txt.encode("utf-8")


def decrypt_epub_bytes(epub_bytes, token, device_serial, roseta, fix_rtl=False):
    """Decrypt every AES chapter in an EPUB (bytes) -> clean EPUB bytes + stats."""
    key = derive_key(token, device_serial, roseta)
    zin = zipfile.ZipFile(io.BytesIO(epub_bytes))
    uid = _opf_unique_id(zin)
    obfuscated = set()
    if "META-INF/encryption.xml" in zin.namelist():
        enc = zin.read("META-INF/encryption.xml").decode("utf-8", "replace")
        obfuscated = set(re.findall(r'URI="([^"]+)"', enc))

    names = zin.namelist()
    ordered = (["mimetype"] if "mimetype" in names else []) + [n for n in names if n != "mimetype"]
    out = io.BytesIO()
    zout = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    stats = {"chapters": 0, "fonts": 0, "kept": 0}
    for name in ordered:
        if name == "META-INF/encryption.xml":
            continue  # nothing stays encrypted -> drop the manifest
        if name.endswith("/"):
            continue
        data = zin.read(name)
        low = name.lower()
        if low.endswith((".xhtml", ".html", ".htm")) and _is_aes_encrypted(data):
            try:
                pt = _decrypt_aes(data, key)
                if pt.lstrip()[:1] == b"<" or b"<html" in pt[:300].lower():
                    data = pt
                    stats["chapters"] += 1
                else:
                    stats["kept"] += 1
            except Exception:
                stats["kept"] += 1
        elif name in obfuscated and uid:
            data = _idpf_deobfuscate(data, uid)
            stats["fonts"] += 1
        if fix_rtl and low.endswith((".xhtml", ".html", ".htm")) and data.lstrip()[:1] in (b"<", b"\xef"):
            data = _inject_rtl(data)
        zi = zipfile.ZipInfo(name)
        zout.writestr(zi, data, zipfile.ZIP_STORED if name == "mimetype" else zipfile.ZIP_DEFLATED)
    zout.close()
    return out.getvalue(), stats


# --------------------------------------------------------------------------- #
# Config (per-user; multi-user safe)
# --------------------------------------------------------------------------- #
def load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    return cfg


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass


def local_secrets(cfg):
    """(deviceSerial, roseta) for the offline path — migrates old keys."""
    dev = DEVICE_SERIAL or cfg.get("deviceSerial") or cfg.get("deviceID")
    ros = cfg.get("roseta") or cfg.get("sid") or ROSETA_KEY
    return dev, ros


# --------------------------------------------------------------------------- #
# e-vrit API (online login + fetch)
# --------------------------------------------------------------------------- #
def _http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data else "GET")
    try:
        return urllib.request.urlopen(req, timeout=120).read()
    except urllib.error.HTTPError as e:
        return e.read()


def api(path, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    raw = _http(API + path, json.dumps(body).encode(), headers)
    for dec in (lambda r: json.loads(base64.b64decode(r)), json.loads):
        try:
            return dec(raw)
        except Exception:
            pass
    return {"__raw__": raw[:300].decode("utf-8", "replace")}


def get_roseta():
    """Fetch the global rosetaKey from e-vrit's Firebase; fall back to the bundle."""
    try:
        tok = json.loads(_http(
            f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={FB_API_KEY}",
            b'{"returnSecureToken":true}', {"Content-Type": "application/json"}))["idToken"]
        fs = json.loads(_http(
            f"https://firestore.googleapis.com/v1/projects/{FB_PROJECT}/databases/(default)/documents/roseta",
            headers={"Authorization": "Bearer " + tok}))
        k = fs["documents"][0]["fields"]["key"]["stringValue"]
        if isinstance(k, str) and k:
            return k
    except Exception:
        pass
    return ROSETA_KEY


def _bare(t):
    return t.split(" ", 1)[1] if isinstance(t, str) and t.lower().startswith("bearer ") else t


def _bearer(t):
    if not isinstance(t, str) or not t or t.lower().startswith("bearer "):
        return t
    return "Bearer " + t


def _tokens_from(resp):
    def scan(x):
        if not isinstance(x, dict):
            return None, None
        holder = x.get("ResponseData") if isinstance(x.get("ResponseData"), dict) and x.get("ResponseData").get("Tokens") else x
        t = holder.get("Tokens") if isinstance(holder.get("Tokens"), dict) else holder
        if isinstance(t, dict) and t.get("AccessToken"):
            return _bare(t["AccessToken"]), _bare(t.get("RefreshToken"))
        rd = x.get("ResponseData")
        if isinstance(rd, dict) and rd.get("AccessToken"):
            return _bare(rd["AccessToken"]), _bare(rd.get("RefreshToken"))
        return None, None
    a, r = scan(resp)
    if a:
        return a, r
    rd = resp.get("ResponseData") if isinstance(resp, dict) else None
    if isinstance(rd, dict):
        return _bare(rd.get("AccessToken")), _bare(rd.get("RefreshToken"))
    return None, None


def login(email, password, device):
    body = {"Login": {"Username": email, "Password": password, "DeviceSerialNum": device, **_DEVICE_META},
            "ApplicationType": "Evrit", "DeviceNickname": NICK, "Version": "12.4", "DeviceModuleID": 8}
    resp = api("user/LoginUser", body)
    return (*_tokens_from(resp), resp)


def refresh_login(refresh_token, access_token=None):
    body = {"RefreshToken": _bearer(refresh_token), "DeviceModuleID": 8,
            "ApplicationType": "Evrit", "DeviceNickname": NICK, "Version": "12.4"}
    resp = api("user/RefreshLogin", body, _bearer(access_token))
    return (*_tokens_from(resp), resp)


def get_shelf(token, device):
    shelf = api("book/GetPurchasedBooks",
                {"Login": {"DeviceSerialNum": device}, "DeviceModuleID": "8",
                 "IsFixedLayout": False, "ApplicationType": "Evrit", "ExcludeIDs": []}, token)
    return (shelf.get("ResponseData") or {}).get("ActiveBooks") or []


def download_ebook(pid, token, device, fmt=0):
    bdr = api("book/BookDownloadRequest",
              {"ApplicationType": "Evrit", "Version": "12.4", "DeviceModuleID": "8",
               "Login": {"DeviceSerialNum": device}, "ProductID": pid, "ProductFormat": fmt}, token)
    rd = bdr.get("ResponseData")
    if not isinstance(rd, dict) or not rd.get("ContentId"):
        return None, "BookDownloadRequest failed: " + str(bdr)[:140]
    gb = api("book/GetBook",
             {"Login": {"DeviceSerialNum": device, **_DEVICE_META}, "DeviceModuleID": "8",
              "ApplicationType": "Evrit", "ContentID": rd["ContentId"], "Version": "12.4",
              "GUID": rd.get("GUID"), "ProductFormat": fmt}, token)
    grd = gb.get("ResponseData")
    if not isinstance(grd, dict) or not grd.get("Book"):
        return None, "GetBook failed: " + str(grd or gb)[:140]
    return base64.b64decode(grd["Book"]), grd["Token"]


def cmd_login(args):
    email = args.email or EMAIL
    if not email:
        raise SystemExit("--email required (or set EVRIT_EMAIL).")
    cfg = load_config()
    device = args.device or cfg.get("device") or cfg.get("deviceSerial")
    if not device and args.random_device:
        device = str(uuid.uuid4()).upper()
        print(f"[login] generated + will pin random device serial {device}")
    if not device:
        raise SystemExit("No device serial. Pass --device <your phone's DeviceSerialNum>, or --random-device.")
    pw = os.environ.get("EVRIT_PASSWORD") or getpass.getpass(f"e-vrit password for {email}: ")
    access, refresh, resp = login(email, pw, device)
    if not access:
        raise SystemExit("Login failed: " + str(resp)[:300])
    cfg.update(email=email, device=device,
               access=_bare(access),
               refresh=_bare(refresh) if refresh else None,
               roseta=get_roseta())
    if not cfg.get("deviceSerial"):
        cfg["deviceSerial"] = device
    save_config(cfg)
    print(f"[login] ok. device {device} saved for {email} (roseta: fetched).")


def ensure_online():
    """Return (BearerToken, deviceSerial, roseta).

    Prefer a stored access token (the server currently rejects its RefreshLogin
    endpoint, so we don't auto-refresh). If only a refresh token is held, try to
    mint an access token from it. Re-run ``login`` when the access token expires
    (~1h)."""
    cfg = load_config()
    email = cfg.get("email")
    if not email:
        raise SystemExit("No account configured. Run `evrit.py login --email you@example.com`.")
    device = cfg.get("device") or cfg.get("deviceSerial")
    if not device:
        raise SystemExit("No device serial on record. Run `evrit.py login` again.")
    token = cfg.get("access") or cfg.get("refresh")
    if token and not cfg.get("access"):
        a, r, _ = refresh_login(cfg["refresh"], None)
        if a:
            cfg["access"] = _bare(a)
            save_config(cfg)
            token = _bare(a)
        else:
            token = None
    if not token:
        raise SystemExit("No valid access token. Run `evrit.py login` again (email/password).")
    return "Bearer " + _bare(token), device, (cfg.get("roseta") or get_roseta())


# --------------------------------------------------------------------------- #
# Local (offline) library access
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def open_db():
    """Yield a readable connection to the app's SQLite library via a private
    copy (the running app holds an advisory lock that can block direct reads)."""
    if not os.path.exists(DB_PATH):
        raise SystemExit(
            f"Library DB not found at {DB_PATH}\n"
            "Is the Evrit app installed? You can override with EVRIT_CONTAINER.")
    tmpdir = tempfile.mkdtemp(prefix="evrit-db-")
    try:
        base = os.path.join(tmpdir, "User_library")
        for suffix in ("", "-wal", "-shm"):
            src = DB_PATH + suffix
            dst = base + suffix
            try:
                if os.path.exists(src):
                    with open(src, "rb") as f:
                        data = f.read()
                    with open(dst, "wb") as f:
                        f.write(data)
            except OSError:
                pass
        con = sqlite3.connect(base)
        try:
            yield con
        finally:
            con.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def list_books(con):
    cur = con.cursor()
    cur.execute(
        "SELECT ZIDENTIFIER, ZDISPLAYNAME, ZDOCUMENTPATH, ZTOKEN, "
        "ZENCRYPTED, ZDOWNLOADSTATE FROM ZBOOKMETADATA "
        "WHERE ZTOKEN IS NOT NULL AND ZDOCUMENTPATH IS NOT NULL")
    return cur.fetchall()


def find_book(con, query):
    q = query.strip().lower()
    out = []
    for ident, title, path, token in list_books(con):
        if str(ident) == q:
            return [(ident, title, path, token)]
        if q in (title or "").lower() or q in (path or "").lower():
            out.append((ident, title, path, token))
    return out


# --------------------------------------------------------------------------- #
# Offline decrypt (works on a local app-downloaded book)
# --------------------------------------------------------------------------- #
def dir_to_epub_bytes(src):
    buf = io.BytesIO()
    z = zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED)
    mt = os.path.join(src, "mimetype")
    if os.path.exists(mt):
        z.writestr("mimetype", open(mt, "rb").read(), zipfile.ZIP_STORED)
    for root, _, files in os.walk(src):
        for f in sorted(files):
            if f == ".DS_Store" or f == "mimetype":
                continue
            p = os.path.join(root, f)
            z.write(p, os.path.relpath(p, src))
    z.close()
    return buf.getvalue()


def decrypt_dir_to_file(src_dir, token, device_serial, roseta, dest, fix_rtl=False):
    with tempfile.TemporaryDirectory(prefix="evrit-") as tmp:
        work = os.path.join(tmp, "book")
        shutil.copytree(src_dir, work)
        epub_bytes = dir_to_epub_bytes(work)
    clean, stats = decrypt_epub_bytes(epub_bytes, token, device_serial, roseta,
                                      fix_rtl=fix_rtl)
    out = os.path.join(dest, os.path.basename(src_dir.rstrip("/")))
    if not out.endswith(".epub"):
        out += ".epub"
    os.makedirs(dest, exist_ok=True)
    with open(out, "wb") as f:
        f.write(clean)
    return out, stats


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_setup(args):
    print("Evrit decryptor — setup")
    cfg = load_config()
    dev, ros = local_secrets(cfg)
    dev = args.device or input(f"deviceSerial [{dev or ''}]: ").strip() or dev
    if not dev:
        raise SystemExit("deviceSerial is required.")
    cfg.setdefault("deviceSerial", dev)
    if not cfg.get("roseta"):
        cfg["roseta"] = ros
    save_config(cfg)
    print(f"Saved to {CONFIG_PATH}")


def cmd_list(args):
    if args.online:
        token, device, roseta = ensure_online()
        books = get_shelf(token, device)
        if not books:
            print("No books returned (token expired?).")
            return
        for b in books:
            pid = b.get("ProductID")
            name = b.get("Name") or str(pid)
            kind = b.get("AudioBookDetails") and "audiobook" or (b.get("DigitalBookDetails") or {}).get("AndroidContentID") and "ebook" or "?"
            print(f"  {pid:>8}  {name}  [{kind}]")
        return
    with open_db() as con:
        books = list_books(con)
    if not books:
        print("No downloaded books with a token found.")
        return
    print(f"{'ID':>8}  TITLE")
    print("-" * 50)
    for ident, title, path, *_ in books:
        print(f"{ident:>8}  {title}  ({path})")


def cmd_decrypt(args):
    cfg = load_config()
    dev, ros = local_secrets(cfg)
    if not dev:
        raise SystemExit("No deviceSerial configured. Run `evrit.py setup` or `evrit.py login`.")
    out_dir = args.output or OUTPUT_DIR
    with open_db() as con:
        matches = find_book(con, args.query)
    if not matches:
        raise SystemExit(f"No downloaded book matching '{args.query}'. Try `evrit.py list`.")
    if len(matches) > 1:
        print(f"'{args.query}' matches more than one book; be specific:")
        for ident, title, *_ in matches:
            print(f"  {ident}  {title}")
        sys.exit(1)
    ident, title, path, token = matches[0]
    src_dir = os.path.join(BOOKS_DIR, path)
    if not os.path.isdir(src_dir):
        raise SystemExit(f"Book directory not found: {src_dir}")
    print(f"Decrypting: {title} ({path})")
    out, stats = decrypt_dir_to_file(src_dir, token, dev, ros, out_dir,
                                     fix_rtl=args.fix_rtl)
    print(f"  -> {stats['chapters']} chapters, {stats['fonts']} fonts -> {out}")


def cmd_fetch(args):
    token, device, roseta = ensure_online()
    books = get_shelf(token, device)
    q = args.query.strip().lower()
    matches = [b for b in books
               if str(b.get("ProductID")) == q
               or q in (b.get("Name") or "").lower()]
    if not matches:
        raise SystemExit(f"No book on your shelf matching '{args.query}'. Try `evrit.py list --online`.")
    if len(matches) > 1:
        print(f"'{args.query}' matches more than one; use a product id:")
        for b in matches:
            print(f"  {b.get('ProductID')}  {b.get('Name')}")
        sys.exit(1)
    b = matches[0]
    pid = b["ProductID"]
    name = b.get("Name") or str(pid)
    print(f"Fetching: {pid} {name}")
    epub, btok = download_ebook(pid, token, device)
    if epub is None:
        raise SystemExit(btok)
    clean, stats = decrypt_epub_bytes(epub, btok, device, roseta, fix_rtl=args.fix_rtl)
    safe = re.sub(r"[^\w֐-׿ .()\-]", "_", name).strip() or "book"
    out = os.path.join(args.output or OUTPUT_DIR, f"{pid} - {safe}.epub")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "wb") as f:
        f.write(clean)
    print(f"  -> {stats['chapters']} chapters, {stats['fonts']} fonts -> {out}")


def cmd_watch(args):
    cfg = load_config()
    dev, ros = local_secrets(cfg)
    if not dev:
        raise SystemExit("No deviceSerial configured. Run `evrit.py setup` or `evrit.py login`.")
    out_dir = args.output or OUTPUT_DIR
    interval = max(1, args.interval)

    def downloaded_books(con):
        for ident, title, path, token, *_ in list_books(con):
            if not token or not path:
                continue
            src_dir = os.path.join(BOOKS_DIR, path)
            if not os.path.isdir(src_dir):
                continue
            out_file = os.path.join(out_dir, os.path.basename(path))
            if not out_file.endswith(".epub"):
                out_file += ".epub"
            if os.path.exists(out_file):
                continue
            yield title, path, token, src_dir

    def convert(title, path, token, src_dir):
        print(f"[{time.strftime('%H:%M:%S')}] decrypting: {title} ({token})")
        try:
            out, stats = decrypt_dir_to_file(src_dir, token, dev, ros, out_dir,
                                             fix_rtl=args.fix_rtl)
            print(f"  -> {stats['chapters']} chapters -> {out}")
        except Exception as e:
            print(f"  [error] {e}", file=sys.stderr)

    print(f"Watching  : {BOOKS_DIR}")
    print(f"Output    : {out_dir}")
    print("Press Ctrl-C to stop.\n")

    def sweep():
        """One pass over the app's downloaded books. Returns True if it ran."""
        if not os.path.exists(DB_PATH):
            return False
        with open_db() as con:
            for title, path, token, src_dir in downloaded_books(con):
                sig = (
                    sum(os.lstat(os.path.join(r, f)).st_size
                        for r, _, fs in os.walk(src_dir) for f in fs),
                    max((os.lstat(os.path.join(r, f)).st_mtime
                         for r, _, fs in os.walk(src_dir) for f in fs), default=0),
                )
                yield title, path, token, src_dir, sig

    def run_once(stability=True):
        try:
            for title, path, token, src_dir, sig in sweep():
                if stability:
                    latest = sig[1]
                    if time.time() - latest < interval:
                        print(f"[{time.strftime('%H:%M:%S')}] still downloading, skipping: {title}")
                        continue
                convert(title, path, token, src_dir)
        except Exception as e:  # app DB may be mid-rebuild; never crash the watcher
            print(f"[{time.strftime('%H:%M:%S')}] [warn] sweep failed: {e}", file=sys.stderr)

    if args.once:
        run_once()
        return

    seen = {}
    try:
        while True:
            try:
                if os.path.exists(DB_PATH):
                    with open_db() as con:
                        for title, path, token, src_dir, sig in sweep():
                            if seen.get(path) == sig:
                                convert(title, path, token, src_dir)
                                seen.pop(path, None)
                            else:
                                seen[path] = sig
            except Exception as e:  # never crash-loop on a transient/missing DB
                print(f"[{time.strftime('%H:%M:%S')}] [warn] sweep failed: {e}", file=sys.stderr)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped.")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main():
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Decrypt e-vrit (עברית) ebooks you own into clean EPUB (offline + online).")
    sub = parser.add_subparsers(dest="command", metavar="command")

    p_setup = sub.add_parser("setup", help="store your deviceSerial (offline mode, one-time)")
    p_setup.add_argument("--device", help="deviceSerial (your device's ID)")
    p_setup.set_defaults(func=cmd_setup)

    p_login = sub.add_parser("login", help="online login with e-vrit email + password")
    p_login.add_argument("--email", help="e-vrit account email (or EVRIT_EMAIL)")
    p_login.add_argument("--device", help="deviceSerial (reuse your phone's serial)")
    p_login.add_argument("--random-device", action="store_true",
                         help="generate + pin a random device serial (registers one device)")
    p_login.set_defaults(func=cmd_login)

    p_list = sub.add_parser("list", help="list books (local app, or --online API shelf)")
    p_list.add_argument("--online", action="store_true", help="list your API shelf instead")
    p_list.set_defaults(func=cmd_list)

    p_dec = sub.add_parser("decrypt", help="decrypt a locally-downloaded book to EPUB")
    p_dec.add_argument("query", help="book id / title / filename")
    p_dec.add_argument("--output", help=f"output dir (default {OUTPUT_DIR})")
    p_dec.add_argument("--fix-rtl", action="store_true", help="inject dir='rtl' for e-ink readers")
    p_dec.set_defaults(func=cmd_decrypt)

    p_fetch = sub.add_parser("fetch", help="online: fetch + decrypt a book from the API")
    p_fetch.add_argument("query", help="product id or title")
    p_fetch.add_argument("--output", help=f"output dir (default {OUTPUT_DIR})")
    p_fetch.add_argument("--fix-rtl", action="store_true")
    p_fetch.set_defaults(func=cmd_fetch)

    p_watch = sub.add_parser("watch", help="watch the app's Books folder, auto-decrypt new downloads")
    p_watch.add_argument("--interval", type=int, default=10, help="poll seconds (default 10)")
    p_watch.add_argument("--once", action="store_true", help="single sweep then exit")
    p_watch.add_argument("--output", help=f"output dir (default {OUTPUT_DIR})")
    p_watch.add_argument("--fix-rtl", action="store_true")
    p_watch.set_defaults(func=cmd_watch)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(0)
    args.func(args)


if __name__ == "__main__":
    main()
