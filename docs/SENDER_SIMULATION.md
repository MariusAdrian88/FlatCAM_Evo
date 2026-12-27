# Sender simulation and web pendant: operator brief

## The 6 controllers

The **Controller** list in the Connect tab of the Sender has 6 entries:

| Controller | Kind | Normal build | Development build (`FLATCAM_SENDER_DEV=1`) |
| --- | --- | --- | --- |
| GRBL | physical (serial port) | not available | connects |
| grblHAL | physical (serial port, native USB or network) | not available | connects |
| E-Cut | physical (USB board) | not available | connects |
| Virtual GRBL | in memory | connects | connects |
| Virtual grblHAL | in memory | connects | connects |
| Virtual E-Cut | in memory | connects | connects |

A normal build connects only the 3 virtual controllers. The physical entries show in grey and cannot be
selected; the Connect tab says that this build connects only virtual controllers. A normal build starts on
**Virtual grblHAL**.

### Physical connections (development only)

Physical connections are still in development. To enable them, start FlatCAM with the environment variable
`FLATCAM_SENDER_DEV=1`, for example in PowerShell:

```
$env:FLATCAM_SENDER_DEV = "1"; python flatcam.py
```

Use it only on a test bench, with a physical emergency stop in reach. With the variable set, a fresh profile
starts on physical grblHAL. The **camera** and the **web pendant** also need this variable, and they work only
with a physical controller.

### First use with a virtual controller

1. Open the Sender: menu **Plugins > GCode sender**, or the **Open in G-code Sender** button of a CNCJob.
2. In the Connect tab, select **Virtual GRBL**, **Virtual grblHAL** or **Virtual E-Cut**.
3. Click **Connect**. The status starts with "Virtual (memory only)".
4. In the Job tab, select a CNCJob object.
5. Click **Start**. Hold, Resume and Stop work as with a machine. The machine panel at the right shows the
   program, the position and the console.
6. Click **Disconnect** when you are done. Nothing is kept: the virtual settings live only in memory.

## What the virtual controllers model

The production factory `appPlugins.ToolGcodeSender.SenderVirtual.create_virtual_port` supports these identifiers:

| Choice | What it models |
| --- | --- |
| `virtual_grbl` | XYZ motion, arcs in G17, G18 and G19, offsets, G28/G30, G93, G43.1, spindle/coolant and overrides. T only stores the tool number; M6 is refused as on stock GRBL. A reset in motion gives `ALARM:3` and the alarm lock (`$X` or `$H` unlocks). Soft limits, homing, probing, hold, door, jog and sleep states as in the section below. |
| `virtual_grblhal` | The GRBL model with the grblHAL differences, plus manual tool change (`$341` = 0 to 4, with `$TPW` and `$TLR`), drill cycles, G59.1 to G59.3 and digital outputs. |
| `virtual_ecut` | The E-Cut interpreter and planner over a RAM board, with XYZ enabled by default and arcs in G17, G18 and G19. Rotary A uses degrees when enabled. |

Select the matching virtual controller before connecting or starting simulation. Check that the connection
identifies itself as virtual; do not select a physical serial or HID device for practice. Virtual settings
and transport state live only in RAM and are discarded on close. The default simulation gate is intended
to permit virtual controllers only, not to authorize simulation against a connected physical machine.

These are bounded host models, not complete firmware emulators or proof that a job is safe to cut.
GRBL motion uses a virtual clock; E-Cut plays one record per millisecond of the host clock, not calibrated machine time.
There is no physical motor, switch, electrical or collision model. GRBL homing uses ideal switches;
virtual probe contacts are not real sensors. E-Cut sensor homing/probing, FIFO timing,
HPGL and unknown firmware extensions are not modeled. An accepted command does
not establish physical accuracy or support for every firmware function.

