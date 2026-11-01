#!/usr/bin/env python3
"""
Evrit (עברית) EPUB DRM decryptor — user-friendly CLI.

Let you back up the books you own in the Evrit iOS-on-Mac app as plain,
DRM-free EPUB files, repeatably, with one command.

How it works (verified recipe)
------------------------------
Each book's chapter ``.xhtml`` files are AES-256-CBC encrypted (PKCS7 padding).
The key is derived from three secrets you hold:

    concat = token + deviceID + sid          (no separators, this order)
    key    = sha256(concat).hexdigest()[:32]  # first 32 hex chars, as 32 ASCII bytes

The IV is a fixed constant hardcoded in the app:
    722040121a03e922d9c11b22008d1504

``token`` is per-download and is read automatically from the app's SQLite DB.
``deviceID`` / ``sid`` are per-user and stored once (see ``setup``).

Quick start
-----------
    python3 evrit.py setup                 # once: store your deviceID + SID
    python3 evrit.py list                  # see your books
    python3 evrit.py decrypt "24 קסמים"    # decrypt one book -> ~/Documents/Evrit/

If pycryptodome is missing:
    python3 -m pip install pycryptodome

Nothing in the app's container is modified; books are copied out and rebuilt.
"""

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    _HAS_CRYPTO = True
except ImportError:  # pragma: no cover
    _HAS_CRYPTO = False

APP_NAME = "evrit"

# Per-user secrets that only change when you reinstall / log in again.
DEVICE_ID = os.environ.get("EVRIT_DEVICE_ID")
SID = os.environ.get("EVRIT_SID")

# Hardcoded IV constant found in the app binary (same for every book).
IV = bytes.fromhex("722040121a03e922d9c11b22008d1504")

CONFIG_PATH = os.environ.get(
    "EVRIT_CONFIG",
    os.path.expanduser("~/.config/evrit/config.json"),
)

# App container locations (macOS).
CONTAINER = os.environ.get(
    "EVRIT_CONTAINER",
    os.path.expanduser("~/Library/Containers/com.yit.evrit/Data/Documents"),
)
DB_PATH = os.path.join(CONTAINER, "User_library")
BOOKS_DIR = os.path.join(CONTAINER, "Books")
OUTPUT_DIR = os.environ.get(
    "EVRIT_OUTPUT", os.path.expanduser("~/Documents/Evrit")
)


# --------------------------------------------------------------------------- #
# Crypto
# --------------------------------------------------------------------------- #
def derive_key(token: str, device_id: str, sid: str) -> bytes:
    """token + deviceID + sid, no separators -> sha256 -> first 32 hex chars."""
    concat = token + device_id + sid
    return hashlib.sha256(concat.encode("utf-8")).hexdigest()[:32].encode("utf-8")


def is_encrypted(data: bytes) -> bool:
    """Encrypted chapters start with random bytes; plaintext starts with < / <? / BOM."""
    return not (
        data.startswith(b"<")
        or data.startswith(b"<?")
        or data.startswith(b"\xef\xbb\xbf")
    )


def decrypt_bytes(data: bytes, key: bytes) -> bytes:
    if not _HAS_CRYPTO:
        raise RuntimeError(
            "pycryptodome is required. Install it with:\n"
            "    python3 -m pip install pycryptodome"
        )
    return unpad(AES.new(key, AES.MODE_CBC, IV).decrypt(data), AES.block_size)


# --------------------------------------------------------------------------- #
# Config (deviceID + SID)
# --------------------------------------------------------------------------- #
def load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    device_id = DEVICE_ID or cfg.get("deviceID")
    sid = SID or cfg.get("sid")
    return device_id, sid


def save_config(device_id, sid):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"deviceID": device_id, "sid": sid}, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)
    os.chmod(CONFIG_PATH, 0o600)


def cmd_setup(args):
    print("Evrit decryptor — one-time setup")
    print("Find these values in the macOS Keychain (app's keychain-access-group):")
    print("  • evritDeviceID  → your device UUID")
    print("  • evritSIDKey    → a ~58-char base64 string\n")

    cur_dev, cur_sid = load_config()
    device_id = (args.device_id or input(
        f"deviceID [{cur_dev or ''}]: ").strip() or cur_dev)
    sid = (args.sid or input(
        f"sid      [{cur_sid or ''}]: ").strip() or cur_sid)

    if not device_id or not sid:
        print("error: deviceID and sid are required.", file=sys.stderr)
        sys.exit(2)

    save_config(device_id, sid)
    print(f"\nSaved to {CONFIG_PATH}")


