# Motor setup wizard (Phase 4)

`https://drone01.<your domain>/motors` (or **Motor setup** in the dashboard's top bar)
walks through getting the motors right, one step per screen:

1. **Frame.** Reads `FRAME_CLASS` / `FRAME_TYPE` and draws the quad from above: each
   motor's letter, position, output pin and expected spin direction. Quad X, Quad +
   and Quad H are supported.
2. **Safety check.** Tick "props off" and "I'm standing at the quad", and the page
   checks the rest itself (link, disarmed, battery voltage, signed in). Slide to
   confirm. The confirmation lasts 15 minutes.
3. **ESC calibration** (skippable). Uses ArduCopter's automatic mode
   (`ESC_CALIBRATION = 3`), so you never touch the throttle stick. The page asks how
   the Pixhawk is powered, because the order of steps differs:
   - **USB from the Pi** (bench): unplug the battery, press Start (the Pixhawk
     reboots into calibration and the link drops), plug the battery in, press the
     safety button. Full throttle for 5 s, then low, and the ESCs beep. Then unplug
     the battery and unplug and replug the Pixhawk's USB cable.
   - **Flight battery** (TELEM2 wiring): press Start, unplug and replug the battery,
     press the safety button, then power cycle once more.
   When the link comes back the page checks `ESC_CALIBRATION` cleared itself and
   records the date for this drone. If the link comes back *before* you press the
   safety button, ArduCopter skipped calibration, which it does when the radio is
   not calibrated.
4. **Test speed.** Each motor ramps up 1% per second; press "It's spinning smoothly
   now" when it does. The suggested test speed is the slowest motor + 2%. Or just
   set the slider. Saved per drone.
5. **Motor order.** Spins one motor at a time (A, B, C, D clockwise from the front
   right; front first on a + frame) and you tap the motor that turned. A mismatch
   offers **Fix in software**, which swaps two `SERVOn_FUNCTION` values, or moving
   the signal leads yourself.
6. **Spin direction.** Spin, then pick clockwise or counter-clockwise. A wrong one
   shows how to swap two of the three motor wires (the Pixhawk can't reverse a
   standard PWM ESC).
7. **Review.** What was checked, every parameter that changed (with **Undo**), and
   suggested `MOT_SPIN_ARM` / `MOT_SPIN_MIN` from the measured start speeds, applied
   only if you press **Apply these**.

The red **STOP ALL MOTORS** button (or the Esc key) works on every screen, signed in
or not. Each spin also has its own timeout on the Pixhawk (at most 3 s), so a closed
tab or a dropped connection can't leave a motor running.

## Turning it on for the real quad

Against SITL it always works. For the real aircraft, open **Settings** in the
dashboard and turn on **Allow motor setup on the real quad**. It applies straight
away, no restart. (It's `safety.allow_motor_test: true` in `config/local.yaml` if
you'd rather edit the file; see [settings.md](settings.md).)

This only enables the motor setup page; arming and flight commands stay locked until
Phase 5. The limits (highest test throttle, longest spin) are on the Settings page
too.

Before each session:

- Props **off**. Quad on the bench, ideally strapped down.
- Battery in (the ESCs need power), except where the ESC calibration screen says otherwise.
- Press the Pixhawk's safety button until it's solid red, or ArduCopter refuses motor tests
  ("Motor Test: Safety switch").
- The radio must be calibrated, or ArduCopter refuses ("Motor Test: RC not calibrated").

While a motor test runs, ArduCopter reports itself as armed; the page shows
**MOTOR TEST** instead of **ARMED** then.

## What's underneath

- `MAV_CMD_DO_MOTOR_TEST` with throttle type percent (whole percent of the
  `MOT_PWM_MIN..MAX` range) and a timeout. Stop is the same command at 0% with a 0 s
  timeout. Checked against the ArduCopter 3.6.12 source.
- Output order: `SERVOn_FUNCTION` 33..36 = Motor1..Motor4. ArduCopter applies a change
  within about a second while disarmed.
- Per-drone notes (ESC calibration date, test speed, motor start speeds) are kept in
  `~/.local/state/quad_controller/motor_setup.json`, keyed by the Pixhawk's hardware id.
- Tests: `tests/test_motors.py` (fake autopilot) and `tests/sitl/test_sitl_motors.py`,
  which spins every motor in SITL and checks the right output channel moved, then swaps
  two outputs and undoes it.