Timing against the Sender estimate (measured 2026-12-03, `G1 X10 F300`, estimate 2.00 s): at speed 1.00x the
virtual GRBL and grblHAL need 2.03 s (no acceleration, as in the estimate); the virtual E-Cut needs 2.26 s, because
the E-Cut planner accelerates at the configured 200 mm/s2 and runs in real time (its speed cannot be scaled).

Treat virtual timing as a guide to command order, not a cycle-time estimate. A correct final position on screen
cannot reveal missed steps, backlash, a reversed axis, a misplaced clamp or an incorrectly wired limit switch.

## GRBL and grblHAL states and limits (read from the firmware source)

- The virtual machine starts unlocked: it is a machine that was switched on and unlocked before you connect.
  `$22` starts at 1 so that Home works, but no homing is necessary.
- **Homing** (`$H`): Z, then X and Y together, at `$25` and `$24`. The switches are at the ends of the travel (`$23`
  selects the end). The result is the pull-off `$27` from the switch. `?` is answered at the end only. A reset gives
  `ALARM:6`, an open door `ALARM:7`. grblHAL: `$HX`, `$HY`, `$HZ` with `$22` bit 1; bit 3 sets the origin at the
  switch; bit 2 without bit 6 locks after a reset (`ALARM:11`, `$X` gives `error:46`) until the machine is homed.
- **Soft limits** (`$20`, needs `$22`): travel from `-$130..$132` to 0. A program line gives `ALARM:2`, a jog
  `error:15`. grblHAL checks only homed axes. **Hard limits** (`$21`): `ALARM:1` when a test sets a limit input.
  After both, only a reset helps; stock GRBL answers nothing until then, grblHAL answers `error:79`.
- **Hold:1** while the machine brakes at `$120..$122`, then **Hold:0**. Resume is ignored in Hold:1, and a reset in
  Hold:1 gives `ALARM:3`. A hold in a jog cancels the jog on GRBL; grblHAL ignores it.
- **Door** (0x84): Door:2, Door:0, and Door:3 for 4 s (spindle) plus 1 s (coolant) after Resume.
- **Commands while running**: `$$`, `$C`, `$H`, `$J=` and settings give `error:8`. G-code in a jog gives `error:9`.
- **Probing** (G38.2 to G38.5): the touch plate is at work Z0 without the tool offset, unless the Simulation or a test
  injects contact heights. `ALARM:4` when the input is wrong at the start, `ALARM:5` for no contact.
- **Reset, sleep, startup**: `$RST=`, `$N`, `$N0=`, `$N1=`; `$SLP` on GRBL (grblHAL refuses it, its sleep is off).
- **Receive buffer**: 127 usable bytes on GRBL, 1023 on grblHAL (`$I` reports 128 and 1024). More bytes are lost.
- **grblHAL tool change**: lines sent before the 0xA3 acknowledge wait and run after Resume. With `$341=1`, M6 needs a
  homed Z, raises Z, and Resume needs a successful `$TPW` (within `$342` mm of the plate).
  `$341=2` does the same at G59.3. `$341=3` waits at the Z home and probes at G59.3 on Resume; a failed probe is an
  alarm. Both need X, Y and Z homed. M6 for the tool that is already loaded does nothing.
- **Refused G-code** gets the error number of the firmware: 1, 2, 4, 9, 11, 16, 19 to 40, 54. On grblHAL an error
  blocks the G-code after it: each line gets the same error number until an empty line, a `$` line or a reset.
- **Jog**: a jog behind a running jog gets its `ok` at once (up to 15 moves on GRBL, 100 on grblHAL). A jog without
  axis words moves to machine 0, 0, 0: the firmware leaves its target at 0. Overrides do not change a jog.
- **Axis limits**: `$110..$112` limit each feed, rapid, jog and arc by the direction of the move, also with a feed
  override. `FS:` shows the real speed and the spindle speed within `$31..$30`; `$G` shows the F word in the report
  units (`$13`) and the S word as programmed.
