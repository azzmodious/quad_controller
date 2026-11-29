# Web dashboard (Phase 2)

The `quad-controller` service (`quadctl run`) serves a browser dashboard on
`127.0.0.1:8000`, which the Cloudflare tunnel publishes as
`https://drone01.<your domain>/` behind Cloudflare Access. It shows:

- the Pi Camera live view with a heads-up overlay (altitude, speed, heading, mode, battery)
- an artificial horizon and a heading tape, smoothed between updates
- link status, heartbeat age, message count and reconnects, plus a banner when the link degrades or drops
- battery gauge, GPS fix and satellites, a map with the flight trail (needs a GPS fix)
- altitude, climb, ground speed, throttle, EKF health, RC channels and the autopilot's messages
- the round-trip time from your browser to the Pi (RTT)

**Motor setup** in the top bar opens the Phase 4 motor wizard: see
[motor-setup.md](motor-setup.md). **Settings** changes configuration values from
the browser: see [settings.md](settings.md).

Watching needs no login. Sending commands needs the dashboard password, and
commands only work against the simulator until Phase 5 passes (see below).

## Commands (simulator only for now)

The **Control** card can take off, return to launch (RTL), land, disarm, arm
and change mode. Everything goes through ArduPilot flight modes, so the RC
transmitter's mode switch can always take over.

- **Take off** switches to GUIDED, arms and climbs to the height you set. It
  needs a slide-to-confirm, like **arm** and switching to **GUIDED**.
- **Return to launch**, **Land** and **Disarm** are single taps: they make the
  aircraft safer. ArduCopter refuses to disarm in the air.
- If the autopilot refuses (for example a pre-arm check), the card shows its
  reason, e.g. "Autopilot says: PreArm: GPS not healthy".

Safety gate: commands are allowed when the service talks to SITL over the
network. On the real aircraft the card says **Locked** and the server refuses
every command, unless `safety.allow_real_aircraft_arming` is true. Leave that
false until Phase 5 (failsafes) passes.

### Set the password (once)

```bash
~/quad_controller/.venv/bin/quadctl set-password
```

It stores an scrypt hash in `~/.config/quad_controller/dashboard_password`
(only your user can read it). Then **Sign in** on the page. A session lasts
12 hours; restarting the service signs everyone out. Five wrong passwords
lock sign-in for a minute. Cloudflare Access still guards the whole page first.

### Fly the simulator from the dashboard, on the Pi

```bash
~/quad_controller/scripts/sim.sh --build    # once, 15-30 minutes
~/quad_controller/scripts/sim.sh            # Ctrl+C switches back to the real quad
```

`sim.sh` stops the real quad's service, starts ArduCopter SITL over ArduPilot's
test field in Australia, and serves the same dashboard on it. Sign in, slide
to take off, watch it climb on the map and horizon, then press Return to
launch. Ctrl+C (or closing the SSH tab) stops the simulator and starts the
real quad's service again.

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