# --------------------------------------------------------------------------- #
# Library DB access
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def open_db():
    """Yield a readable SQLite connection to the app's library DB.

    The Evrit app holds an advisory lock on its SQLite DB while running, and
    a direct ``sqlite3.connect`` + query can block indefinitely on it. To stay
    non-blocking we copy the DB files (main + WAL) to a private temp dir with
    plain file reads (which ignore advisory locks) and open that copy instead.
    """
    if not os.path.exists(DB_PATH):
        raise SystemExit(
            f"Library DB not found at {DB_PATH}\n"
            "Is the Evrit app installed? You can override with EVRIT_CONTAINER."
        )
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
        "WHERE ZTOKEN IS NOT NULL AND ZDOCUMENTPATH IS NOT NULL"
    )
    return cur.fetchall()


def cmd_list(args):
    with open_db() as con:
        books = list_books(con)
    if not books:
        print("No downloaded books with a token found.")
        return
    print(f"{'ID':>8}  ENC  TITLE")
    print("-" * 60)
    for ident, title, path, token, enc, state in books:
        enc_s = "Y" if enc else "n"
        print(f"{ident:>8}   {enc_s}   {title}  ({path})")


def find_book(con, query):
    """Match by exact id, or substring/prefix of title or document path. Returns list."""
    books = list_books(con)
    q = query.strip().lower()
    matches = []
    for ident, title, path, token, enc, state in books:
        if str(ident) == q:
            return [(ident, title, path, token)]
        if q in (title or "").lower() or q in (path or "").lower():
            matches.append((ident, title, path, token))
    if len(matches) == 1:
        return matches
    return matches  # zero or many -> caller decides


# --------------------------------------------------------------------------- #
# Decrypt + rebuild
# --------------------------------------------------------------------------- #
def decrypt_and_rebuild(src_dir, token, device_id, sid, dest):
    key = derive_key(token, device_id, sid)

    with tempfile.TemporaryDirectory(prefix="evrit-") as tmp:
        work = os.path.join(tmp, "book")
        shutil.copytree(src_dir, work)

        n_ok = n_fail = 0
        for root, _, files in os.walk(work):
            for f in files:
                if not f.endswith(".xhtml"):
                    continue
                p = os.path.join(root, f)
                with open(p, "rb") as fh:
                    data = fh.read()
                if not is_encrypted(data):
                    continue
                try:
                    pt = decrypt_bytes(data, key)
                except Exception as e:
                    n_fail += 1
                    print(f"  [fail] {p}: {e}", file=sys.stderr)
                    continue
                with open(p, "wb") as fh:
                    fh.write(pt)
                n_ok += 1

        if n_ok == 0 and n_fail == 0:
            print("  note: no encrypted chapters found (already decrypted?).")

        # Build EPUB zip: 'mimetype' first, uncompressed.
        os.makedirs(dest, exist_ok=True)
        out = os.path.join(dest, os.path.basename(src_dir.rstrip("/")))
        if not out.endswith(".epub"):
            out += ".epub"

        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(
                "mimetype", "application/epub+zip",
                compress_type=zipfile.ZIP_STORED,
            )
            for root, _, files in os.walk(work):
                for f in files:
                    if f == "mimetype":
                        continue
                    p = os.path.join(root, f)
                    z.write(p, os.path.relpath(p, work))

        return out, n_ok, n_fail


def cmd_decrypt(args):
    device_id, sid = load_config()
    if not device_id or not sid:
        print(
            "deviceID / sid not configured yet. Run `python3 evrit.py setup` first.",
            file=sys.stderr,
        )
        sys.exit(2)

    token_override = args.token
    out_dir = args.output or OUTPUT_DIR

    with open_db() as con:
        matches = find_book(con, args.query)
        if not matches:
            print(f"No downloaded book matching '{args.query}'.")
            print("Run `python3 evrit.py list` to see available books.")
            sys.exit(1)
        if len(matches) > 1:
            print(
                f"'{args.query}' matches {len(matches)} books; be more specific:",
                file=sys.stderr,
            )
            for ident, title, path, token in matches:
                print(f"  {ident}  {title}", file=sys.stderr)
            sys.exit(1)

    ident, title, path, token = matches[0]
    token = token_override or token
    if not token:
        print(f"No token available for '{title}'.", file=sys.stderr)
        sys.exit(1)

    src_dir = os.path.join(BOOKS_DIR, path)
    if not os.path.isdir(src_dir):
        print(f"Book directory not found: {src_dir}", file=sys.stderr)
        sys.exit(1)

    print(f"Decrypting: {title} ({path})")
    print(f"  token     : {token}")
    out, n_ok, n_fail = decrypt_and_rebuild(
        src_dir, token, device_id, sid, out_dir
    )
    print(f"  decrypted : {n_ok} chapters ({n_fail} failed)")
    print(f"  output    : {out}")


