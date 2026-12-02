# Evrit (עברית) EPUB Decryptor

Create personal, DRM-free backups of **e-vrit / עברית** ebooks you own — as clean,
standard EPUB files — for reading on any device/app. Works two ways:

* **Online (any OS)** — log in to the e-vrit API with your email + password and
  fetch + decrypt any book on your shelf. No macOS app needed.
* **Offline (macOS)** — decrypt books **already downloaded** by the macOS Evrit
  app, straight from its container. Zero network, zero credentials.

> **⚠️ Legal note.** For books you have **purchased**, for personal backup and
> interoperability. Don't redistribute books. You are responsible for complying
> with your local laws and the e-vrit terms of service.

## How it works (one unified recipe)

Every chapter `.xhtml` is AES-256-CBC (PKCS#7). Key:

```
concat = token + deviceSerial + rosetaKey      # no separators, this order
key    = SHA256(concat).hexdigest()[:32]       # first 32 hex chars, as 32 ASCII bytes
cipher = AES-256-CBC + PKCS7, fixed IV = 722040121a03e922d9c11b22008d1504
```

* `token` — **per-download** (offline: read from the app's SQLite DB; online:
  returned by the API's `GetBook`).
* `deviceSerial` — your device serial. Online you can reuse your phone's serial
  or auto-generate + pin one (`--random-device`).
* `rosetaKey` — a **global, versioned salt** served by e-vrit's Firebase, **the
  same for every user** (in the macOS app's Keychain it's the `evritSIDKey`
  item). Auto-fetched; a known value is also bundled as fallback, so **new users
  don't need to dig secrets out of anything** — online mode just needs a login.

Embedded fonts are de-obfuscated (standard IDPF-2008) and `META-INF/encryption.xml`
is dropped, yielding a standards-compliant EPUB.

## Requirements

* Python 3.8+
* [pycryptodome](https://pypi.org/project/pycryptodome/) — `python3 -m pip install pycryptodome`
* (optional, macOS offline mode only) the Evrit app installed

## Install

```bash
git clone https://github.com/aikendu/evrit-decryptor.git
cd evrit-decryptor
```

## Online mode (any OS)

```bash
python3 evrit.py login --email you@example.com --random-device   # one-time
python3 evrit.py list --online                                   # your shelf
python3 evrit.py fetch 15376                                     # by product id
python3 evrit.py fetch "שם הספר" --fix-rtl                       # or by title
```

`login` caches your JWT + pinned device serial + rosetaKey in
`~/.config/evrit/config.json` (mode `600`). Access tokens last ~1 hour; re-run
`login` when they expire. `--random-device` registers exactly one throwaway
device (use `--device <your phone's serial>` to avoid using a device slot).

## Offline mode (macOS app)

```bash
python3 evrit.py setup                     # once: enter your deviceSerial
python3 evrit.py list                      # books downloaded in the app
python3 evrit.py decrypt "24 קסמים"        # -> ~/Documents/Evrit/
python3 evrit.py watch                     # auto-decrypt new local downloads
```

## Run the offline watcher automatically

```bash
./contrib/install_service.sh        # launchd agent, starts at login
./contrib/uninstall_service.sh      # remove it
```

Logs: `~/.config/evrit/watch.log` (+ `.err`).

## Configuration (advanced)

| Variable | Default |
|---|---|
| `EVRIT_CONTAINER` | `~/Library/Containers/com.yit.evrit/Data/Documents` |
| `EVRIT_CONFIG` | `~/.config/evrit/config.json` |
| `EVRIT_OUTPUT` | `~/Documents/Evrit` |
| `EVRIT_EMAIL` | — |
| `EVRIT_DEVICE_SERIAL` | (from config) |

> Note: the Evrit app holds an advisory lock on its SQLite DB while running, so
> the offline path reads the DB via a private copy — it works whether or not the
> app is open.

## License

[MIT](LICENSE)
