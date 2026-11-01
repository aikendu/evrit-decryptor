# Evrit EPUB Decryptor

Decrypt ebooks you own from the macOS **Evrit (עברית)** app back into ordinary,
DRM-free EPUB files — for personal backup and reading on any device or app.

> **⚠️ Legal note.** This tool is intended for books you have purchased, for your
> own personal use (backup and interoperability). Do not use it to redistribute
> books. You are responsible for complying with your local laws and the store's
> terms of service.

## How it works

Evrit stores each chapter's `.xhtml` as AES-256-CBC (PKCS#7 padding). The key is:

```
concat = token + deviceID + sid        # 3 strings, no separators, this order
key    = sha256(concat).hexdigest()[:32]   # first 32 hex chars, used as 32 ASCII bytes
```

- `token` — per-download, read automatically from the app's SQLite library.
- `deviceID` and `sid` — per-user secrets from the macOS Keychain (see *Setup*).
- The IV is a fixed constant hardcoded in the app binary.

All decryption happens locally on your Mac; nothing is uploaded anywhere.

## Requirements

- macOS (uses the Evrit app's container layout)
- Python 3.8+
- [pycryptodome](https://pypi.org/project/pycryptodome/)

```bash
python3 -m pip install pycryptodome
```

## Install

```bash
git clone https://github.com/aikendu/evrit-decryptor.git
cd evrit-decryptor
```

## Setup (once)

Store your two Keychain secrets:

```bash
python3 evrit.py setup
```

You will be prompted for:

| Prompt | Where to find it |
|---|---|
| `deviceID` | macOS Keychain item **`evritDeviceID`** (a UUID) |
| `sid` | macOS Keychain item **`evritSIDKey`** (a ~58-char base64 string) |

These are saved to `~/.config/evrit/config.json` (permissions `0600`). They are
**never** embedded in the script and never leave your machine.

## Usage

```bash
python3 evrit.py list                       # books downloaded in the Evrit app
python3 evrit.py decrypt "שם הספר"          # decrypt one -> ~/Documents/Evrit/
python3 evrit.py watch                      # auto-decrypt new downloads (Ctrl-C stops)
```

- `decrypt` matches a book by id, title, or filename (a case-insensitive substring).
- Output EPUBs are written to `~/Documents/Evrit/` (override with `--output DIR`).
- The app's files are never modified; books are copied out and rebuilt.
- `watch` only decrypts a book once its files stop changing, so half-downloaded
  books are skipped safely.

## Run the watcher automatically (optional)

Install a launchd agent so the watcher starts at login and converts new
downloads with zero interaction:

```bash
./contrib/install_service.sh
# ...and to remove it later:
./contrib/uninstall_service.sh
```

Logs are written to `~/.config/evrit/watch.log` (and `.err`).

## Configuration (advanced)

Locations and secrets can be overridden with environment variables:

| Variable | Default |
|---|---|
| `EVRIT_CONTAINER` | `~/Library/Containers/com.yit.evrit/Data/Documents` |
| `EVRIT_CONFIG` | `~/.config/evrit/config.json` |
| `EVRIT_OUTPUT` | `~/Documents/Evrit` |
| `EVRIT_DEVICE_ID`, `EVRIT_SID` | read from the config file |

> **Implementation note:** the Evrit app holds an advisory lock on its SQLite
> library while it is running, which can make ordinary reads block. This tool
> therefore reads the database by copying it to a private temp location first,
> so it works whether or not the app is open.

## License

[MIT](LICENSE)
