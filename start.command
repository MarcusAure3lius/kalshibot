#!/bin/bash
# Double-click on Mac. (First time: right-click > Open if macOS warns.)
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null; then
  echo "Python wasn't found. Install it from https://www.python.org/downloads/ and run this again."
  read -p "Press Enter to close."; exit 1
fi
[ -d .venv ] || { echo "First run: setting things up. This takes a minute..."; python3 -m venv .venv; }
source .venv/bin/activate
python updater.py --if-auto
while true; do
  python -m pip install -q --disable-pip-version-check -r requirements.txt
  python app.py
  [ $? -eq 3 ] || break      # 3 = updated from the dashboard, restart with the new code
done
