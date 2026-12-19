"""Drive all five arm servos from an Xbox-style gamepad (EvoFox shows up as one).

Hold to move, release to stop. The probe moves at 10 deg/s, everything else
at 5 deg/s (--speed, --probe-speed).

    Left side of the pad
      D-pad up / down      S2  probe
      D-pad right / left   S1  gripper claw
    Right side of the pad (both shoulders, S3 and S4, together)
      Y / X                both up / both down (same direction)
      A / B                S3 up + S4 down / S3 down + S4 up (opposite directions)
    Triggers
      RT / LT              S5  claw rotation
    START                  arm firmware only: power all five, one at a time
    BACK                   stop / all servos limp

A window shows a live graph of the IR sensor (analog mV and digital output),
streamed over the same serial link with the firmware's PLOT command. Close the
window or press Ctrl+C to quit. --no-graph runs without it.

Start angles: S1 10, S2 36, S3 89, S4 90, S5 90. If the board reports where its
powered servos are, those values are used instead, so the first step is tiny.
Nothing moves until you press a control. A shoulder button only moves if both
shoulders can take the step, so the pair never drifts apart at a limit.

Works with GlyphC3_ServoTest ("S n deg", "STATUS") and GlyphC3_ArmIK ("S n deg",
"WHERE"). Close the Arduino Serial Monitor first: only one program can use the port.

    python gamepad_arm.py                      # auto-detects the board
    python gamepad_arm.py --range 3 60 120     # change one servo's allowed range
    python gamepad_arm.py --dry-run            # print commands, no board needed
"""

import argparse
import collections
import ctypes
import re
import sys
import threading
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