- **Arcs**: an end within 5E-7 rad of the start is a full circle, as in the firmware.
- **Check mode**: the virtual firmware stores G10, G28.1 and G30.1 if it receives them directly.
  Leaving Check does not undo them. The Sender filters these commands before dispatch, as described below.
- **grblHAL stop bytes**: 0x19 empties the input, brakes, stops the spindle and the coolant and prints `[MSG:Stop]`.
  0x9F gives `ALARM:10` and needs a reset. A reset keeps the G92 and the tool offset. `M61 Q` sets the tool; T alone
  only prepares it. `$+` lists the same settings as `$$`.
- **Laser** (`$32=1`): the power is S in G1, G2 and G3 and 0 in other modes. M3 keeps it when the machine stands. M4
  follows the feed override and is 0 when the machine stands. A hold switches it off.
- **Soft limit in an arc**: GRBL checks each chord of the arc when its planner takes it, so the arc starts, brakes and
  gives `ALARM:2`. grblHAL checks the whole arc first.
- **grblHAL G-code**: G59.1 to G59.3, the drill cycles G73, G81, G82, G83, G85, G86 and G89 with G98 and G99, M62 to
  M65. `$10` starts at 511 (the firmware default); its bits for `[PRB:]`, the parser state, the sub-states and the
  distance to go work.

## Not modeled (state of 2026-12-03)

The virtual models still change. Each line is one item: edit or delete the line when a model changes.

Virtual GRBL and Virtual grblHAL:

- No acceleration of moves: only a hold, a door and a jog cancel brake. One move at a time: no look-ahead.
- No input pins (`Pn`), unless a test injects them. Control pins (reset, hold, start) have no effect.
- Homing: the homing lock at power-up (the settings live in RAM, so no connection can meet it) and the exact move of
  the retract. A failed search (`ALARM:8`, `ALARM:9`) comes only from a test.
- Motion settings of 0, homing rates of 0 and `$32=2` (lathe) are refused with `error:20`.
- Laser: no power ramp with the acceleration. grblHAL: the model has a PWM spindle; a build without one refuses `$32=1`.
- The Sender switches its own probing off for all virtual controllers; G38 works in the console only.
- M6 that changes the tool in a block with axis words is refused with `error:20`.
- In the Simulation window, Resume of a tool change confirms it without `$TPW`.
- In check mode (`$C`) the spindle and coolant pins do not move: the status shows no `A:` flags and `FS:` rpm 0 (gnea
  `spindle_sync` and grblHAL `spindle_set_state` return in check mode), while `$G` shows the parsed M3. `$C` in
  Alarm gives `error:8`.
- Status: no `Ln` on GRBL (stock: USE_LINE_NUMBERS is off).

Virtual grblHAL only:

- G61.1, G64, G43 H, G84 and M66 to M68 give `error:20`, as a default build with no tool table, no path blending, no
  spindle at-speed signal and no such ports does. Expressions are refused; a build with them accepts them. `$pins` and
  other `$` commands that are not listed here give `error:3`.
- A drill cycle gets its `ok` at its end, a soft limit in it stops before its first move, and it needs an axis word.
- `$22` bits 4, 5, 7, 8, 9 and 10 are stored but have no effect. `$21` above 1 acts as bit 0 only.
- `$ES` and the other `$E` lists hold only the settings of this model, without descriptions. The texts of the alarms
  and errors are those of the Sender. M56 is refused (`error:20`), as in a build without parking override control.
- `$346` is not modeled. `$10` bit 8 (synchronous reports) has no effect: without look-ahead each report is synchronous.

Virtual E-Cut:

- The inputs are constant, unless a test injects them.
- An output command replaces all outputs, also with a partial mask, as the captured board does.
- Sensor homing and probing are not modeled (use Reference all in the E-Cut settings).
- No board step rate is modeled or assumed. A configured velocity above what a motion record holds (32767 counts per
  millisecond) is not refused: the planner uses more records, so the move runs slower; the sensor-move packets clamp to
  their unsigned 32-bit fields.

