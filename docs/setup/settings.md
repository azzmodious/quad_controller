# Settings page

`https://drone01.<your domain>/settings` (or **Settings** in the dashboard's top bar)
changes configuration values without editing files over SSH. Sign in with the
dashboard password first.

Changes go into `config/local.yaml` on the Pi, the same file you could edit by hand.
Before anything is written, the whole new config is loaded and checked, so a bad value
is refused with a message and the file is left alone. The previous file is kept as
`config/local.yaml.bak`. Comments in `local.yaml` are not kept when the page saves it.

Each setting is tagged:

- **applies now**: takes effect as soon as you save. Motor setup on the real quad,
  the motor test limits, and the log level.
- **after restart**: the link watchdog times, the Pi's heartbeat rate, telemetry
  update rate and recording rate. The page lists what's waiting and has a
  **Restart service** button (only when it runs as the systemd service, and never
  while the quad is armed). Restarting signs you out; the page waits for the service
  to come back, then asks you to sign in again.

Not editable from the browser, on purpose:

- **Allow arming and flight commands on the real quad**
  (`safety.allow_real_aircraft_arming`): stays a file-only switch until the Phase 5
  safety checks pass.
- **Pixhawk connection**: a typo would cut the link you'd need to fix it.
- The dashboard's host, port and password file.

The restart button makes the service exit with code 75; systemd's
`Restart=on-failure` starts it again with the new config about 3 seconds later.