NAMES = {1: "gripper claw", 2: "probe", 3: "shoulder", 4: "shoulder", 5: "claw rotation"}
SERVOS = sorted(NAMES)
# control: {servo: direction}. +1 = angle up, -1 = angle down.
BINDINGS = {
    DPAD_RIGHT: {1: +1}, DPAD_LEFT: {1: -1},
    DPAD_UP:    {2: +1}, DPAD_DOWN: {2: -1},
    BTN_Y: {3: +1, 4: +1}, BTN_X: {3: -1, 4: -1},   # shoulders, same direction
    BTN_A: {3: +1, 4: -1}, BTN_B: {3: -1, 4: +1},   # shoulders, opposite directions
    TRIG_RT: {5: +1}, TRIG_LT: {5: -1},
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
        self.on_plot = None              # callback(mv, digital) for PLOT lines
        self.lock = threading.Lock()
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
            with self.lock:
                self.ser.write((line + "\n").encode())

    def lines(self):
        """Complete reply lines received so far. IR plot samples go to on_plot."""
        if not self.ser:
            return []
        with self.lock:
            self.buf += self.ser.read(4096).decode(errors="replace")
            *done, self.buf = self.buf.split("\n")
        out = []
        for l in done:
            l = l.strip()
            m = PLOT_LINE.match(l)
            if m:                        # "AO_mV:1234,DO_x1000:1000,Min:0,Max:3300"
                if self.on_plot:
                    self.on_plot(int(m.group(1)), int(m.group(2)) > 0)
            elif l:
                out.append(l)
        return out

    def ask(self, line, wait=0.6):
        self.send(line)
        out, t0 = [], time.time()
        while time.time() - t0 < wait:
            out += self.lines()
            time.sleep(0.02)
        for l in out:
            print(f"  < {l}")
        return out


PLOT_LINE = re.compile(r"AO_mV:(\d+),DO_x1000:(\d+)")


# ---------------------------------------------------------------- IR graph window
class IrGraph:
    """Live graph of the IR analog voltage (blue) and digital output (orange)."""
    SPAN_S = 15.0                        # seconds of history on screen
    MAX_MV = 3300

    def __init__(self, stop):
        import tkinter as tk
        self.tk, self.stop = tk, stop
        self.samples = collections.deque()          # (time, mv, digital)
        self.root = tk.Tk()
        self.root.title("IR sensor - Crank Arm Aligner")
        self.root.configure(bg="#10161f")
        self.label = tk.Label(self.root, text="waiting for IR data...", fg="#e6edf3", bg="#10161f",
                              font=("Segoe UI", 13), anchor="w")
        self.label.pack(fill="x", padx=12, pady=(10, 0))
        self.canvas = tk.Canvas(self.root, width=820, height=320, bg="#10161f", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=8, pady=8)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.lo = self.hi = None

    def add(self, mv, digital):          # called from the control thread
        self.samples.append((time.time(), mv, digital))

    def close(self):
        self.stop.set()
        self.root.destroy()

    def run(self):
        self.redraw()
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            self.stop.set()

    def redraw(self):
        if self.stop.is_set():
            self.root.destroy()
            return
        c, now = self.canvas, time.time()
        while self.samples and now - self.samples[0][0] > self.SPAN_S:
            self.samples.popleft()
        pts = list(self.samples)
        w, h = c.winfo_width(), c.winfo_height()
        L, R, T, B = 56, w - 12, 10, h - 46          # plot area; digital band below it
        c.delete("all")
        for mv in range(0, self.MAX_MV + 1, 500):      # grid and mV labels
            y = B - (B - T) * mv / self.MAX_MV
            c.create_line(L, y, R, y, fill="#223040")
            c.create_text(L - 6, y, text=str(mv), fill="#8b98a8", anchor="e", font=("Segoe UI", 8))
        c.create_text(L - 6, B + 22, text="DO", fill="#8b98a8", anchor="e", font=("Segoe UI", 8))
        for sec in range(0, int(self.SPAN_S) + 1, 5):  # time axis
            x = R - (R - L) * sec / self.SPAN_S
            c.create_text(x, h - 4, text=f"-{sec}s" if sec else "now", fill="#8b98a8", anchor="s",
                          font=("Segoe UI", 8))
        if len(pts) >= 2:
            xy, band = [], []
            for t, mv, dig in pts:
                x = R - (R - L) * (now - t) / self.SPAN_S
                xy += [x, B - (B - T) * min(mv, self.MAX_MV) / self.MAX_MV]
                band.append((x, dig))
            for (x0, d0), (x1, _) in zip(band, band[1:]):
                if d0:                    # digital output active: object seen
                    c.create_rectangle(x0, B + 12, x1, B + 32, fill="#f0883e", width=0)
            c.create_rectangle(L, B + 12, R, B + 32, outline="#223040")
            c.create_line(*xy, fill="#4cc2ff", width=2)
            _, mv, dig = pts[-1]
            mvs = [p[1] for p in pts]
            self.label.config(text=f"IR {mv} mV    digital: {'OBJECT (LOW)' if dig else 'clear (HIGH)'}"
                                   f"    last {self.SPAN_S:.0f} s: min {min(mvs)}  max {max(mvs)} mV")
        self.root.after(50, self.redraw)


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
    ap.add_argument("--probe-speed", type=float, default=10.0, help="deg/s for the probe, S2 (default 10)")
    ap.add_argument("--range", nargs=3, type=float, action="append", metavar=("N", "LO", "HI"),
                    help="allowed angles for servo N (repeatable), e.g. --range 3 60 120")
    ap.add_argument("--no-graph", action="store_true", help="don't open the IR graph window")
    ap.add_argument("--dry-run", action="store_true", help="no board: just print the commands")
    a = ap.parse_args()

    speed = {n: a.speed for n in SERVOS}
    speed[2] = a.probe_speed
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
    for n, name in NAMES.items():
        lo, hi = rng[n]
        src = "board" if n in on else "start"
        print(f"  S{n} {name:<14} {ang[n]:6.1f} deg ({src}, {'powered' if n in on else 'limp'})  range {lo:g}..{hi:g}")
        if not lo <= ang[n] <= hi:
            print(f"     note: outside its range; it can only move back towards {lo:g}..{hi:g}.")
    if fw == "servotest":
        if limp:
            print("  Limp servos power up on their first move, directly at the angle shown above.")
        for n in SERVOS:                 # the board ramps each step at the same rate
            board.ask(f"SPEED {n} {speed[n]:g}", wait=0.2)
    print("D-pad = S1/S2, Y/X = shoulders same way, A/B = shoulders opposite, RT/LT = S5,"
          " BACK = stop/limp. Ctrl+C quits.")

    TICK = 0.1                           # each servo gets at most 10 commands per second
    stop = threading.Event()

    def control_loop():
        blocked = {n: False for n in SERVOS} # set after an ERR until its controls are released
        last_ok = dict(ang)
        pending_a = []                       # angle snapshots of "A" commands awaiting "OK"
        prev = 0
        try:
            while not stop.is_set():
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

                # Net direction per servo from every control held (opposing ones cancel).
                held = [c for c in BINDINGS if b & c]
                net = {n: 0 for n in SERVOS}
                for c in held:
                    for n, d in BINDINGS[c].items():
                        net[n] += d
                for n in SERVOS:
                    net[n] = max(-1, min(1, net[n]))
                    if not any(n in BINDINGS[c] for c in held):
                        blocked[n] = False   # released: an earlier refusal no longer applies

                def fits(n):
                    """Can servo n take its full step without leaving its range?"""
                    if net[n] == 0:
                        return True
                    lo, hi = rng[n]
                    lo, hi = min(lo, ang[n]), max(hi, ang[n])   # never push further out of range
                    return lo <= ang[n] + net[n] * speed[n] * TICK <= hi

                # A control moves only if all of its servos can step, so the coupled
                # shoulders never drift apart when one of them reaches a limit.
                go = set()
                for c in held:
                    group = BINDINGS[c]
                    if all(net[n] != 0 and not blocked[n] and fits(n) for n in group):
                        go.update(group)
                moved = []
                for n in SERVOS:
                    if n in go:
                        ang[n] = round(ang[n] + net[n] * speed[n] * TICK, 2)
                        moved.append(n)
                if fw == "armik" and len(moved) > 1:
                    # The arm firmware replaces a move in progress with each new command,
                    # so several servos at once go out as one command for all five.
                    board.send("A " + " ".join(f"{ang[n]:.1f}" for n in SERVOS))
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
                        for n in SERVOS:     # roll back to the last accepted angles and pause
                            ang[n] = last_ok[n]
                            blocked[n] = True

                prev = b
                time.sleep(max(0.0, TICK - (time.time() - t0)))
        finally:
            stop.set()

    graph = None
    if fw == "servotest" and not a.no_graph:
        try:
            graph = IrGraph(stop)
        except Exception as e:           # no display: carry on without the graph
            print(f"  IR graph unavailable ({e}); continuing without it.")
    try:
        if graph:
            board.on_plot = graph.add
            board.send("PLOT 50")        # IR sample every 50 ms on serial
            worker = threading.Thread(target=control_loop, daemon=True)
            worker.start()
            graph.run()                  # until the window is closed or Ctrl+C
            stop.set()
            worker.join(timeout=2)
        else:
            control_loop()
    except KeyboardInterrupt:
        stop.set()
    finally:
        print("\nQuit. Servos stay where they are.")
        if graph:
            board.send("PLOT OFF")
        for n, v in old_speed.items():   # give the board its own speeds back
            board.send(f"SPEED {n} {v:g}")


if __name__ == "__main__":
    main()
