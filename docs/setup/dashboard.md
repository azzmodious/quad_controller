# Web dashboard (Phase 2, read-only)

The `quad-controller` service (`quadctl run`) serves a browser dashboard on
`127.0.0.1:8000`, which the Cloudflare tunnel publishes as
`https://drone01.<your domain>/` behind Cloudflare Access. It shows:

- the Pi Camera live view with a heads-up overlay (altitude, speed, heading, mode, battery)
- an artificial horizon and a heading tape, smoothed between updates
- link status, heartbeat age, message count and reconnects, plus a banner when the link degrades or drops
- battery gauge, GPS fix and satellites, a map with the flight trail (needs a GPS fix)
- altitude, climb, ground speed, throttle, EKF health, RC channels and the autopilot's messages
- the round-trip time from your browser to the Pi (RTT)

It is read-only: there is no button or route that sends anything to the
Pixhawk. Arming and mode changes come in a later step, behind a login and a
confirm step (see docs/PLAN.md, Phase 2 tasks 2 to 5).

## How it fits together

```
browser ── Cloudflare Access ── tunnel ── :8000 quad-controller (MAVLink link + dashboard)
                                                    └─ /camera/ proxied to :8001 quad-camera
```

The camera runs as its own service so video can never slow down the MAVLink
link. It only switches the camera on while someone is watching; the page stops
the video while its tab is hidden.

## Install (once)

```bash
cd ~/quad_controller && git pull
sudo ./scripts/install_service.sh
```

This installs both systemd services, stops any camera page you started by
hand, and starts them. After that, `scripts/deploy.sh` restarts both.

## Check it

```bash
curl -s localhost:8000/healthz                 # ok
curl -s localhost:8000/api/state | head -c 300  # live telemetry as JSON
curl -s localhost:8000/camera/status.json      # camera service reachable
journalctl -u quad-controller -u quad-camera -n 30 --no-pager
```

Then open `https://drone01.<your domain>/`.

## Settings

In `config/local.yaml`:

```yaml
web:
  enabled: true
  port: 8000
  rate_hz: 10          # updates per second to each browser
  camera_url: "http://127.0.0.1:8001"   # "" hides the camera
```

`quadctl run --no-web` turns the dashboard off for one run; `--web-port` moves it.

## On the laptop against SITL

```bash
./scripts/sitl.sh --background
quadctl run --target sitl        # http://localhost:8000/
```

## Troubleshooting

- **"dashboard could not start on 127.0.0.1:8000"** in the log: something else
  holds port 8000, usually a camera page started by hand before this change.
  `ss -ltnp | grep 8000`, stop it, then `sudo systemctl restart quad-controller`.
  The telemetry link keeps running either way.
- **Camera offline** on the page: `sudo systemctl status quad-camera`.
- **Map says it could not load**: the map library and tiles come from the
  internet (cdnjs and OpenStreetMap) on your browser's side; everything else works without them.
