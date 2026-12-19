"""Drive all five arm servos from an Xbox-style gamepad (EvoFox shows up as one).

Hold to move, release to stop. Every servo moves at 5 deg/s (--speed).

    Left side of the pad
      D-pad up / down      S2  probe
      D-pad right / left   S1  gripper claw
    Right side of the pad
      Y / A                S3  shoulder
      B / X                S4  shoulder
    Triggers
      RT / LT              S5  claw rotation
    START                  arm firmware only: power all five, one at a time
    BACK                   stop / all servos limp

Start angles: S1 10, S2 36, S3 89, S4 90, S5 90. If the board reports where its
powered servos are, those values are used instead, so the first step is tiny.
Nothing moves until you press a control, and every step is 0.5 deg.

Works with GlyphC3_ServoTest ("S n deg", "STATUS") and GlyphC3_ArmIK ("S n deg",
"WHERE"). Close the Arduino Serial Monitor first: only one program can use the port.

    python gamepad_arm.py                      # auto-detects the board
    python gamepad_arm.py --range 3 60 120     # change one servo's allowed range
    python gamepad_arm.py --dry-run            # print commands, no board needed
"""

import argparse
import ctypes
import re
import sys
import time

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("The 'serial' module is missing for this Python. Install it with:\n"
             f'  "{sys.executable}" -m pip install pyserial')

# ---------------------------------------------------------------- arm setup
START_ANGLES = {1: 10.0, 2: 36.0, 3: 89.0, 4: 90.0, 5: 90.0}
# Angles the script will ever send. Nothing goes below 5 deg. Change with --range.
DEFAULT_RANGE = {1: (5, 175), 2: (5, 175), 3: (45, 135), 4: (45, 135), 5: (5, 175)}

# ---------------------------------------------------------------- gamepad (XInput)
DPAD_UP, DPAD_DOWN, DPAD_LEFT, DPAD_RIGHT = 0x0001, 0x0002, 0x0004, 0x0008
BTN_START, BTN_BACK = 0x0010, 0x0020
BTN_A, BTN_B, BTN_X, BTN_Y = 0x1000, 0x2000, 0x4000, 0x8000
TRIG_LT, TRIG_RT = 0x10000, 0x20000      # virtual bits for the analog triggers
TRIGGER_THRESHOLD = 40                    # 0..255; ignore a resting trigger

# servo: (control that moves it up, control that moves it down, name)
CONTROLS = {
    1: (DPAD_RIGHT, DPAD_LEFT, "gripper claw"),
    2: (DPAD_UP, DPAD_DOWN, "probe"),
    3: (BTN_Y, BTN_A, "shoulder"),
    4: (BTN_B, BTN_X, "shoulder"),
    5: (TRIG_RT, TRIG_LT, "claw rotation"),
}
POWER_ORDER = (3, 4, 1, 2, 5)


class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
                ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
                ("sThumbRY", ctypes.c_short)]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_uint), ("Gamepad", XINPUT_GAMEPAD)]


def load_xinput():
    for name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
        try:
            return ctypes.windll.LoadLibrary(name)
        except OSError:
            pass
    sys.exit("XInput not found (this script needs Windows).")


def find_pad(xi):
    st = XINPUT_STATE()
    for i in range(4):
        if xi.XInputGetState(i, ctypes.byref(st)) == 0:
            return i
    return None


def read_buttons(xi, idx):
    """Button bits, with the two triggers folded in as TRIG_LT / TRIG_RT."""
    st = XINPUT_STATE()
    if xi.XInputGetState(idx, ctypes.byref(st)) != 0:
        return None                      # controller unplugged
    g = st.Gamepad
    b = g.wButtons
    if g.bLeftTrigger >= TRIGGER_THRESHOLD:
        b |= TRIG_LT
    if g.bRightTrigger >= TRIGGER_THRESHOLD:
        b |= TRIG_RT
    return b


