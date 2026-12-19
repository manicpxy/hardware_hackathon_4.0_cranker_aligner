# Firmware and control

`firmware/GlyphC3_ArmIK/` is a single Arduino sketch for the Glyph-C3 (ESP32-C3). It does the following:

- inverse and forward kinematics for the five-servo arm
- smooth, speed-limited motion; every path is checked before it starts
- a Wi-Fi control page with a live view of the arm, served by the board itself
- per-servo pulse calibration, saved to flash
- IR and limit-switch readings, including a raster scan that logs the IR value at each point

| File | Contents |
|---|---|
| `GlyphC3_ArmIK.ino` | Firmware: settings, kinematics, motion, commands, web server |
| `page.h` | The control page (HTML/JS in a string). It needs no internet connection |

## Building and flashing

1. Install the **Arduino IDE** and the **esp32 by Espressif** board package (core 3.x or newer; tested with 4.0.0).
2. Choose these settings:

   | Setting | Value |
   |---|---|
   | Board | ESP32C3 Dev Module |
   | USB CDC On Boot | **Enabled** (required: IO20/IO21 drive servos, not UART) |
   | Serial Monitor | 115200 baud, line ending "Newline" |

3. Open `GlyphC3_ArmIK.ino` and click **Upload**. No extra libraries are needed: WiFi, WebServer, ESPmDNS and Preferences come with the core.

Using `arduino-cli`:

```
arduino-cli compile --fqbn esp32:esp32:esp32c3:CDCOnBoot=cdc firmware/GlyphC3_ArmIK
arduino-cli upload  --fqbn esp32:esp32:esp32c3:CDCOnBoot=cdc -p COM3 firmware/GlyphC3_ArmIK
```

## Wi-Fi

The Wi-Fi settings are at the top of the sketch:

```cpp
const char *STA_SSID = "";              // your network; leave "" to always use the board's own hotspot
const char *STA_PASS = "";
const char *AP_SSID  = "GlyphC3-Arm";
const char *AP_PASS  = "glyphc3-1234";
const char *HOSTNAME = "glypharm";      // http://glypharm.local
```

- **With `STA_SSID` set**, the board tries that network for 10 s. If it joins, open `http://glypharm.local`, or the IP address printed on the Serial Monitor.
- **With `STA_SSID` empty**, the board starts its own hotspot, `GlyphC3-Arm`. Join it and open `http://192.168.4.1`.
- `WIFI` on the serial console prints the current mode and address.

## Safe power-up

The firmware is built so the arm can't be slammed into its own frame by a command.

