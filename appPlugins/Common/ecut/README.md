# E-Cut USB motion controller (appPlugins.Common.ecut)

> **NOT READY FOR PRODUCTION.** This driver is experimental. Do not use it to run a job on a machine that can cause
> damage or injury. Test it only on a bench: motor drivers disabled or no machine connected, with a hardware E-stop
> in reach. The software stop is not a safety device.

The experimental target is **SH-9001 firmware 2.4.8.288**, not arbitrary devices with USB VID 0x0483/PID 0x5750.
The Sender asks you to independently verify the board and firmware before connecting. The transport requires a
passive, CRC-valid status report before writing configuration. This checks protocol framing, **not** model or
firmware identity: no trusted firmware-version signature has been established. A silent or incompatible device
is refused without an initialization write. Direct API callers must independently verify the same boundary.

Python driver for the E-Cut USB HID CNC motion board. The protocol was recovered from
USB captures and an analysis of the original Mach3 plugin; the board is controlled directly, without Mach3.

The G-code Sender plugin (`appPlugins/ToolGcodeSender`) uses this package: `EcutSenderPort` gives the Sender the same
line protocol as a serial controller.

## Status

Checked on a real board (bench, no motors or only a VFD connected):

- connect after a USB power cycle, status, reset and the software stop latch
- short moves and return moves; feed hold brakes along the path and resume ends at the exact position
- the axis reference (`reference_axes`): the board applies the counts about 11 ms after the command
- outputs and the spindle DAC voltage

Not checked on hardware, or refused by the code:

- spindle control through a VFD on a real machine
- sensor homing and probing: off by default; separate opt-ins under **E-Cut machine settings > Not verified**
  enable experimental cycles, not hardware validation. Correct input wiring, polarity, travel and speed limits
  are still required. Manual **Reference** only assigns machine coordinates at the current position; it does
  not seek a switch or establish a physically measured home.
- persistent configuration writes, B/C and index homing, probing outside XYZ, safety-door parking and driver
  disable: refused with an error
- long jobs, limit switches and the behavior of the E-stop input on a real machine

Unverified opt-ins do not supply calibration or safety evidence. Other unsupported operations raise `EcutError`
(or `GcodeError` in the G-code engine). Do not remove these checks to make a feature work.

## Sender limits

- Stop/E-Stop followed by reset cancels the queued program and does not replay stored startup blocks. A new
  deliberate operation is required for motion. Startup blocks still run on a new connection; inspect `$N`
  before reconnecting. The software controls do not replace a physical emergency stop.
- Check mode sends no motion. Job source cannot contain `$` system commands or real-time control bytes,
  including `$C`: check mode is controlled by the Sender, not the file. E-Cut restores its check snapshot and
  sends an adapter banner on exit; real GRBL still requires its own reset banner.
- Opted-in probing requires a readable physical PROBE input. Use an explicit probing operation or console
  command, not a prepared job: prepared files reject probing, even if the probe capability is advertised.
  Results are stationary controller counts after stopping, not a firmware contact latch or a calibrated
  measurement. Simulation establishes software behavior only, not contact accuracy or physical stopping distance.
- Prepared jobs use host lookahead. Live feed override during execution is limited to 100%; a previously
  selected override above 100% runs at 100% with a message. Rapid override is unavailable during these jobs.
- X/Y/Z use mm, steps/mm, mm/min and mm/s². Rotary A uses degrees, steps/degree, degrees/min and degrees/s²;
  G20 does not convert A to inches. A is off by default. Calibration moves are limited to 10 mm or 10 degrees
  and 30 seconds. Measure the actual linear travel or angle independently. For the motor calculator, enter
  degrees per output revolution for A (normally 360), not a screw lead in mm.
  Persisted keys such as `steps_per_mm`, `travel_per_revolution_mm` and `position_mm` retain their legacy names;
  A entries in them are angular. `calibration_move(axis, distance, feed, revision)` returns explicit `units`
  (`mm` or `deg`) and `distance`; the compatibility `distance_mm` result exists only for XYZ.

The evidence (USB captures, protocol notes) is kept outside this repository. The references to `docs/mach3/` in the
docstrings point to it.

## Files

| File | Content |
|------|---------|
| `ecut_protocol.py` | HID transport (`EcutUsb`), packet builders, receive decoder, CRC |
| `ecut_config.py` | `EcutBoardConfig` and its dataclasses, JSON save and load |
| `ecut_controller.py` | `EcutAPI`: state machine, motion, reference, outputs, spindle |
| `ecut_planner.py` | motion planner: trapezoidal profiles, segments, soft limit checks |
| `ecut_gcode_engine.py` | `EcutGcodeEngine`: the G-code interpreter, settings, status reports |
| `ecut_sender_port.py` | `EcutSenderPort`: the port that the G-code Sender uses |
| `__init__.py` | public exports |
| `API_REFERENCE.md` | class and method reference |
| `requirements.txt` | `hidapi` (optional dependency of this package) |

## Tests

The tests use a fake USB layer. They do not open a real HID device:

```
python -m pytest tests/ecut -q
```

Hardware tests have `@pytest.mark.hardware` and run only with `FLATCAM_TEST_HARDWARE=1` and a connected board.

## Usage (bench only)

```python
from appPlugins.Common.ecut import EcutAPI

api = EcutAPI()
api.load_config('machine.json')       # or api.configure_axis(...)
api.connect()                         # opens the HID device; does NOT push the configuration
api.push_config()                     # initializes the independently verified bench board
api.run_gcode(['G1 X10 Y10 F500'])
api.disconnect()
```

## Needed before production use

1. Spindle and VFD control on a real machine.
2. Homing and probing with the physical input cycle.
3. Limit switches and the E-stop input on a real machine.
4. Long jobs with motors connected, at the feed rates and accelerations of the machine.