# ---------------------------------------------------------------- board link
class Board:
    def __init__(self, port, dry):
        self.ser = None
        self.buf = ""
        if dry:
            return
        self.ser = serial.Serial()
        self.ser.port, self.ser.baudrate, self.ser.timeout = port, 115200, 0
        self.ser.dtr = False             # keep DTR/RTS low so opening the port
        self.ser.rts = False             # does not reset the ESP32-C3
        self.ser.open()

    def send(self, line):
        print(f"  > {line}")
        if self.ser:
            self.ser.write((line + "\n").encode())

    def lines(self):
        """Complete reply lines received so far."""
        if not self.ser:
            return []
        self.buf += self.ser.read(4096).decode(errors="replace")
        *done, self.buf = self.buf.split("\n")
        return [l.strip() for l in done if l.strip()]

    def ask(self, line, wait=0.6):
        self.send(line)
        out, t0 = [], time.time()
        while time.time() - t0 < wait:
            out += self.lines()
            time.sleep(0.02)
        for l in out:
            print(f"  < {l}")
        return out


def find_port():
    for p in list_ports.comports():
        if p.vid == 0x303A:              # Espressif USB
            return p.device
    return None


def probe_board(board):
    """Work out which firmware is running and where its powered servos are.

    Returns (firmware, {servo: angle} for powered servos, {servo: speed},
    {servo: (min_us, max_us, trim)} for limp servos).
    """
    # GlyphC3_ServoTest:
    #   "S1 IO10 ATT pos=  10.0 tgt=  10.0 us=1611 range=500-2500 lim=0-180 trim=+0.0 speed=180"
    on, speed, limp = {}, {}, {}
    for l in board.ask("STATUS"):
        m = re.match(r"S([1-5])\s+IO\d+\s+(ATT|---)\s+pos=\s*(-?[\d.]+).*range=(\d+)-(\d+)"
                     r".*trim=([-+]?[\d.]+)\s+speed=(\d+)", l.strip())
        if m:
            n = int(m.group(1))
            speed[n] = float(m.group(7))
            if m.group(2) == "ATT":
                on[n] = float(m.group(3))
            else:
                limp[n] = (int(m.group(4)), int(m.group(5)), float(m.group(6)))
    if speed:
        return "servotest", on, speed, limp
    # GlyphC3_ArmIK:  "S3 IO7  yaw  MG995  90.0 deg 1500 us (limp)"
    for l in board.ask("WHERE"):
        m = re.match(r"S([1-5])\s+IO\d+.*?(-?\d+(?:\.\d+)?) deg.*?us\s*(\(limp\))?", l.strip())
        if m:
            speed[int(m.group(1))] = 0
            if not m.group(3):
                on[int(m.group(1))] = float(m.group(2))
    if speed:
        return "armik", on, {}, {}
    return "unknown", {}, {}, {}


