# Wiring guide page

`/wiring` on the dashboard walks through the Pixhawk wiring one plug at a time,
using the F450 kit layout from [f450-kit.md](../hardware/f450-kit.md). Each step
lights up the port on a Pixhawk diagram and then checks itself against what the
Pixhawk reports:

| Step | Port | How it's confirmed |
| --- | --- | --- |
| Power module | POWER | Battery voltage above 6 V (on USB power alone it reads about 5 V) |
| ESCs | MAIN OUT 1-4 | You confirm the start-up beeps. The [motor wizard](motor-setup.md) checks order and direction. |
| Safety switch | SWITCH | SYS_STATUS motor outputs flip to enabled when you press it |
| Buzzer | BUZZER | The page plays a test tune (sign-in needed); you confirm you heard it |
| GPS + compass | GPS, I2C | GPS seen (a fix isn't needed indoors) and the compass is present |
| RC receiver | RC IN | Roll, pitch, throttle and yaw each move at least 250 us. Live bars, plus the throttle failsafe check (below 975 with the transmitter off). |
| Pi to TELEM2 | TELEM2 | The link runs over `/dev/ttyAMA0` (or `serial0`) with a heartbeat |

Nothing on the page moves a motor. Progress is kept in the browser, so you can
leave and come back. "Skip for now" lets you do the steps in any order; the
Review step shows which were seen by the Pixhawk, confirmed by you, or skipped.

API: `GET /api/wiring` returns the verdict per step; `POST /api/wiring` with
`{"action": "tune"}` plays the test tune and `{"action": "reset"}` restarts the
switch and stick checks.
