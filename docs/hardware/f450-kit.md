# Hawk's Work F450 kit: build and wiring notes

Our notes from the Hawk's Work *F450 Quick Start Guide Book*, rewritten for this
project. The vendor's page has the full wiring picture and the build videos:
<https://www.hawks-work.com/pages/f450_guide_book>. We don't copy their images
into this (public) repo, so open that page when you want the picture.

Where the vendor's steps overlap with something this project does better (motor
test, ESC calibration, Pi link), this page points at our version.

## What's in the kit

| Group | Part | Spec |
| --- | --- | --- |
| Frame | F450 frame (glass fibre, 450 mm wheelbase) | Pre-soldered or standard power board. Pre-soldered only needs the XT60 plugs connected. |
| Frame | Landing skid (plastic) | Only needed if you carry something under the frame. |
| Power | 4 x brushless motor | 2212 920KV or 2213 935KV |
| Power | 4 x ESC | 20 A. Some versions have no BEC, which is fine: nothing draws from it. |
| Power | 4 x prop | 9450 self-tightening |
| Power | Battery | 3S 11.1 V LiPo, 4200 mAh |
| Power | Voltage tester | Plugs into the balance lead, beeps on low cells |
| Flight control | Pixhawk 2.4.8 | With 4 GB SD card, safety switch, buzzer and leads |
| Flight control | GPS | M8N with compass, on a foldable bracket |
| Flight control | Power module | 5 V 2 A BEC for the Pixhawk, plus voltage and current sensing |
| Flight control | Vibration damping plate | Under the Pixhawk |
| RC | Transmitter | FlySky FS-i6X |
| RC | Receiver | FlySky FS-iA6B |

All-up weight is about 1.1 kg; max take-off weight about 1.8 kg.

## Wiring: what plugs into the Pixhawk

This is the kit's wiring diagram as a table, with our own additions in bold.

| Thing | Pixhawk port | Notes |
| --- | --- | --- |
| ESC 1-4 signal leads | **MAIN OUT 1-4** | Signal (white/yellow) on the top row, ground at the bottom. ESC *n* goes to MAIN OUT *n*. |
| Power module | **POWER** (6-pin) | Battery XT60 goes into the power module, the power module's XT60 goes to the frame's power board. |
| Safety switch | **SWITCH** | |
| Buzzer | **BUZZER** | Our event tunes (Phase 5b) play through this. |
| GPS | **GPS** (6-pin) | |
| Compass (on the GPS puck) | **I2C** (4-pin) | Mount the puck on the mast, arrow pointing forward. |
| RC receiver (FS-iA6B) | **RC IN** | One 3-wire servo lead, PPM mode (see RC setup below). |
| Telemetry radio | **TELEM1** | Optional; the kit's ground-station radio. |
| **Raspberry Pi 5 (ours)** | **TELEM2** | 3 wires only, no 5 V. See [wiring.md](wiring.md). During development the Pi uses USB instead. |
| **Pi peripherals (ours)** | Pi, not Pixhawk | Pi camera, LiDAR, extra IMU and the egg dropper connect to the Pi. |

Power path: battery to power module to power board to the 4 ESCs to the motors.
The Pi needs its **own 5 V 5 A BEC** off the battery; the Pixhawk's power module
can't run a Pi 5.

## Frame build order

1. Red arms at the front, white arms at the back.
2. Pixhawk on the top plate (on the damping plate, arrow forward), battery in the
   middle, payload at the bottom.
3. Motor directions: motors 1 and 2 are **CCW**, motors 3 and 4 are **CW**
   (ArduCopter Quad X: 1 front-right, 2 back-left, 3 front-left, 4 back-right).
   The kit's frame drawing numbers the arms in a way that's easy to misread, so
   let the [motor setup wizard](../setup/motor-setup.md) confirm the order.
4. Motor to ESC: connect the 3 bullet wires in any order. If a motor spins the
   wrong way, swap any 2 of the 3. The motor wizard tells you which motor.
5. Fix everything down and tie wires away from the props.

Build videos 1-6 on the vendor page cover motors, plates, damping bracket, ESCs,
GPS mast and the rest.

## RC setup (FS-i6X)

Long-press OK to enter menus; long-press CANCEL to save and exit.

1. **Reverse channel 2 (pitch).** Functions setup > Reverse > Ch 2. Only pitch is
   reversed.
2. **PPM output.** System setup > RX setup > Output mode > PPM.
3. **Aux switches on.** System setup > Aux switches: SwA, SwB, SwC, SwD ON, channels 8.
4. **Aux channel mapping.** Functions setup > Aux channels: CH5 = SwC (flight
   mode), CH7 = SwA (RTL), others None.
5. **Throttle failsafe** (three menu visits):
   - Functions setup > End points > Ch 3: throttle at minimum, change 100% to 120%.
   - System setup > RX setup > Failsafe > Ch 3 ON, throttle at minimum, save.
   - Back to End points > Ch 3: change 120% back to 100%.
   - Check: with the transmitter off, the Pixhawk should see radio 3 below 975.
     That makes it trigger its radio failsafe (RTL) on signal loss.

Bind transmitter and receiver per video 8 on the vendor page.

## Pixhawk calibration (Mission Planner)

The vendor uses Mission Planner over micro USB; QGroundControl isn't recommended
for the 2.4.8. Our planned calibration wizard (Phase 4) will cover these from the
dashboard, but until then:

1. Frame type (Quad, X).
2. Accelerometer.
3. Compass.
4. Radio (pitch reversed only).
5. Flight modes on CH5.
6. Failsafe (radio failsafe to RTL).
7. CH7 option = RTL.

### Motor test and ESC calibration

The vendor's motor test and ESC calibration steps are replaced by our
[motor setup wizard](../setup/motor-setup.md) (props off). For reference, the
kit's manual ESC calibration is:

1. Transmitter on, throttle to the top, plug in the battery, wait for reboot.
2. Unplug, plug in again, wait for reboot.
3. Hold the safety switch 2 s (one long tone), pull throttle to the bottom (two
   short and one long tone, or a tune). Done.

### Arm check

Reboot, hold the safety switch 2 s until solid, then hold the left stick
down-right for about 3 s to arm. If it won't arm, read the pre-arm message (our
dashboard shows it in the status log).

## Battery

- Charge about 6 h on the USB charger: red = charging, green = full.
- Voltage tester on the balance lead (black wire on the left) shows total and per-cell.
- Cell range 4.2 V to 2.5 V. **Stop flying at 3.5 V per cell.**
- Storage: 3.8 to 3.9 V per cell.
- Mount with Velcro tape on the bottom plate plus a strap.

## First flight (vendor's sequence)

1. Props: motors 1 and 2 get the **silver-capped** props, 3 and 4 the
   **black-capped** ones.
2. Transmitter on, battery in, wait for GPS lock (LED blinks green).
3. Safety switch on, arm (left stick down-right, 3 s).
4. Fly in **Loiter** to start (CH5 switch).
5. Land with the sticks, or RTL on CH7 (only with a good GPS fix and a clear path home).
6. Disarm (left stick down-left, 3 s), safety off, unplug battery, transmitter off last.

Before our first flight the Pi moves from USB to TELEM2: see [wiring.md](wiring.md).

The dashboard has a step-by-step version of this wiring, with each plug checked
live: see [wiring guide page](../setup/wiring-guide.md).