| Protection | What it does |
|---|---|
| Limp at boot | After every power-on or reset, all five servo pins are held low with no PWM. The pull-downs R2–R6 keep them quiet while the chip boots |
| Pose check before power | `ON` checks that the angles it will power up at form a valid arm pose. Otherwise it refuses |
| One servo at a time | `ON` powers the servos one by one, 600 ms apart, in this order: left crank, right crank, turret, gripper, Z rack. This spreads the start-up current and lets you watch each joint settle |
| Abort any time | `OFF` (or **Limp** on the page) stops the power-up and makes every servo limp. `STOP` stops the sequence and leaves the servos that are already on holding |
| Single-servo bring-up | `ON n` / `OFF n` power one header. The page has an **On/Off** button per servo |
| Output ramp | Every change of pulse is rate-limited at the PWM output: raw pulses, calibration edits, returning from a raw test. Nothing jumps; the servo glides at the `SPEED` deg/s setting. IK paths can use the servo's full speed |
| Path pre-check | Every IK move is checked in ≤ 1 mm steps against the [motion limits](mechanical.md#motion-limits) before anything moves |
| Locked settings | `DIR` and `TYPE` need that servo off; `ROLE` and `DEFAULTS` need all servos off. None of them can run during a power-up |
| Brown-out report | If the board resets from a brown-out, the boot message says so and the servos stay limp |

### Bring-up order

1. Plug in the Glyph-C3 (USB-C) first, then switch on the 6 V servo supply.
2. Move the arm to the [home pose](mechanical.md#home-pose) by hand.
3. First time on a new build: power one servo at a time with `ON 1` … `ON 5` (or the per-servo **On** buttons), checking each joint.
4. After that, press **Power on** on the page, or send `ON`, and watch the five servos come up in turn.
5. Start with small moves: `SPEED 10`, heading 0, then `JOG 5 0` and `JOG 0 5`.

While the servos are off, `S`, `A` and `HOME` only set the angles that `ON` will power up at.

## The control page

| Area | What it does |
|---|---|
| Top view | Live drawing of the cranks, links, turret, jaws and probe. Click a point to move the probe there |
| Power | Power on (one servo at a time), Limp (OFF) and Stop; per-servo On/Off buttons in the servo table |
| Move | Home, XY / jog, Z ±, heading and gripper sliders, Square and Circle demos |
| Servos | Per-servo angle, pulse and a "Set °" box |
| Calibration | One row per servo: role, type, µs at 0/90/180, nudge, direction, limits, raw µs test. Buttons: **Save to board**, **Show code lines**, **Load SERVO_TABLE + CAD geometry** |
| Geometry | Every `GEO` value |
| Points | Teach and go to up to 8 stored poses |
| Console | Send any serial command; shows the reply |

### HTTP API

You can script the arm from a PC with these endpoints:

| Endpoint | Returns |
|---|---|
| `GET /` | The control page |
| `GET /api/cmd?c=<command>` | Runs a command and returns its text reply (URL-encode the command) |
| `GET /api/state` | JSON: servo angles and pulses, `ok`, `x`, `y`, `z`, `psi`, `grip`, queue length `q`, `ir` (mV), `irl` (digital), `lim`, last `msg` |
| `GET /api/config` | JSON: calibration per servo, geometry, taught points, speed |

```
curl "http://glypharm.local/api/cmd?c=XY%2010%2020"
```

## Command reference

Commands work from the Serial Monitor and from the page's console. They aren't case-sensitive, and `n` is the PCB header number, 1–5.

### Power and status

| Command | Effect |
|---|---|
| `ON` | Check the pose, then power the servos one at a time, 600 ms apart |
| `ON n` | Power only header n |
| `OFF` | All servos limp; also aborts a power-up in progress |
| `OFF n` | Only header n limp |
| `STOP` | Stop the current motion (or power-up) and hold position |
| `WHERE` | Servo angles and pulses, probe pose, IR, limit switch, speed |
| `IR` | IR reading (mV and digital) and limit-switch state |
| `WIFI` | Wi-Fi mode and address |
| `HELP` | Command list |

### Moving the probe (millimetres, degrees)

| Command | Effect |
|---|---|
| `HOME` | Go to (0, 0, 0), heading 0, gripper fully open |
| `XY x y` | Move the probe to x, y |
| `JOG dx dy` | Move by dx, dy |
| `Z z` / `DZ dz` | Set Z / change Z (about ±13 mm) |
| `HEAD deg` | Set the gripper heading, holding the probe still |
| `GRIP mm` | Set the jaw opening (≈ 40–128 mm) |
| `MOVE x y z head grip` | All five at once, in a straight line |
| `CHECK x y [head]` | Checks whether a pose is reachable and prints the servo angles |
| `SPEED mm/s [deg/s]` | Path speed (default 30 mm/s, 60 °/s) |

Every move is checked in steps of 1 mm or less **before** it starts. If any point breaks a [motion limit](mechanical.md#motion-limits), the arm doesn't move and the reply says why.

### Patterns and scanning

| Command | Effect |
|---|---|
| `SQUARE [w h]` | Rectangle around the origin (default 80 × 50 mm) |
| `CIRCLE [r]` | Circle around the origin (default r 25 mm) |
| `RASTER w h step [cx cy]` | Back-and-forth grid scan centred on cx, cy (default origin), up to 200 points |

At every point, `RASTER` waits `DWELL` ms (default 150) and then prints one line on serial:

```
PT <x> <y> <IR mV> <IR digital 0|1>
```

Copy these lines into a spreadsheet or script to find the sheet edges. The IR reading changes where the probe crosses an edge.

### Servos directly

| Command | Effect |
|---|---|
| `S n deg` | Move one servo (joint move, checked against the linkage) |
| `A a1 a2 a3 a4 a5` | Move all five (joint move) |
| `PULSE n us` | Send a raw pulse (400–2600 µs) to find the end stops. A powered servo ramps there at `SPEED` deg/s. Any `S`, `A` or `HOME` ramps it back to angle mode |

### Stored points

| Command | Effect |
|---|---|
| `TEACH n` | Store the current pose as point n (1–8) |
| `GOTO n` | Move to point n |
| `POINTS` | List the stored points |

## Gamepad control

[`tools/gamepad_arm.py`](../tools/gamepad_arm.py) drives every joint by hand from a USB gamepad (any XInput / Xbox-compatible pad) through the board's USB serial port. Hold a control to move a joint, release it to stop.

| Control | Header | Joint |
|---|---|---|
| D-pad right / left | S1 | Gripper claw |
| D-pad up / down | S2 | Probe (10 °/s) |
| Y / X | S3 + S4 | Both shoulders together, same direction (angles up / down) |
| A / B | S3 + S4 | Both shoulders in opposite directions (S3 up, S4 down / S3 down, S4 up) |
| RT / LT | S5 | Claw rotation |
| BACK | all | Stop and go limp |

A shoulder button moves only when both shoulders can take the step, so the pair stays matched at a limit.

While it runs, a window plots the IR sensor live: the analog voltage on IO3 in mV and the digital output on IO5, over the last 15 seconds, with the current reading and the min/max. The samples come over the same serial link (`PLOT 50`), so no Wi-Fi is needed. Close the window to quit; `--no-graph` runs without it.

```powershell
python -m pip install pyserial
python tools\gamepad_arm.py
```

Close the Arduino Serial Monitor first, since only one program can hold the port. The script finds the Glyph-C3 by its USB ID, or takes `--port COMx`.

| Behaviour | Detail |
|---|---|
| Slow, even motion | 5 °/s by default (`--speed`), the probe 10 °/s (`--probe-speed`), sent as small `S n deg` steps ten times a second. The board's servo speed is set to match while the script runs and restored on exit |
| Starts where the arm is | At launch it reads `STATUS` (or `WHERE`) and continues from each powered servo's current angle. Nothing moves until a control is pressed |
| Start pose | Servos that are still limp power up directly at the start pose, S1 10°, S2 36°, S3 89°, S4 90°, S5 90° (`START_ANGLES` in the script) |
| Angle limits | Never below 5°; shoulders held to 45–135°. Change one with `--range n lo hi` |
| Board checks stay active | Every step is an ordinary command, so the firmware's own limits apply. A refused step pauses that control until it is released |

`--dry-run` prints the commands without a board, which is useful for checking the controller.

## Calibration

Each servo has its own line in `SERVO_TABLE` at the top of the sketch:

```cpp
const ServoLine SERVO_TABLE[NCH] = {
  //            role     type      us@0   us@90  us@180  dir  min  max
  /* S1 IO10 */ {R_LEFT,  T_MG995,  500,  1500,  2500,  +1,   0, 180},
  /* S2 IO6  */ {R_RIGHT, T_MG995,  500,  1500,  2500,  +1,   0, 180},
  /* S3 IO7  */ {R_YAW,   T_MG995,  500,  1500,  2500,  +1,   0, 180},
  /* S4 IO20 */ {R_Z,     T_MG90S,  500,  1450,  2400,  +1,   0, 180},
  /* S5 IO21 */ {R_GRIP,  T_MG995,  500,  1500,  2500,  +1,   0, 180},
};
```

| Column | Meaning |
|---|---|
| role | What the servo drives: `R_LEFT`, `R_RIGHT`, `R_YAW`, `R_Z`, `R_GRIP` |
| type | `T_MG995` (default 500 / 1500 / 2500 µs) or `T_MG90S` (500 / 1450 / 2400 µs) |
| us@0, us@90, us@180 | Pulse width for 0°, 90° and 180°. The angle-to-pulse map is linear between these points, so the two halves can have different slopes |
| dir | `+1` normal, `-1` mirrored (180 − angle) |
| min, max | Soft end stops in degrees. Targets outside them are refused |

PWM runs at 50 Hz with 14-bit resolution for both servo types.

### Calibrating a servo

1. **Power on with the horn free to move.**
2. **Find the end stops:** send `PULSE n us` and raise or lower `us` until the servo just stops at each end. Back off a little.
3. **Centre it:** send `S n 90`, then nudge until the joint is exactly at its home position. Use `NUDGE n ±us` (moves all three points) or `CENTER n us` (sets the 90° pulse and shifts the others with it).
4. **Set the ends** for 0° and 180°: `P0 n us`, `P180 n us`, or all three at once with `PULSES n us0 us90 us180`.
5. **Set the direction:** with that servo off (`OFF n`), `DIR n -1` mirrors it so the joint turns the same way as the model. Then `ON n`.
6. **Set the limits:** `LIMITS n lo hi`.
7. **Save:** `SAVE` writes everything to flash.
8. **Copy it into the code:** `CAL` (or **Show code lines** on the page) prints the current values as `SERVO_TABLE` lines, ready to paste back into the sketch.

The same controls are in the page's calibration table.

| Command | Effect |
|---|---|
| `CAL` | Print the current calibration as paste-ready `SERVO_TABLE` lines |
| `P0 n us` / `P90 n us` / `P180 n us` | Set one calibration point |
| `PULSES n us0 us90 us180` | Set all three |
| `NUDGE n ±us` | Shift all three points |
| `CENTER n us` | Set the 90° pulse and shift the others by the same amount |
| `DIR n 1\|-1` | Normal or mirrored (servo n must be off) |
| `LIMITS n lo hi` | Soft end stops (°) |
| `TYPE n MG995\|MG90S` | Change the servo type and load that type's default pulses (servo n must be off) |
| `ROLE n LEFT\|RIGHT\|YAW\|Z\|GRIP` | Give header n a role. It swaps with the header that had that role. Servos must be OFF |
| `SAVE` | Save calibration, geometry and speed to flash |
| `DEFAULTS` | Reload `SERVO_TABLE` and the CAD geometry. Servos must be OFF |

**Where the settings come from at boot:** the board loads the saved settings from flash. If you edit `SERVO_TABLE` and upload, the board detects the change (via a checksum of the table) and uses the new table instead of the old saved values.

## Geometry (`GEO`)

`GEO` with no arguments lists every value, and `GEO key value` changes one. Changes are checked, and a value that leaves no valid home pose is refused. Send `SAVE` to keep a change.

| Key | Default | Meaning |
|---|---|---|
| `D` | 25 | Distance between the crank servo shafts (mm) |
| `L1` | 89 | Crank length (mm) |
| `L2` | 89 | Distal link length (mm) |
| `E` | 20 | Turret axis distance back from the tip pin, along the left link (mm) |
| `ZL`, `ZR` | 135, 45 | Left and right crank angle from +X when the servo is at 90° |
| `OU`, `OV` | −31.91, −10.32 | Probe offset from the turret axis, in the turret frame (mm) |
| `JAW` | 150 | Jaw axis angle relative to the left link at home (°) |
| `BAR`, `LNK`, `PAD` | 32, 48, 16 | Gripper half-bar, link length, jaw pad offset (mm) |
| `PR` | 8.25 | Z pinion pitch radius (mm) |
| `LMIN`, `RMAX`, `GAP` | 62, 118, 10 | Crank clearance limits (°) |
| `LAMIN`, `LAMAX` | 20, 160 | Allowed angle between the distal links (°) |
| `DWELL` | 150 | Raster settle time before each IR reading (ms) |

## How the kinematics work

**Forward** (servo angles to pose):

1. The two crank angles give the elbow positions.
2. The tip pin is where two circles of radius L2 around the elbows cross, taking the elbows-out solution.
3. The left link's direction gives the turret axis (E back from the tip) and the carriage angle.
4. Turret angle + carriage angle gives the heading.
5. Rotating the probe offset (OU, OV) by that heading gives the probe position.

**Inverse** (pose to servo angles):

1. From the probe target and heading, take away the rotated probe offset to get the turret axis target T.
2. Solve the left crank so that its elbow sits L2 − E from T. Extend that line to get the tip pin P.
3. Solve the right crank so that its elbow sits L2 from P.
4. Turret servo = 90° + (wanted heading − left link angle), wrapped into range.
5. Z servo = 90° + z / PR, in degrees.
6. Gripper servo = the bar angle for the wanted opening. It stays on the side of 90° it is already on, so the jaws never swing through.

**Motion:**

- Each path is cut into segments.
- Every 20 ms the firmware moves along the current segment at `SPEED`, solves the IK, and writes the pulses.
- Each servo's step is also capped by its type: 200 °/s for the MG995 and 300 °/s for the MG90S.
