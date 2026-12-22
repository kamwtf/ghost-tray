#!/usr/bin/env bash
# Copy the shared files from linux-mint/ (edit them there) to endeavouros/.
# Only setup.sh, README.md and EXPLANATION.md differ between the editions.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
for f in ghost-bridge.js ghost-tray.service requirements.txt; do
  cp "linux-mint/$f" "endeavouros/$f"
done
rm -f endeavouros/ghost_tray/*.py
cp linux-mint/ghost_tray/*.py endeavouros/ghost_tray/
echo "endeavouros/ now matches linux-mint/"
