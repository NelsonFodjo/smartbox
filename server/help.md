cd ~/smartbox/server
sudo apt install -y python3-venv python3-full
python3 -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt
python check_providers.py