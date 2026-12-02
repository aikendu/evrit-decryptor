#!/bin/bash
# Bigme / Android e-reader (Termux) setup for evrit-decryptor — ONLINE mode.
# Run this inside Termux. Requires only an internet connection on the device.
set -e

REPO="https://raw.githubusercontent.com/aikendu/evrit-decryptor/master"

echo ">> setting up Termux storage (for saving EPUBs to Downloads) ..."
yes | termux-setup-storage 2>/dev/null || true

echo ">> updating packages + installing Python ..."
pkg update -y
pkg install -y python openssl-tool

echo ">> installing pycryptodome ..."
pip install --upgrade pip >/dev/null
pip install --quiet pycryptodome

echo ">> downloading evrit.py ..."
curl -fsSL "$REPO/evrit.py" -o "$HOME/evrit.py"
chmod +x "$HOME/evrit.py"

echo
echo "DONE. Point your e-reader's reader app at Downloads/Evrit for the EPUBs."
echo "First run (log in with your e-vrit email/password; --random-device is fine):"
echo "   python evrit.py login --email you@example.com --random-device"
echo "Then, whenever you want a book:"
echo "   python evrit.py list --online"
echo "   python evrit.py fetch \"<title>\" --out ~/storage/downloads/Evrit"