Physical E-Cut support is bench-only, based on one SH-9001 with firmware **2.4.8.288**. It is not a
compatibility claim for other boards or firmware. Recheck machine setup, travel, tooling and safety
independently before using any job on hardware. Qualify the actual board, firmware and machine configuration
separately: record their versions, verify stop and limit inputs, and check direction and distance with a
supervised spindle-off dry run before considering a cut. Simulation success does not verify packaged binaries.

## Check mode and stored commands

On GRBL, Check mode suppresses ordinary moves but can still write controller memory. The Sender
refuses native Check jobs containing `G10`, `G28.1` or `G30.1` before entering Check. Review those
commands separately in a virtual session with Check off. Removing them from a copy can change the coordinate
frame of the remaining moves, so validating that copy cannot qualify the original job.

Leaving Check can reset the controller. A reset or full Home can run the controller's stored startup
blocks, even during shutdown. Use an independently verified benign startup configuration. If the
Sender cannot verify `$N`, investigate with the machine isolated. Do not write a trial startup block:
some controllers execute the line while storing it. Firmware extensions and boot scripts outside
`$N` need separate verification. Keep independent emergency isolation available.

If startup verification fails while the controller is idle, the Sender asks it to switch off the
spindle and coolant and disconnects after acknowledgement. If it cannot confirm a safe disconnect,
isolate the machine. Active or uncertain work can still require an immediate reset. That reset can
run stored commands, and opening a serial connection can reset some boards before discovery begins.

Changing the selected endpoint cancels automatic reconnect. Check the displayed connection and
connect explicitly to use the new endpoint.

## Physical comparison for virtual grblHAL settings

The [BlackPill F411 operator report](https://github.com/grblHAL/STM32F4xx/issues/15) labels both `$I` and `$$`.
Its `$I` identifies `Minimal BlackPill grblHAL`, build `1.1f.20210517`, STM32F411 driver `210525`,
`[OPT:VNMSL,35,1024,3,0]` and `[NEWOPT:ENUMS,RT+,TC]`. Those options, buffer sizes and flash storage
describe that build. The virtual controller keeps its own identity, supported settings and RAM values.

The comparison covers how `$$` prints shared settings: for example `$0=10.0`, `$11=0.010` and `$130=200.000`.
The simulation test compares selected lines verbatim after setting differing sample values in virtual RAM.
A [second operator's SKR 1.3 dump](https://github.com/grblHAL/LPC176x/issues/43) shows the same decimal
places in Universal Gcode Sender, with sender-added spacing and labels. Neither post is a raw serial capture:
these checks cover the printed settings, not transport timing, line endings, or all grblHAL builds.

## Web pendant safety

The pendant is disabled by default and listens on localhost (`127.0.0.1`) by default. Keep those settings
unless remote access is needed. The pendant requires `FLATCAM_SENDER_DEV=1` and a physical controller selection.
Enable it from the Sender Connect tab; host, port and command permissions
are in Sender preferences. Binding to `0.0.0.0` exposes it on network interfaces rather than just this PC.

The pendant uses **plain HTTP plus a token**, not HTTPS. Traffic, commands and the token are not encrypted.
Use it only on a trusted local network. Never expose or port-forward it to the internet; do not use an
untrusted/shared network. Treat the token as a machine-control credential and do not share the URL.

For read-only access, select **Monitor only (block all pendant commands)**. Monitor only and
**Allow jog, zero and home** are both off by default. If you enable the pendant with those defaults,
Hold, Resume, Stop, E-Stop and feed override remain available when machine state permits;
**Resume can restart machine motion**. Keep the operator at the machine and retain
access to its physical emergency stop. A browser/network control is not a substitute for that stop.

After a reconnect or a change of job, wait for the page to show fresh status from the intended
controller. Jog, zero, Home and Resume requests must match the displayed machine and job. If an old page or an
expired confirmation is refused, refresh the page, verify the machine and job, then issue a new
request. Never retry a motion request automatically.