# --------------------------------------------------------------------------- #
# Watcher (Books folder -> auto-decrypt new downloads)
# --------------------------------------------------------------------------- #
def dir_signature(d):
    """Cheap fingerprint of a book directory: total bytes + newest mtime."""
    total = 0
    latest = 0.0
    for root, _, files in os.walk(d):
        for f in files:
            p = os.path.join(root, f)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            total += st.st_size
            latest = max(latest, st.st_mtime)
    return (total, latest)


def cmd_watch(args):
    device_id, sid = load_config()
    if not device_id or not sid:
        print(
            "deviceID / sid not configured yet. Run `python3 evrit.py setup` first.",
            file=sys.stderr,
        )
        sys.exit(2)

    out_dir = args.output or OUTPUT_DIR
    interval = max(1, args.interval)

    def downloaded_books(con):
        for ident, title, path, token, enc, state in list_books(con):
            if not token or not path:
                continue
            src_dir = os.path.join(BOOKS_DIR, path)
            if not os.path.isdir(src_dir):
                continue
            out_file = os.path.join(out_dir, os.path.basename(path))
            if not out_file.endswith(".epub"):
                out_file += ".epub"
            if os.path.exists(out_file):
                continue  # already exported
            yield title, path, token, src_dir

    def convert(title, path, token, src_dir):
        print(f"[{time.strftime('%H:%M:%S')}] decrypting: {title} ({token})")
        try:
            out, n_ok, n_fail = decrypt_and_rebuild(
                src_dir, token, device_id, sid, out_dir
            )
            print(
                f"  -> {n_ok} chapters decrypted -> {out}"
                + (f" ({n_fail} failed)" if n_fail else "")
            )
        except Exception as e:
            print(f"  [error] {e}", file=sys.stderr)

    print(f"Watching  : {BOOKS_DIR}")
    print(f"Output    : {out_dir}")
    print(f"Interval  : {interval}s")
    print("Press Ctrl-C to stop.\n")

    if args.once:
        # One-shot sweep: process anything downloaded long enough ago
        # (> interval), so a book still mid-download is left for next time.
        with open_db() as con:
            for title, path, token, src_dir in downloaded_books(con):
                latest = dir_signature(src_dir)[1]
                if time.time() - latest < interval:
                    print(
                        f"[{time.strftime('%H:%M:%S')}] still downloading, "
                        f"skipping: {title}"
                    )
                    continue
                convert(title, path, token, src_dir)
        return

    seen = {}  # documentPath -> last dir signature
    try:
        while True:
            if os.path.exists(DB_PATH):
                with open_db() as con:
                    for title, path, token, src_dir in downloaded_books(con):
                        # Decrypt only once the directory is stable across two
                        # polls, so we never grab a book mid-download.
                        sig = dir_signature(src_dir)
                        if seen.get(path) == sig:
                            convert(title, path, token, src_dir)
                            seen.pop(path, None)
                        else:
                            seen[path] = sig
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped.")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main():
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Decrypt Evrit (עברית) EPUB books you own into plain EPUB files.",
        add_help=True,
    )
    sub = parser.add_subparsers(dest="command", metavar="command")

    p_setup = sub.add_parser("setup", help="store deviceID + sid (one-time)")
    p_setup.add_argument("--device-id", dest="device_id", help="device UUID")
    p_setup.add_argument("--sid", help="SID (base64 string)")
    p_setup.set_defaults(func=cmd_setup)

    sub.add_parser("list", help="list downloaded books").set_defaults(
        func=cmd_list
    )

    p_watch = sub.add_parser(
        "watch", help="watch the Books folder and auto-decrypt new downloads"
    )
    p_watch.add_argument(
        "--interval", type=int, default=10,
        help="poll interval in seconds (default 10)",
    )
    p_watch.add_argument(
        "--once", action="store_true",
        help="run a single sweep then exit",
    )
    p_watch.add_argument("--output", help=f"output dir (default {OUTPUT_DIR})")
    p_watch.set_defaults(func=cmd_watch)

    p_dec = sub.add_parser("decrypt", help="decrypt a book to a plain EPUB")
    p_dec.add_argument("query", help="book id, title, or filename (substring)")
    p_dec.add_argument("--token", help="per-download token (auto-read if omitted)")
    p_dec.add_argument("--output", help=f"output dir (default {OUTPUT_DIR})")
    p_dec.set_defaults(func=cmd_decrypt)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(0)
    args.func(args)


if __name__ == "__main__":
    main()
