#!/usr/bin/env bash
# start_server.sh - starts the Smart Box server and shows the address to use in the firmware
cd "$(dirname "$0")"
source .venv/bin/activate
echo "Laptop address(es): $(hostname -I)"
echo "Put the one that belongs to the hotspot into SERVER_IP in the firmware."
uvicorn server:app --host 0.0.0.0 --port 8000 --reload
