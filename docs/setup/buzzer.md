# Buzzer tunes

Phase 5b. Write short tunes for the Pixhawk buzzer in the browser and choose
which flight events play them.

Open **Settings → Buzzer → Open buzzer editor**, or go straight to `/buzzer`.
Looking around and **Play here** work without signing in; saving, assigning
and **Play on quad** need the dashboard password.

## Writing a tune

1. Pick a tune on the left, or **+ New tune**.
2. Choose a note length (1/16 to a whole note, dotted lengths too) and click
   the grid to place notes. Click a note to remove it. Click a key on the left
   to hear that pitch.
3. **Play here** plays it in the browser as square-wave beeps, timed like the
   Pixhawk plays it (each note sounds for 7/8 of its length).
4. **Play on quad** sends it to the buzzer straight away.
5. **Save tune**. Tunes are written to `config/tunes.yaml` on the Pi; the
   previous version is kept as `tunes.yaml.bak`.

The box under the grid shows the exact text the Pixhawk receives. One
`PLAY_TUNE` message holds 99 characters (roughly 30 to 40 notes). Longer
tunes are fine: the Pi splits them at note boundaries and sends each part when
the one before should finish. Yellow edges on the grid show where a part
starts. If ArduPilot plays one of its own tones in between, it cuts in.

## Assigning tunes to events

The **Events** tab lists each moment the Pi watches for. Pick a tune, or:

* **ArduPilot default** keeps the stock beep (nothing is sent).
* **Silent** (stock events only) sends a tiny rest that cuts the stock tone off.

| Event | How the Pi sees it |
|---|---|
| Pi connected | first heartbeat after the service starts |
| Armed / Disarmed | armed bit in HEARTBEAT |
| Flight mode changed | mode in HEARTBEAT; one tune for any mode or a tune per mode |
| GPS ready | GPS fix goes from below 3D to 3D |
| Takeoff reached height | armed, above 1 m and climbing less than 0.3 m/s for 1.5 s |
| Waypoint reached | MISSION_ITEM_REACHED |
| Mission complete | MISSION_ITEM_REACHED for the last item (the Pi asks for the item count when AUTO starts) |
| Reached home | in RTL, back within 5 m of home after being more than 10 m away |
| Landed | below 0.5 m and steady for 1.5 s after being airborne |

**Play my tunes on the quad** turns all event tunes off at once (the Play
buttons still work). **Quiet while armed** only plays event tunes while
disarmed. Both are on the Settings page too.

## What to expect on ArduCopter 3.6.12

* Any `PLAY_TUNE` stops whatever is playing, so a tune bound to a stock event
  (armed, disarmed, mode change, waypoint, mission complete) replaces the
  stock tone after a short blip of it. The Pixhawk reports arming in its
  heartbeat once a second, so the blip can last up to about a second.
* Warning alarms (low battery, failsafe, vehicle lost, land warning) are never
  touched and restart about 2 s after any tune.
* The Pi puts at most 29 characters in the message's first field: 3.6 copies
  that field with `strncpy` and would read past it at exactly 30.

## Bench test (props off)

1. Deploy: `~/quad_controller/scripts/deploy.sh main`.
2. Open `/buzzer`, sign in, press **Play on quad** on the Valkyries snippet and
   compare it with **Play here**.
3. Assign *Ready chirp* to **Armed** and **Disarmed**, then arm and disarm
   from the RC transmitter. Note how long the stock blip lasts.
4. The **Recently heard** card at the bottom of Events lists each event the Pi
   saw and what it did, which helps when a tune didn't play.
