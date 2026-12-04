# Cloudflare WARP in proxy mode on the Chronicum VPS

Goal: give `yt-dlp` and the TikTok / Instagram / YouTube pipelines a non-datacenter egress through a local SOCKS5 proxy at `127.0.0.1:40000`, without touching the VPS default route. Inbound SSH (22) and HTTPS (443) stay untouched.

Why proxy mode: WARP in its default "warp" mode creates a full tunnel and replaces the default route, which can cut your SSH session. In `proxy` mode WARP only opens a local SOCKS5 listener and routes nothing else.

Applies to Ubuntu 22.04 / 24.04, amd64. Run as a sudo user. Keep the provider's web console open while doing this.

## 1. Install

```bash
sudo apt-get update && sudo apt-get install -y curl gpg lsb-release
curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg | sudo gpg --yes --dearmor --output /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg
echo "deb [arch=amd64 signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/cloudflare-client.list
sudo apt-get update && sudo apt-get install -y cloudflare-warp
sudo systemctl enable --now warp-svc
```

## 2. Configure: set the mode BEFORE connecting

Command names differ between client versions. Try the new form first, fall back to the old one.

```bash
warp-cli --accept-tos registration new || warp-cli --accept-tos register
warp-cli --accept-tos mode proxy || warp-cli --accept-tos set-mode proxy
warp-cli --accept-tos proxy port 40000 || warp-cli --accept-tos set-proxy-port 40000
warp-cli --accept-tos connect
warp-cli --accept-tos status
```

Never run `connect` while the mode is still the default full-tunnel mode.

## 3. Verify

```bash
ss -ltnp | grep 40000
curl -fsS --max-time 15 --socks5-hostname 127.0.0.1:40000 https://www.cloudflare.com/cdn-cgi/trace | grep -E '^(ip|warp)='
curl -fsS --max-time 15 https://www.cloudflare.com/cdn-cgi/trace | grep -E '^(ip|warp)='
```

Expected: the first trace shows `warp=on`, the second (direct, no proxy) shows `warp=off` and the VPS public IP. The listener must be on `127.0.0.1` only. Do not open 40000 in UFW.

## 4. Wire into Chronicum

In `/opt/chronicum/backend/.env`:

```
MEDIA_PROXY_URL=socks5h://127.0.0.1:40000
```

`socks5h` makes DNS resolve through the proxy. `MEDIA_PROXY_URL` is wired into `yt-dlp` (`proxy` option) and the `httpx` / `curl_cffi` clients in `youtube`, `tiktok`, `instagram`, and `web_reader` pipelines. Use the proxy only for media downloads, not for Groq or Gemini API calls.

Manual test on the VPS:

```bash
/opt/chronicum/.venv/bin/yt-dlp --proxy socks5h://127.0.0.1:40000 --skip-download --print title "<public video url>"
```

## 5. Operations

- Auto start: `warp-svc` is enabled in systemd; `warp-cli status` after reboot should show `Connected`. If not, run `warp-cli connect` again, mode persists.
- If the proxy dies, ingest falls back to errors, not to the datacenter IP, once `MEDIA_PROXY_URL` is set. Watch `journalctl -u chronicum-backend`.
- Instagram login walls are not solved by WARP; use `MEDIA_COOKIES_FILE` (Netscape cookies.txt, outside git).
- Some sites also block WARP ranges; then switch `MEDIA_PROXY_URL` to a residential proxy without changing anything else.

## 6. Rollback

```bash
warp-cli --accept-tos disconnect
sudo systemctl disable --now warp-svc
```

and clear `MEDIA_PROXY_URL` in `.env`, then `sudo systemctl restart chronicum-backend`.