# ---------------------------------------------------------------- main loop
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial port (default: auto-detect the Glyph-C3)")
    ap.add_argument("--speed", type=float, default=5.0, help="deg/s while a control is held (default 5)")
    ap.add_argument("--range", nargs=3, type=float, action="append", metavar=("N", "LO", "HI"),
                    help="allowed angles for servo N (repeatable), e.g. --range 3 60 120")
    ap.add_argument("--dry-run", action="store_true", help="no board: just print the commands")
    a = ap.parse_args()

    rng = dict(DEFAULT_RANGE)
    for n, lo, hi in a.range or []:
        if int(n) not in rng or lo > hi:
            sys.exit(f"Bad --range {n:g} {lo:g} {hi:g}")
        rng[int(n)] = (lo, hi)

    xi = load_xinput()
    pad = find_pad(xi)
    if pad is None:
        sys.exit("No controller found. Plug it in (it shows as 'Xbox 360 Controller').")
    print(f"Controller found on slot {pad}.")

    port = a.port or (None if a.dry_run else find_port())
    if not a.dry_run and not port:
        sys.exit("Glyph-C3 not found. Pass --port COMx.")
    try:
        board = Board(port, a.dry_run)
    except Exception as e:
        sys.exit(f"Can't open {port}: {e}\nClose the Arduino Serial Monitor and try again.")

    fw, on, old_speed, limp = ("dry run", {}, {}, {}) if a.dry_run else probe_board(board)
    print(f"Board on {port}, firmware: {fw}." if port else "Dry run: no board.")
    if fw == "unknown":
        print("  note: the board didn't answer STATUS or WHERE; using the start angles as they are.")

    ang = dict(START_ANGLES)
    ang.update(on)                       # a powered servo is wherever the board says it is
    for n, (_, _, name) in CONTROLS.items():
        lo, hi = rng[n]
        src = "board" if n in on else "start"
        print(f"  S{n} {name:<14} {ang[n]:6.1f} deg ({src}, {'powered' if n in on else 'limp'})  range {lo:g}..{hi:g}")
        if not lo <= ang[n] <= hi:
            print(f"     note: outside its range; it can only move back towards {lo:g}..{hi:g}.")
    if fw == "servotest":
        if limp:
            print("  Limp servos power up on their first move, directly at the angle shown above.")
        board.ask(f"SPEED ALL {a.speed:g}")  # the board ramps each 0.5 deg step at the same rate
    print("D-pad = S1/S2, Y/A = S3, B/X = S4, RT/LT = S5, BACK = stop/limp. Ctrl+C quits.")

    TICK = 0.1                           # each servo gets at most 10 commands per second
    step = a.speed * TICK                # 0.5 deg per tick at 5 deg/s
    blocked = {n: False for n in CONTROLS}   # set after an ERR until the control is released
    last_ok = dict(ang)
    pending_a = []                       # angle snapshots of "A" commands awaiting "OK"
    prev = 0
    try:
        while True:
            t0 = time.time()
            b = read_buttons(xi, pad)
            if b is None:
                print("Controller disconnected; stopping.")
                board.send("STOP")
                break
            pressed = b & ~prev

            if pressed & BTN_BACK:
                board.send("STOP" if fw == "servotest" else "OFF")
                if fw == "servotest":
                    board.send("DETACH ALL")
            if pressed & BTN_START:
                if fw == "armik":
                    for i, n in enumerate(POWER_ORDER):
                        if i:
                            time.sleep(0.6)  # same gap the firmware uses between servos
                        board.send(f"ON {n}")
                else:
                    print("  START does nothing on this firmware: a servo powers up on its first move.")

            moved = []
            for n, (up, down, _) in CONTROLS.items():
                d = (1 if b & up else 0) - (1 if b & down else 0)
                if d == 0:
                    blocked[n] = False
                    continue
                if blocked[n]:
                    continue
                lo, hi = rng[n]
                lo, hi = min(lo, ang[n]), max(hi, ang[n])   # never push further out of range
                new = max(lo, min(hi, ang[n] + d * step))
                if abs(new - ang[n]) < 1e-6:
                    continue             # at the limit
                ang[n] = new
                moved.append(n)
            if fw == "armik" and len(moved) > 1:
                # The arm firmware replaces a move in progress with each new command,
                # so several servos at once go out as one command for all five.
                board.send("A " + " ".join(f"{ang[n]:.1f}" for n in sorted(CONTROLS)))
                pending_a.append(dict(ang))
            else:
                for n in moved:          # servo test firmware moves each servo on its own
                    if n in limp:
                        # Left alone, this firmware would power a limp servo at the
                        # last angle it remembers (90 after a reset). A raw pulse
                        # powers it exactly at the start angle instead.
                        lo_us, hi_us, trim = limp[n]
                        start = last_ok[n]
                        us = round(lo_us + (hi_us - lo_us) * (start + trim) / 180)
                        reply = board.ask(f"P {n} {us}", wait=0.3)
                        if a.dry_run or any(l.startswith(f"OK S{n} raw") for l in reply):
                            del limp[n]
                        else:            # not powered: don't send S, or it would snap
                            print(f"  S{n} didn't power up; try again.")
                            ang[n] = start
                            blocked[n] = True
                            continue
                    board.send(f"S {n} {ang[n]:.1f}")

            for l in board.lines():
                print(f"  < {l}")
                m = re.match(r"OK S([1-5]) -> (-?[\d.]+)", l)
                if m:
                    last_ok[int(m.group(1))] = float(m.group(2))
                elif l == "OK" and pending_a:
                    last_ok = pending_a.pop(0)   # reply to an "A" command
                elif l.startswith("OK angles set"):
                    last_ok = dict(ang)  # arm firmware with servos off: it just took the angles
                    pending_a.clear()
                elif l.startswith("ERR"):
                    pending_a.clear()
                    for n in CONTROLS:   # roll back to the last accepted angles and pause
                        ang[n] = last_ok[n]
                        blocked[n] = True

            prev = b
            time.sleep(max(0.0, TICK - (time.time() - t0)))
    except KeyboardInterrupt:
        print("\nQuit. Servos stay where they are.")
    finally:
        for n, v in old_speed.items():   # give the board its own speeds back
            board.send(f"SPEED {n} {v:g}")


if __name__ == "__main__":
    main()
