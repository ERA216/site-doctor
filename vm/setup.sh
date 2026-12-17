# One-time setup of the Site Doctor browser VM (runs inside a Luxor Sandbox session).
# Idempotent: safe to run again on an already prepared VM.
set -e
export DEBIAN_FRONTEND=noninteractive

if ! command -v google-chrome >/dev/null 2>&1; then
  sudo apt-get update -qq
  curl -fsSL -o /tmp/google-chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
  sudo -E apt-get install -y -qq --no-install-recommends /tmp/google-chrome.deb \
    fonts-liberation fonts-dejavu-core fonts-noto-color-emoji
  rm -f /tmp/google-chrome.deb
fi

mkdir -p /home/tenki/probe /home/tenki/www/r
# Empty index pages so the screenshot server never lists other people's runs.
printf '<!doctype html><title>Site Doctor</title>' > /home/tenki/www/index.html
printf '<!doctype html><title>Site Doctor</title>' > /home/tenki/www/r/index.html

cd /home/tenki/probe
if [ ! -d node_modules/playwright-core ]; then
  npm install --silent --no-audit --no-fund playwright-core@1 >/dev/null
fi

sudo install -m 644 /home/tenki/probe/chrome-cdp.service /etc/systemd/system/chrome-cdp.service
sudo install -m 644 /home/tenki/probe/sd-www.service /etc/systemd/system/sd-www.service
sudo systemctl daemon-reload
sudo systemctl enable --now chrome-cdp sd-www >/dev/null 2>&1
sudo systemctl restart chrome-cdp sd-www

for i in $(seq 1 30); do
  curl -fs -o /dev/null http://127.0.0.1:9222/json/version && break
  sleep 1
done
curl -fs -o /dev/null http://127.0.0.1:9222/json/version
curl -fs -o /dev/null http://127.0.0.1:8080/
echo "SETUP_OK $(google-chrome --version)"
