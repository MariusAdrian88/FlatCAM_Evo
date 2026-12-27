# GCode Sender safety audit 7 — physical release withheld

**27 December 2026 · FlatCAM EVO · branch `1.0` · `9ab5700104068ddca2f5da3f2f13ae8c74efaa47`**

**Decision: keep physical connections disabled by default. Freeze new motion and recovery features
while the failures below are corrected.** The current software can start a spindle while tool setup
blocks cutting, resume a cutting program with zero commanded speed, and approve a native GRBL arc
that crosses a machine boundary. Each occurred in a simulated transaction. A passing Sender suite
does not cover these cases.

The audit changed documentation only. No machine, physical port, USB board or physical emergency
stop was exercised. The freeze, production changes and supervised machine qualification are outstanding.
The physical-connection switch in `appPlugins/ToolGcodeSender/Sender.py:106–110` and the separate
E-Cut bench warning in `appPlugins/ToolGcodeSender/Sender.py:2050–2070` should stay in place.

## What was audited

The requested reference `1e6e026e` was followed by `4305d445` and `9ab57001` in the clean checkout.
I audited the actual checkout, compared earlier revisions without changing branches and separated
new regressions from older failures. The historical boundary is `fd23451e`, step 15 completing the
Sender refactor. The history below accounts for every subsequent commit through the audited revision.
An earlier release report for another working tree was not used as evidence for this revision.

Six fresh, independent `sex-astra` reviews covered protocol and session ownership, E-Cut, levelling
and probes, tool changes, machine profiles, and lifecycle and automation. Integration checks repeated
the reported failures, tested neighbouring safe cases and followed additional routes through Qt
controls, the port worker, virtual controllers and board packets. Shared test helpers mean the six
reviews are not six independent firmware implementations.

### Reading the evidence

- **Confirmed** means an unauthorized write, incorrect result, false success, or wrong controller
  state was observed. The examples below specify which one. A controller can still reject a written
  command. Simulated position and measured physical position are different evidence.
- **Conditional** means a stated configuration, external change, malformed response or firmware
  behaviour is needed. The injected input and the observed software response are identified separately.
- **High** means potential unexpected motion, energization, loss of control, or an incorrect reference
  used for cutting. **Medium** means misleading validation or a control inconsistency with a further
  prerequisite for harm. These priorities describe consequences, not field failure rates.
- **Inspected** means a route was followed in source. **Open** means the particular combination or
  downstream effect still needs a test. Treat omitted combinations as open. An accepted negative test
  requires evidence of no forbidden effect after the queue and delayed events have drained.

The permanent table is in `tests/README_gates.md`, sections 7–8. Section 7 names existing tests.
Section 8 gives one refusal and one acceptance per rule for each of 46 path families, including
paths where coverage is missing. IDs below refer to that table. The new rows are test specifications;
they do not add executable coverage. Temporary fault-injection tests ran outside the checkout.

Paths abbreviated below: `Sender.py`, `SenderGen.py`, `SenderIO.py`, `SenderUI.py`, `SenderKeys.py`,
`SenderVirtual.py` and `SenderPendant.py` are in `appPlugins/ToolGcodeSender/`. GRBL client and protocol
files are in `appPlugins/Common/grbl/`; E-Cut files are in `appPlugins/Common/ecut/`. Profile files
are in `appCommon/machine_profile/`. Source locations refer to the audited revision.

## Three decisions that must be shared

| Rule and owner | What works today | Where the same decision is missing |
|---|---|---|
| **S. Stop every exit.** `appCommon/MachineSafety.py:34–79` → `Sender.py:570–592` → `grbl_client.py:1027–1078` | The registry isolates failures between stoppers. Shutdown cancels the operation under lock, sends Hold and Reset, bounds the drain and closes the port. The operational Stop handler also deals with deceleration and recovery. | Disconnect can close on a reported moving state. A reset can execute stored startup blocks. Program end can be followed by a new output start. The terminal state of the controller must be part of the decision. |
| **R. Ready to cut or energize.** `Sender.py:118–140,5820–5866,6340–6400` | `ACTION_RULES`, `action_allowed()` and `_tool_setup_block()` cover many buttons, Start, Resume, macros and the console. `_plate_removed_ok()` handles the physical plate after a measurement is discarded. | I/O, settings, delayed approval and some generated commands take separate decisions. Use one readiness decision with the actual proposed effect, exact approved values, current owner and verified machine state, rechecked at the last cancellable write. |
| **P. Machine position or reference changed.** `Sender.py:3121–3135` | `_machine_reference_changed()` clears position and WCO, retires old edge callbacks, and informs camera and tool-change state. Connect, disconnect, Home, Reset and E-Cut reference already use it. | A saved measurement can meet different live report units or unverified offsets. A controller can establish a false reference or change stored coordinates in Check. Publish one event on every reference transition, including partial failure, and bind dependent results to that reference. |

These are contracts for a follow-up implementation. Keep the existing operational distinctions:
Stop and Hold must remain immediate; a cancelled exit preserves a valid session; a project explicitly
kept open may retain its job; a permitted measurement, a bounded escape from a limit, spindle Off,
and status reads must remain possible. A normal jog changes position without necessarily invalidating
a machine-coordinate contact. A new machine zero invalidates that contact. Revalidate only the facts
the operation depends on. Never suppress an emergency stop because startup configuration is unknown.

## S — stop, exit and completion

### S1. Reset can start motion or a spindle on exit — high, configuration-dependent

**Paths 01, 07, 08, 25.** With an idle virtual controller, homing disabled and a startup block
already stored, `stop_machine()` transmitted exactly `!` and `0x18` and closed the host end.
The powered virtual peer then executed `G91G0X1`, ending at X=1 instead of X=0. In a separate
trial it ran `M3S9000`; the peer reported `M3 S9000`. Empty startup blocks left X=0 and `M5 M9`.
Both virtual GRBL and virtual grblHAL showed the effect.

The same stored blocks ran after exiting Check for `G1 X1 F100` while the Sender reported
`check_passed`. With no startup block the checked move left the peer stationary. With homing enabled,
full `$H` ended at X=−1 on the empty model and X=0 with the incremental startup block. The test
supplied a plate-present flag for Home. The host wrote `$H` and a status request; the extra action
came from the controller. No later host motion byte is necessary.

`grbl_client.py:1027–1078,1978–2021`, `Sender.py:6197–6257,9675–9697`,
`SenderVirtual.py:675–710,1285–1298,1467–1481`. Upstream GRBL runs startup blocks when the main
protocol loop enters unlocked Idle and after full Home. An alarm, sleep or a firmware-specific
startup policy can prevent execution. A reset interrupting active motion can alarm; the demonstrated
case was an idle reset. Actual grblHAL builds were not qualified.

**Required result:** verify the admissible startup policy before enabling physical work and before
promising motion-free checking. Include controller-resident commands in qualification, including
the fact that writing a GRBL startup block itself validates it by execution. Do not rely on a
post-reset query sent after the link has closed. Test hazardous startup blocks in memory only.

### S2. Disconnect can relinquish a controller still reporting activity — high, confirmed close

**Paths 04–05.** Feed a fresh `Jog`, `Home` or `Tool` report, zero spindle, no local operation,
no dirty stream and no reset pending. The native Connect/Disconnect handler closed the fake port
with **no stop bytes**. `job_active()` was true. Under the same conditions Run and Hold kept the
port open; stopped Idle closed normally. A Tool wait is a pending operation, not proof of movement.

`SenderUI.py:109–114` keeps the button available. It connects directly at `Sender.py:939`.
`Sender.py:1971–2007` checks local ownership, dirty state, the spindle and Run/Hold/Door; the
no-operation branch at `grbl_client.py:974–998` just closes. The standard action table would refuse
Connect in those situations, and automation consults it (`appMCP/Machine.py:76–94`). Normal locally
owned homing and the special held-jog cancellation path are separate controls. External activity or
a gap in local ownership is a prerequisite. Continued movement after physical disconnection was not measured.

**Required result:** retain control until the stop or a safe handover is confirmed. Preserve an
explicit recovery route for a genuinely failed connection and allow a confirmed idle disconnect.

### S3. A finished job can leave an output running after program end — high, confirmed

**Path 24.** Run `G1 X1 F100`, `M30`, `M3 S9000` as separate lines. Both virtual backends returned
`finished`, with final `$G` reporting `M3 S9000`. Replacing the last line by `M8` left coolant on.
The virtual peers also accepted `M2` followed by `M8`. An ordinary end left `M5 M9`. A job with
`M30` followed by `G0 X40` was rejected before the first job line.

`SenderGen.py:311–323,1102,1206` blocks coordinates, stored-position moves and M6 after program end.
Spindle and coolant starts fall outside that predicate. `Sender.py:9675–9709` can legitimately see
Idle with the spindle on. Final modal readback or a later disconnect refusal cannot retract the start.
The E-Cut engine separately ignores trailing motion and outputs; see
`tests/ecut/test_ecut_gcode_engine.py:45`.

**Required result:** reject a job with an executable output start after its end before streaming,
or terminate at the end under an explicit documented policy. Keep comments and an ordinary end valid.
This is a gap in terminal-output handling; the existing coordinate-after-end fix still works.

## R — readiness at the actual command

### R1. The I/O tab bypasses tool and plate readiness — high, confirmed

**Paths 16–17, 31–32, 46.** Using `tool_setup(PLATE_REMOVABLE)` and `measure_longer_tool()` from
`tests/test_sender_rules.py:669–697`, set 1,200 RPM, publish fresh stopped accessory feedback and
click the actual Qt I/O buttons. Before Apply and again after Apply but before “Plate removed,”
the controller received `M3 S1200` or `M4 S1200`. The main spindle action returned the corresponding
setup refusal. With completed setup the start was allowed. Alarm and handwheel ownership blocked it,
and switching off a running spindle issued `M5`.

A second test aged the previously known I/O report by 10 seconds between display and click. The
spindle start was still sent. The coolant path explicitly rechecks freshness at click time.
The stale-click case does not establish that a normally refreshed disabled widget can be clicked.

`SenderIO.py:320–367,462–509` checks connection, ownership, alarms, pending operations and direction
but omits the shared setup decision even inside the transaction guard. Compare
`Sender.py:3578–3589,5820–5884`. The port reservation and final write in
`grbl_client.py:1092–1178,1599–1623` do not supply the missing tool check.

**E-Cut boundary:** with the retained plate flag set, the actual port worker and a memory board
mapped `SPINDLE_CW` to pin 0. Both the I/O page and settings output handler changed the output mask
from 0 to 1. Alarm prevented it; a clean request worked. PWM stayed at zero. This confirms an
energized run pin; rotation depends on wiring. The E-Cut test injected the plate state, whereas
the GRBL case performed the measurement. See `SenderIO.py:595–613`, `Sender.py:2961–2986,3012–3033`
and `ecut_sender_port.py:358–386`.

**Required result:** classify the effect of every output, including aliases and inversion. Apply
the same setup and freshness checks before energizing it. Preserve legitimate Off commands.

### R2. Host M6 can erase the modal spindle speed before a cut — high, confirmed regression

**Paths 26, 29.** Use host pause at M6, travel Z=5 mm and three seconds spin-up. Run through
Start, pause and Resume with the following source. The tool approaches from Z=2 to Z=1 **above**
the work before the intended spindle restart.

```gcode
G21 G90
G0 X10 Y10
M3 S1000
G1 Z-1 F300
G1 X20
G0 Z2
T2 M6
M5
G1 Z1 F100
M3
G1 Z-1 F100
G1 X30
M5
M30
```

The emitted preamble contains `M5 S0.0000`. The tail contains `M5`, `G1 Z1 F100`, `M3 G4 P3`,
`G1 Z-1 F100`, `G1 X30`. Tracking S across the actual writes gives **S=0 at the plunge**. In the
source, `M5` leaves S=1000 available to the bare `M3`. GRBL's variable-spindle implementation
commands off at zero. A dwell does not restore speed. The job reported `finished`.

I replayed the captured program and re-entry lines in order on a fresh virtual GRBL peer. It
accepted every line. Immediately after the second plunge it reported X=20, Y=10, Z=−1, `M3`
with `S0` and `FS:0,0`. Repeating with a rapid approach or with `M3 S1000` after the feed
approach reached the same position with `S1000` and `FS:0,1000`. This is a controller-model
readback of the emitted program; it does not measure shaft speed.

`SenderGen.py:549–580,619,651–660,782–798` ends the search at the first feed move, having seen
M5 but not the later M3. The negative-Z re-entry guard sees a safe positive re-entry and the
replacement-speed guard never sees that later start. Changing the approach to `G0 Z1` or explicitly
setting `S1000` before the bare M3 preserved the intended speed at current HEAD.

**Required result:** evaluate modal speed through the actual replacement start and first cutting
move. Preserve a safe approach with the correct S and dwell; refuse a cutting restart whose required
speed cannot be established. Do not globally ban spindle-off positioning.

### R3. A profile can approve motion outside the bed — high, confirmed false approvals

**Paths 15, 24, 27.** The reproduced delivery path was native Start. Use
`tests/test_gcode_sender_workflow.py:414–468`, a 300 × 300 mm bed, Z travel 40, G54 offset
`(0,0,−20)`, machine Z=0, G21 G90 G17 G94, no correction, native arc mode `send`. Decline any
partial-check confirmation. Each unsafe example below returned `CHECKED` and the job lines reached
the fake controller. The controller calculations were independent of the profile checker.

| Separate source lines, separated here by `;` | Profile interpretation | GRBL 1.1h calculation and control |
|---|---|---|
| `G0 X5 Y100; G92 Y500.00019; G3 X5 Y500.00020 I-10 F100` | Very short CCW arc near X=5 | Both Y words parse to `500.0002136230469`. End Y=100 equals start Y. Centre X=−5, full turn, ideal minimum X=−15. Identical `.00019` words were rejected; a distinct `.10000` endpoint was accepted. |
| `G0 X0 Y149.98; G3 X299.99999 Y149.98 R150 F100` | Minimum Y about +0.01873 mm | X rounds to 300. The chord becomes a diameter; minimum Y about −0.020 mm. Y=151 stays inside. |
| `G0 X299 Y10; G91` followed by 50,000 lines of `G0 X0.00002` | Final X=300 | Repeated single-precision addition gives X=300.52588. All 50,002 lines were transmitted. `G0 X301 Y10` was rejected. |
| `G0 X299 Y10; G92 X99999995; G0 X99999996` | Final X=300 | Single-precision subtraction and addition give X=304. `G92 X95` then `G0 X96` gives X=300. The large-offset input is an extreme numerical case. |

The semicolons in this table denote line breaks; literal semicolons start comments on GRBL.
`motion.py:239–247,458–475,544–584,619–686` mixes nominal offsets and endpoints with a separate
single-precision XY estimate for short-arc detection. `check.py:48–63,104–111` evaluates the
resulting nominal sweep. Rounding just the final word, or recognizing overlong words, cannot cover
controller arithmetic in G92, radius construction and successive increments.

Independent check: build GRBL's eight-digit integer, convert to binary32, apply decimal scaling in
pairs by 0.01 then 0.1 as needed, and round each controller operation. For the first case,
`float32(100 − parsed_G92) + parsed_Y = 100`; zero directed travel is within `5e-7` rad. For
the radius case the nominal minimum is `149.98 + sqrt(150² − 299.99999²/4) − 150`. A separate
segment calculation at 0.002 mm arc tolerance with periodic trigonometric correction gave 157
segments and X minimum −14.9980 for the full turn, 304 segments and Y minimum −0.01997 for the
diameter. The incremental case adds about 0.00003052 mm per parser update at X≈299. Motor step
quantization, firmware travel limits and physical travel are separate boundaries.

**Required result:** verify the emitted path under the selected parser and arithmetic, including
offset state and accumulation. If uncertainty spans a forbidden region, withhold full verification.
Preserve legitimate half circles and safe small arcs. The demonstrated native arcs do not establish
the same defect for split arcs, E-Cut, every grblHAL build, exports or macros.

### R4. Dependent probe moves can proceed without proof of position — high, confirmed

**Paths 33–36.** On the GRBL centre cycle, simulate contacts at ±3 mm on each axis, start Z=0,
pull-off 1, travel Z=2. Acknowledge `G0 Z2.0000` and `G4 P0` but keep reporting stationary Z=0.
The Sender issued `G0 X0.0000 Y0.0000`, descended to probing Z, ran the other three probes and
published a centre. With the lift attained, the same sequence correctly found `(0,0)`.
`grbl_client.py:2331–2346,2420–2459` checks Idle, frame, spindle and release, but does not compare
attained lift with requested clearance before the lateral return.

On a downward grid probe from Z=2 to −1, report a valid `PRB` at −0.8 followed by stationary Z=+0.6
before the host commands a retract. The result was published as a valid −0.8 height and the next
point ran. A normal contact also succeeded. `grbl_client.py:2190–2235,2263–2265` bounds the reported
hit and checks that the retract would lift, but that is insufficient to validate the direction
between hit and stopped position. The test used the GRBL fixture without automatic retract.

**Required result:** prove each dependent pose with the current frame and report/step tolerance.
Stop before lateral travel on an unconfirmed lift; refuse an impossible sample and prevent automatic
Start. Allow normal deceleration past contact in the probing direction. E-Cut intentionally retracts
and needs its own contact and release evidence.

### R5. Contradictory status can authorize motion — high, confirmed under injected faults

**Paths 13, 34.** At travel Z=15 mm, after sending the Z jog, reply
`<Idle|MPos:0,0,-5|WPos:0,0,15|WCO:0,0,0>`. Machine position minus work offset is −5. The Sender
nevertheless sent `$J=G90 G21 X0.0 Y0.0 F1500.0`. Duplicate MPos ending at +15 and duplicate WCO
ending at −20 had the same effect. With inch reports, contradictory ±0.5 inch also authorized XY
at 12.7 mm. A single −5 blocked XY; MPos=10 with WCO=−5 allowed it. A correct 0.5-inch report
passed and the same number in millimetres failed.

For a directional probe, `Pn:P` alone prevented motion. `Pn:P|Pn:X` caused `G38.2 X5.0000 F100.0000`
to be sent, while reversing the fields blocked it. The controller may independently alarm on
pre-contact; the confirmed defect is the host authorization.

`grbl_protocol.py:409–454,506–519` overwrites repeated fields and prefers WPos.
`Sender.py:4420–4435` consumes the result; `grbl_client.py:2331–2346,2360–2362` consumes the
probe pin. Duplicate MPG is explicitly handled elsewhere. **Required result:** reject ambiguous
positive evidence, preserve any alarm or ownership claim, and accept a single valid representation
or mutually consistent coordinates within reporting tolerance.

### R6. Check can send against malformed state and report success on a contradictory reply

**Path 25. High for motion authorization; medium for false validation.** After `$C` and
`[MSG:Enabled]`, a status beginning `<Check0|` or `<Check,Idle|` allowed `G1 X1 F100` and
`check_passed`. A valid Idle reply prevented the job write and a valid Check reply permitted it.
`grbl_protocol.py:342–354` accepts a leading state word; `Sender.py:9595–9607` uses it. The later
drain at `grbl_client.py:1420–1429` catches a *new* contradictory report, not this consumed one.
The fake was in Check. Actual physical motion from this malformed state was not demonstrated.

With valid Check entry, return `ok` then an extra `error:20` for the final line, together or split
between `err` and `or:20`. Both returned `check_passed`. A sole error failed Check; a clean OK
passed. Normal streaming rejected the same extra error. `grbl_client.py:688–693` ignores an unowned
error in Check; `Sender.py:9681–9697` sees an empty error list.

**Required result:** require an unambiguous supported Check state through dispatch, and fail
validation on an unexplained error even if all expected acknowledgements have arrived. Keep
line-attributed errors distinct from transport loss.

### R7. A second question can invalidate automation approval — high, confirmed

**Paths 16, 21–22, 32.** Measure a removable plate and Clear the measurement, which leaves the
plate question outstanding. Approve `flatcam_machine_spindle` at 1,000 RPM. While the later native
plate question is open, change the spin box to 12,000 RPM, then answer Yes. The recorded command
was **`M3 S12000`**. Revoking the test client's machine permission during that same question still
produced `M3 S1000`. An unchanged approval produced `M3 S1000`; advancing the safety generation
prevented a write. The initial local approval was simulated; the second question used the real
nonmodal Qt event loop and a connected spin box.

`appMCP/Machine.py:177–211` compares the snapshot after its own confirmation, then calls the native
handler. `appGUI/MachineQuestion.py:8–53` deliberately lets the operator use the application.
`Sender.py:5847–5884` checks machine identity but lacks the approved RPM and client permission.
`Sender.py:3578–3589` rereads the widget. A cancelled native path can also return `None`; MCP can
return `requested: true, completed: false` without a write. This response does not claim completion.

**Required result:** carry the approved values and authorization through every nested question and
recheck immediately before the effect. Reject a changed request and report native refusal accurately.
Do not make Stop inaccessible while waiting.

### R8. Pendant state can expire before receipt or while answering a question — high, confirmed

**Paths 19–20.** The test passed request bodies through `PendantServer.checked_command()` and the
Sender's GUI handler with simulated ports. A jog composed for the previous machine, received within
the permitted two seconds after replacement, wrote `$J=G91 G21 X1.0000 F600.0` to the new port.
An already queued request tagged with the old session was correctly dropped. A five-second-old jog
number was refused. A newly numbered request with a ten-second-old controller report still jogged
when the snapshot said `fresh=false`.

Resume with a 60-second-old displayed sequence, or with a stale controller report, wrote `~`.
The GUI correctly dropped a request that had spent ten seconds in its queue. Switching to
monitor-only during the plate question still allowed `~`. A fresh, authorized held job resumed.

`SenderPendant.py:235–290`, `Sender.py:9971–9989,10050–10133,10197–10217`:
the page hides unavailable actions, but the server checks the displayed timestamp only for jog.
Receipt tags the request with the then-current machine; the subsequent age check starts at receipt.
Resume has no equivalent of the later jog/zero/Home guard. A delayed or direct request can therefore
outlive the displayed state. No live network controller or complete browser session was used here.

**Required result:** bind movement, reference writes and cycle start to the displayed machine and
current verified state; expire that authority through the last question and write. Keep protective
Hold and Stop usable. Resume being available without the optional jog/Home/zero permission is
documented behaviour and is not the defect.

### R9. E-Cut can seek with an active probe and accept an out-of-range hit — high, experimental

**Path 44.** With experimental sensors enabled, use the memory sensor board and
`G21 G90 G38.2 Z-0.005 F6` at 51,200 counts/mm. The native target is −256 counts.
Active at the initial poll caused refusal and no seek. Active on the second poll, before the first
target, still produced a −256 target and a successful probe reply. Reactivating before the slow
second seek also emitted that target. The test recorded the active input at packet submission.

Separately, a stationary hit of −384 counts was accepted and returned by the direct probe API as
−0.0075 mm. A normal −128 hit gave −0.0025 mm with a bounded automatic retract. The two-pass trace
for the outlier was seek −256, retract −128, seek −256, retract −128. There was no backlash in this
case. The contact source is stationary controller counts, not a firmware-latched contact.

`ecut_controller.py:1803–1848,1965–1996` checks initial inactivity once and accepts the requested
switch level without first proving the observed counts are on the permitted search interval.
**Required result:** validate raw and debounced input as appropriate at each seek, distinguish
retract from seek, validate signed displacement and backlash-adjusted limits, invalidate incompatible
results and retain a bounded release path. The board's real stop distance was not measured.

## P — position, reference and persistent state

### P1. Set Zero after an edge probe can use the wrong report scale — high, conditional

**Paths 23, 34–35.** A +X edge at 25 mm, 1 mm radius, contact at 24 and pulled-off machine X=22
requires `G10 L20 P1 X-3`. That set the simulated origin to 25. With a known metric cache, leave
the active command mode G21 but change reporting to inches between probe and Set Zero without a
Sender-observed setting or owner transition. The report now says X=0.8661. The sequence was
`$G`, `$#`, `?`, `G10 L20 P1 X-24.1339`, `?`. No `$$` refresh occurred. The simulated origin
became **46.1339 mm**, an error of 21.1339 mm. A typed `$13=1` that the Sender observed blocked
the stale result, as did Home. Detected owner release also has a units-refresh path.

`Sender.py:7373–7434,6135–6173` compares two cached values and then uses the probe's saved scale.
If live G92 was explicitly nonzero, no write followed. If its record disappeared while WCO was
inconsistent, or the new G54 record included a 90° rotation, a `G10` still went out.
`grbl_protocol.py:148–199` supplies zero for absent G92 and records rotation separately. Missing
optional fields can be legitimate; the problematic evidence is a contradiction or an unsupported
transformation. The fake did not implement physical rotation or a hidden nonzero G92. No numerical
error is claimed for those two variants.

**Required result:** obtain coherent live report units, active WCS, offsets and machine position
at the write. Verify supported transforms, preserve valid changes of WCS expressed in machine
coordinates and require re-probing when the necessary reference cannot be established.

### P2. Dedicated E-Cut Home can establish a false zero — high, experimental

**Path 43.** In homing mode 1, with a dedicated Z_HOME stuck active at +51,200 counts, the board
model accepted the HOME request but did not move. The engine sent SET_POSITION, reported `ok`,
marked Z homed and set its count to zero. A normal switch transition completed, no switch contact
failed, and mode 2 with the same stuck switch failed its release and left Z unhomed.

`ecut_controller.py:1720–1750,1968–1996` gives a shared home/limit switch a release test before
seek. With a dedicated switch, mode 1 can satisfy the level test immediately and skip release.
No independent transition proves the reference. This experiment used an enabled sensor configuration
and a failed switch, not the normal mode-2 release cycle.

**Required result:** refuse a stuck dedicated input or perform an explicitly bounded safe release
and fresh approach before assigning coordinates. Preserve legitimate shared-switch recovery.

### P3. Check is capable of persistent coordinate changes — confirmed side effect, conditional risk

**Paths 08, 23, 25.** Starting a Check job containing `G10 L2 P1 X10` passed and moved neither
virtual machine, yet G54 X was 10 after leaving Check, previously zero. An ordinary checked `G1`
left it at zero. Both virtual controllers also accepted `G28.1`; persistence of that specific point
was not measured in this trial. GRBL has coordinate-storage writes independent of motion suppression.
`SenderUI.py:847–848` promises validation without motion. It does not promise that EEPROM is unchanged.

This is an important operational distinction even if a later Start refreshes the frame. The test
does not prove a later wrong cut. Qualify or exclude persistent writes in physical Check, make
the effect explicit to the operator, and invalidate dependent data on any such change. A job
containing a separate `$C` or `$H` controller line was correctly refused before any write.

## Counter-review: what did not become a separate high-severity finding

| Candidate | Downstream check and disposition |
|---|---|
| Raw console cycle start during deceleration | With no locally owned job and `Hold:1`, the console sent `~` plus newline where the button refused. Both routes blocked dirty, recovery, pending reset and handwheel ownership. GRBL requires hold completion when processing cycle start. **Confirmed host guard inconsistency; medium.** No proof that stock GRBL resumed while braking. See `Sender.py:3258–3314,6402–6404,7037–7070` and `grbl_client.py:1612–1623`. |
| Reconnect picks a different endpoint | A reduced controller fixture passed a changed same-backend port name to the connect starter; a backend change cancelled the timer. `Sender.py:1814–1849,2028–2084,2750–2787` reads current controls. Endpoint changes are possible between attempts. No automatic job restart was observed. **Conditional target-selection risk**; bind retries to the intended endpoint or require explicit reselection. Real serial/network handshakes remain open. |
| Any failed probe must prevent all escape moves | Too broad. A known, stationary, unambiguous pose can allow an upward recovery lift. Existing tests refuse a contradicted acknowledgement and downward recovery. Do not remove safe escapes to fix R4. |
| Any reported position discrepancy proves collision | Rejected. Report precision, step size, probe deceleration, WCO and deliberate E-Cut retract matter. R4 uses a wrong-direction difference of 1.4 mm and an entirely missing lift. R3 establishes a false profile result independently of a physical collision. |
| A timeout, stale command or false “requested” response proves motion | Rejected without a byte, board packet or downstream effect. Changed safety generation prevented the tested automation write. Delayed requests captured before port replacement were dropped. |
| A passing default arc, a small positive arc, or an allowed rotary warning proves coverage of all arcs | Rejected. The R3 calculations concern native GRBL arithmetic. Split geometry, grblHAL numerical dialects, E-Cut counts and rotary distance have different rules. |
| Stop or Check can be certified by the last host command | Rejected. S1 shows why the powered peer must run through reset and startup. An acknowledged line can also precede physical completion or a later alarm. |

## Historical verification

I reviewed the post-refactor history, changes in safety-related modules and test additions. I ran
selected current behavioural tests and independent examples against read-only Git archives of the
Sender, common plugins, machine-profile modules and MCP, using the current test harness and other
current dependencies. This isolates those implementation changes; it is not a full historical
installation. Each production commit has at least one before/after behavioural witness below.
A test that could not construct an older object is not credited as a reproduced hazard.

| Revision | Safety scope and reproduced change | Permanent evidence at current HEAD and remaining boundary |
|---|---|---|
| `9fc68ecd` | Damaged status/ownership, completion estimates, initial modes, E-Cut limit/backlash, probing, maps and profile feeds. `G4 P1 X150` lacked the expected out-of-bed violation at `fd23451e`; the new code detected it. | `test_the_axis_words_of_a_dwell_move_the_machine_and_are_checked`, `test_a_feed_mode_that_is_not_mm_per_minute_never_passes_the_feed_limit`, `test_a_contact_outside_the_probe_range_is_not_published`, `test_the_backlash_take_up_of_a_limit_jog_stays_within_the_cap`. Older `Setup` lacked `feed_mode`; the present completion-estimate test also expected later behaviour. R4–R5 remain. |
| `fc2fa857` | Test harness only: changed application binding setup and introduced the Sender selection. | Checked the runner and exercised both phases. Standalone CNC Job export was run separately. No production safety change. |
| `cd3ab9ae` | Automation planning document only. | No controller change. Used as the immediate parent for the next comparison. |
| `5e0df118` | Restart lift in restored frame, active profile, unit-sensitive jog, queue reset and levelling. The parent placed the relevant lift after XY and failed a changed-profile resume and a blocked writer reset case. These cases passed after the change. | `test_resume_raises_in_the_restored_work_frame_before_xy`, `test_resume_requires_the_original_profile_even_after_confirmation`, `test_reset_rejects_a_write_waiting_for_queue_space`. The separate new-TLO case already passed in the parent. R2 concerns speed after the lift. |
| `bfd34844` | Wire framing, recovery, queued pendant, tool and levelled re-entry, offset ordering and E-Cut interlocks. Replayed incorrect cancellation coordinates, a ridge cleared by only 0.5 instead of at least 1.30001, a partial last reply, an unreleased probe and a coolant interlock. Selected failures reversed. | `test_offset_cancellations_take_effect_after_the_block_motion`, `test_extended_wcs_selects_the_stored_or_programmed_offset`, `test_levelled_restart_clears_the_ridge_between_live_and_target_xy`, `test_partial_record_after_last_ack_times_out`, `test_probe_still_triggered_after_retract_invalidates_measurement`, `test_realtime_coolant_interlocks_allow_switching_off`. **Introduced R2.** |
| `ba2b9b5a` | Embedded real-time bytes, disconnect, restart/feed, precision and E-Cut rounding. The earlier console let command bytes through comments; the corrected case passed. A rounded E-Cut excursion no longer switched flood on before refusal. | `test_console_rejects_native_realtime_bytes_even_in_comments`, `test_rounded_target_outside_limit_refused_before_flood`, `test_disconnect_requires_confirmed_spindle_stop_after_job`. A present-day padded-settings assertion still failed at this intermediate revision and passed by `4305d445`. S2 and standalone `~` are distinct. |
| `1e6e026e` | End of program, tool parsing, unknown/linear A, status ownership and homing. Replayed a move after end, missing A confirmation, tool digits joining a prior move, and a pending Hold before homing retract. The selected cases passed after the change. | `test_program_end_before_arc_refuses_start_and_restart`, `test_linear_or_unknown_a_before_units_needs_start_confirmation`, `test_tool_digits_do_not_join_the_preceding_move`, `test_pending_hold_after_seek_prevents_homing_retract`. S3 output starts continued to pass through. |
| `4305d445` | GRBL near-full arcs, probe evidence, macros and E-Cut queues. On the preceding revision an extra error could be followed by `G0 X1` or a recovery move. The corrected cases blocked them, including fragmented input. Large-coordinate arc and queued-command tests also changed from failing to passing. | `test_macro_stops_on_error_after_ok`, `test_contradicted_probe_ack_blocks_recovery_retract`, `test_grbl_arc_end_rounds_to_start_at_large_machine_coordinates`, `test_failure_discards_queued_lines_but_keeps_realtime_controls`. R4 and R6 use different consumers. |
| `9ab57001` | Shutdown, approvals, measurement, reference invalidation, jog, modal and numeric checks, E-Cut and levelling. Malformed MPG previously let the stream finish; now only explicit `0` permits the next move. A stale tool-command recheck previously sent `~`. Leading-zero numeric cases also changed from failing to passing. | `test_only_explicit_mpg_zero_allows_the_next_move`, `test_resume_needs_consistent_modes_and_current_tool_commands`, `test_grbl_leading_zeroes_count_towards_the_digit_limit` and the paired tests in `tests/test_sender_rules.py`. **Introduced the first R3 false full verification.** The rapid-positioning M6 control now works; the feed approach still fails. |

### Attribution and limits

- **New behaviour verified across revisions:** `5e0df118` restored S1000 in the R2 example;
  `bfd34844` emitted `M5 S0` and the bare M3 before the plunge. The same wrong speed remained at
  `1e6e026e`, `4305d445` and HEAD. The improvement for a rapid between M6 and M3 does not cover
  the feed approach. The original source itself specifies a positive modal speed.
- **New loss of a warning:** the first R3 case was `PARTIAL` at `fd23451e`, `1e6e026e` and
  `4305d445`. Declining confirmation kept all three lines off the wire. At `9ab57001` the identical
  input became `CHECKED`, no confirmation was requested and all three went out. This is a regression
  in verification, not a claim that the previous version unconditionally prohibited the job.
- **Older residuals:** the radius and large-G92 examples were already fully checked at the refactor
  boundary. The earlier archive also exhibited the origin contradiction, malformed Check acceptance,
  extra Check error, centre and grid discrepancies, unowned Jog disconnect and post-end outputs.
  The coordinate-after-end case stopped reproducing at `1e6e026e`. No introduction date is claimed
  for the other findings solely from line history.
- The current permanent suite covers many individual corrections. Several tests assert only dispatch,
  a modal token or a known fixture branch. They do not prove every subsequent effect. The historical
  comparisons are representative per commit; individual old failures without reproducible input, all
  former development trees and every subcase of every historical change were not independently replayed.

## Motion inventory and coverage

### Where actions reach a controller

| Table IDs | Entry points and effects traced |
|---|---|
| 01–06 | GUI quit and restart, language restart, headless/process end, save or update, project replacement, panel hide, focus/key release, toolbar Stop, E-Stop, second Stop, disconnect and loss. `appHandlers/appLifecycle.py:473,611`, `appTranslation.py:330`, `appCommon/Headless.py:254`, `flatcam.py:237–260`, `Sender.py:513–592,1971–2007,2717–2797,9712–9750`, `SenderKeys.py:100–150`. Exit uses registered shutdown; interactive stop, jog cancel and disconnect have different paths. |
| 07–11 | Reset, unlock, Home, partial Home, stored startup, Hold/Door, single block, M0, native Tool, owner release, timeout and recovery. `Sender.py:6194–6258,6288–6340,6651–6720,6944–7085,9162–9410`, `grbl_client.py:1273–1333,1464–1522,1978–2021`. Check emitted bytes, pending acknowledgements and firmware actions after reset. |
| 12–18 | Fixed, held, diagonal, linear/rotary A, limit and origin jog; console, macro, spindle edits, I/O, coolant, overrides, queued tool commands. `Sender.py:3258–3314,3428–3520,3578–3734,4022–4435`, `SenderIO.py:320–367,462–538`. Effects include `$J`, `0x85`, `!`, `~`, line transactions, stream-owned commands and real-time toggles. |
| 19–23 | Pendant status and command handlers, approved automation actions, connection/settings writes, WCS and work zero. `SenderPendant.py:235–290`, `Sender.py:3834–3926,6128–6178,9971–10133`, `appMCP/Machine.py:60–211`. Approval and receipt are separate from physical dispatch. |
| 24–30 | Direct, checked and single-block streams, Start from line, host and native tool changes, calibration, line splitting, levelled jobs, arcs, canned-cycle transformations and post-end effects. `SenderGen.py:311–323,340–660,782–820,1074–1290`, `Sender.py:7855–8040,8565–8670,8754–8905,9162–9709`, `output.py:158–183,205` and `grbl_client.py:137–149,680–706`. Follow preamble, transformed text, feed, S, dwell, replies and final modal state. |
| 31–36 | Fixed and removable plate, Apply/Clear, grid and precision probing, probe-then-Start, edge, centre, Set Zero and recovery lifts. `Sender.py:5333–5370,5596–5884,7167–7445`, `grbl_client.py:2022–2265,2272–2459,2554–2590,2660`. A stale result can be dangerous even if its producer never cuts. |
| 37–39 | Map import/export and interpolation, camera registration, generated and manually edited probing text, CNC Job, automation and Tcl export, virtual and host simulation. `Sender.py:4936–5010,8387,10481–10580,10830`, `appPlugins/ToolLevelling/Levelling.py:526,677`, `appPlugins/Common/levelling_core.py`, `appPlugins/Common/levelling_interp.py`, `appObjects/CNCJobObject.py`. Indirect paths change future commands, coordinates or files. |
| 40–46 | E-Cut serial-like line interface, prepared upload and worker, home/reference, native probe, stop, calibration, limit recovery, continuous jog, planner/backlash, spindle, coolant, physical masks and tool confirmation. `Sender.py:2961–3135`, `ecut_sender_port.py:241–252,358–414,570–650,1109`, `ecut_gcode_engine.py:594–642,1740–1798`, `ecut_controller.py:1720–1750,1803–1848,1965–1996`, `ecut_planner.py`. The final evidence is the simulated board target, output, FIFO or reference. |

### What the runs establish

**Direct** means an additional transaction or independent calculation in this audit. **Suite**
means existing tests ran in the named area. **Inspected** has no claim of end-to-end execution.
Rows are bounded combinations, not a Cartesian product of every column.

| Controller and transport | State, units and frame | Motion, change or interruption | Evidence and remaining gap |
|---|---|---|---|
| GRBL fake byte stream | Idle, G21 G90, metric and `$13` inch reports, WCO, conflicting position/pins | Origin, edge, centre, grid, clearance, G92, setting change, Home | Direct R4–R5, P1; suite includes report rounding, fine probe and recovery. Rotated physical coordinates and precise motor overshoot open. |
| GRBL fake byte stream | Check, Idle, damaged token, final line | `$C`, normal vs checked run, lone, buffered and fragmented errors | Direct R6; suite covers partial records, alarm and ownership. Real UART truncation and scheduling open. |
| Virtual GRBL and grblHAL in memory | Idle, Check, full Home; metric G54; empty or programmed startup | Quit with peer powered, Check exit, G10, end with M3 or M8 | Direct S1, S3, P3. Virtual clock advanced through completion. No conclusion for vendor-specific startup locks or driver wiring. |
| GRBL sender with machine-profile fixture | Native XY, metric G54, absolute, relative, G92, I/J and R | Tiny turn, diametric arc, accumulated moves, large offset | Direct R3 and independent GRBL math. Other planes, inch equivalents, corrections and firmware combinations of these vectors open. |
| GRBL host pause, fake port and virtual replay | M6, positive approach, modal S, removable/fixed plate | Start, pause, Resume, plunge, main spindle versus I/O and stale display | Direct R1–R2, including modal readback at cutting depth for R2. Suite covers TLO, maps, fixed plate, dwell and command ownership. Actual RPM and spin-up time open. |
| grblHAL simulation and scripted reports | Native Tool, Hold, Door, A axis, MPG, SD | Fenced replies, command changes, blocked errors, release and recovery | Suite and archive replay of native Resume and MPG. Direct virtual end/startup cases. Physical native USB/serial, TCP and firmware variants open. |
| GRBL-like serial interface, host side | Jog, Home, Tool, Run, Hold:0/1, recovery, replacement session | Operator disconnect, typed and button Resume, reconnect endpoint | Direct S2 and counter-tests. Retry starter stubbed. Serial DTR/reset timing, native interface and TCP drop or half-close on a controller open. |
| Pendant and automation → simulated sender | Fresh/stale report, held job, replaced port, plate question | Delayed command, monitor-only, changed RPM and revoked permission | Direct R7–R8 at parser/dispatch and Qt boundaries. Suite includes application workflows. End-to-end browser, remote client and real network timing open. |
| E-Cut API, engine, adapter and memory board | Experimental switches, mode 1/2, Z counts, idle, alarm, retained plate | Home, stuck switch, initial and second probe seek, outlier, output write | Direct P2, R9 and R1. Actual firmware debounce, stopping distance, PWM and pin function open. |
| E-Cut memory queues and planner | Prepared/line streams, hold, door, limits, backlash, A and interlocks | Reset during upload, partial commands, queue saturation, lost RX, USB faults, output timing, calibration and M6 | Suite and selected archive replay. See `tests/ecut/test_ecut_sender_port.py:245–271,769–813,944–990,1030–1186,1315–1512` and `tests/ecut/test_ecut_sensors.py:274–424`. Board FIFO, step counts under load and electrical behaviour open. |
| Application and generated files | Project replacement, delayed close, map, camera, selected profile, metric/inch and current source | Restart, cancelled save, late callback, split and levelled moves, Tcl/MCP/CNC Job exports | Suite, selected historical comparisons and source inspection. No cross-product of every save failure, imported file, cutter, frame, editor and interruption was run. |

### Evidence for each permanent test row

The three columns refer to the exact pairs in section 8 of `tests/README_gates.md`.
**Test** means at least one branch exercised by the existing suite; **Direct** means an additional
case exercised here. **Review** means source inspection only. **Open** means there is no verified
result for that pair. A finding ID supersedes these labels when a counterexample was observed.
An asterisk marks a conditional risk or a narrower demonstrated effect. Even a passing branch
does not certify every entry point grouped in the row.

| ID | Path | S | R | P |
|---|---|---|---|---|
| 01 | Process exit and restart | Test | Test | Review |
| 02 | Save, update and project | Test | Test | Test |
| 03 | Panel and input release | Test | Test | Test |
| 04 | Disconnect | S2 | Test | Test |
| 05 | Reconnect | Test | Endpoint risk* | Test |
| 06 | Stop and timeout | Test | Test | Test |
| 07 | Reset, unlock and Home | Test | Test | Direct |
| 08 | Controller startup | S1* | S1* | Review |
| 09 | Hold, Door and cycle start | Direct | Direct | Test |
| 10 | Single block and Next | Test | Test | Test |
| 11 | External owner | Test | Test | Test |
| 12 | Step and held jog | Test | Test | Test |
| 13 | Return to origin | Review | R5 | Direct |
| 14 | Console | Direct | `~` during braking* | Direct |
| 15 | Macro | Test | Test | Test |
| 16 | Main spindle and RPM | Test | Test | R7* |
| 17 | I/O tab | Test | R1 | R1* |
| 18 | Overrides | Review | Test | Open |
| 19 | Pendant motion | Test | R8 | R8 |
| 20 | Pendant job controls | Direct | R8 | R8* |
| 21 | Automation actions | Test | Test | Test |
| 22 | Automation spindle | R7 | R7 | Direct |
| 23 | Configuration and WCS | Review | Test | P1* |
| 24 | Start and program end | S3 | Test | Test |
| 25 | Check | Test | R6 | P3* |
| 26 | Restart from line | Test | Test | Test |
| 27 | Native motion and profile | Direct | R3 | Test |
| 28 | Splitting and levelling | Review | Test | Test |
| 29 | Host M6 | Test | R2 | Test |
| 30 | Native tool commands | Test | Test | Test |
| 31 | Fixed plate | Test | Test | Test |
| 32 | Removable plate | Test | Direct | Test |
| 33 | Grid and fine probe | Test | R4 | Test |
| 34 | Edge and centre | Test | R4, R5 | Test |
| 35 | Set Zero | Test | P1* | P1* |
| 36 | Recovery lift | Test | Test | Test |
| 37 | Map, camera and probe files | Test | Test | Test |
| 38 | Job and program exports | Test | Test | Test |
| 39 | Simulation and virtual mode | Test | Test | Review |
| 40 | E-Cut upload and queue | Test | Test | Test |
| 41 | E-Cut motion planning | Test | Test | Test |
| 42 | E-Cut jog and calibration | Test | Test | Test |
| 43 | E-Cut Home and reference | Test | P2* | Test |
| 44 | E-Cut probe | Test | R9* | Test |
| 45 | E-Cut M6 | Test | Test | Test |
| 46 | E-Cut outputs | Test | R1* | Test |

For row 33, the observed effect was publication of incompatible height data. Automatic cutting
from that injected sample was not demonstrated. For row 20, expired state was exercised on Resume;
delivery to a replacement port was demonstrated on jog. Rows 16 and 22 share the same native
spindle handler. For row 46, the board mask changed; no shaft rotation was asserted.

### What the passing tests leave open

These are examples of the difference between an existing assertion and the new case to preserve.
One useful control is `tests/test_grbl_job_control.py:1735` (row 10): an old Next press releases
no line of a replacement stream, and fresh presses finish it. Apply that same two-sided check to
the other delayed actions.

| Finding | Current permanent assertion | Additional observation needed |
|---|---|---|
| S1, P3 | `tests/test_grbl_job_control.py:175,3119,3148` exercises Check exit, shutdown writes and cancellation. `tests/test_sender_rules.py:2132` discards old reference knowledge. | Keep the peer powered through reset. Inspect its final position, output state and stored G54 with empty and active startup blocks and a persistent edit. |
| S2 | `tests/test_grbl_job_control.py:2916` requires a confirmed stopped spindle after a job. | Vary the reported activity with no local worker and a stopped spindle. Check control of the port. |
| S3 | `tests/test_gcode_sender_workflow.py:117` refuses an arc after a program end during preparation and restart. | Use an output-only tail. Read the resulting spindle and coolant modes after the last reply. |
| R1 | `tests/test_grbl_console.py:1762,4802,4928` covers the main spindle button and console, retired I/O requests and a stale coolant click. | Drive the I/O spindle controls through each plate state and check the E-Cut output mask via both writers. |
| R2 | `tests/test_sender_rules.py:1761` puts the bare M3 first after the change and looks for a restored speed before the plunge. | Insert M5 and a feed approach before M3. Track the **last effective S** at the plunge, including any intervening S0. |
| R3 | `tests/test_machine_profile.py:435` checks a near-coincident endpoint without an intervening G92. | Carry the parser's rounded state through offsets, radius construction and repeated additions. Compare the full sweep and the actual decision to send. |
| R4, R5 | `tests/test_levelling_tool.py:3136,3299,3771` checks out-of-range hits, cancellation between centre contacts and attainment of grid moves. `tests/test_gcode_sender_workflow.py:325` checks close during probe. `tests/test_grbl_console.py:2360` supplies a single reached Z. | Cross-check the in-range hit against the subsequent stopped pose. Repeat the grid clearance challenge on the centre path and the contradictory field challenge on origin and probe preflight. |
| R6 | `tests/test_grbl_job_control.py:361` checks loss of Check. `tests/test_grbl_console.py:3400,3429` rejects a contradictory reply during a macro or probe. | Vary the state token at Check entry and inject the extra terminal error in the Check stream itself. |
| R7, R8 | `tests/test_sender_rules.py:519,836,906` checks displayed jog age, same-machine plate answers and approved Start inputs. | Change the machine before receipt, or change authorization or speed during the last question. Inspect the machine and exact command that received approval. |
| R9, P2 | `tests/ecut/test_ecut_sensors.py:255,669,687,762` checks initial probe state, failed release, shared-switch escape and interruption before homing retract. | Move the fault to each seek boundary, vary reported counts and keep a dedicated mode-1 switch stuck throughout Home. |
| P1 | `tests/test_sender_rules.py:1255` checks the resulting edge origin after Home and a new probe. | Change only the reporting convention between measurement and Set Zero. Compare the physical origin in the fixture, including the accepted conversion case. |

### Verification record

The Windows `.venv` ran with a test-process guard blocking physical serial open, enumerated serial
ports, HID device access through the test bindings and non-loopback socket connects. Tests used
memory devices, fake serial interfaces, Qt and local test services. The supplied Sender runner
selects tests in `tests/run_sender.ps1:4–44`. No production behaviour was patched to pass the suite.

| Run | Result |
|---|---|
| `tests/run_sender.ps1 -Workers 4`, Windows Qt, serial phase | 597 passed; 1,030 subtests passed |
| Same command, parallel phase | 2,041 passed; 2,208 subtests passed |
| Sender selection combined | **2,638 passed; 3,238 subtests passed** |
| `tests/test_cncjob_export_gcode.py` separately | 99 passed; 271 subtests passed |
| Focused rerun selecting the 27 named historical regression tests above | 28 collected cases passed, including parametrization; 55 subtests passed. These overlap the Sender selection. |
| Initial offscreen Qt run | The rounded HUD Start-button pixel assertion failed at `tests/test_gcode_sender_workflow.py:1044`. Reproduced alone offscreen, passed alone on Windows Qt, then both full phases passed on Windows Qt. |
| Temporary position, protocol, pendant and edge checks | 17 failed safety expectations, 19 controls passed |
| Temporary tool, program-end, levelling and sensor checks | 7 failed safety expectations, 12 passed |
| Further Qt boundary, cross-path and E-Cut output/Resume checks | Separate batches: 9 failed and 13 passed; 8 failed and 21 passed; 3 failed and 15 passed. Several cases deliberately overlap. Some are conditional or stricter than the current policy; see the individual dispositions above. |

Failures in temporary tests mean the observed output differed from the stated safety expectation.
Do not sum them as defect counts. The independent reviews also ran focused subsets of the same suite.
The project-wide push gate, physical equipment, all historical builds and exhaustive fault timings
were not run. No project test budget, expected-failure list or release switch changed.

### Reproducing the important cases without hardware

Use the in-memory helpers at the audited revision. For each pair, start with a fresh fixture,
record writes from just before the request, process the queued worker and UI callbacks, then inspect
the final controller state. For a stopped or cancelled request, inject a delayed reply and try a fresh
valid request. The prohibited output must remain absent. Never load the example startup blocks on a device.

| Findings | Fixture and independent observation |
|---|---|
| S1, S3, P3 | Wrap `SenderVirtual.VirtualGrblPort` for each `grblhal` flag in a memory link whose host close leaves the peer powered. Use `make_stream_tool` from `tests/grbl_stream_helpers.py:19`, set the listed startup block in memory, advance its clock through the action and read peer position, G54 and `$G`. Use a new peer for each case. |
| S2, R5, R6 | `FakeGrbl`, `CheckFake` and `make_stream_tool` in `tests/grbl_stream_helpers.py`. Deliver reports through the normal parser. For Check change only the response to `?` after entry, or the final payload reply. Assert the job line, terminal outcome and port-open state separately. |
| R1, R7, R8 | Use `tests/test_sender_rules.py:669–697` and actual output buttons, a queued Qt answer to the second question, or a pendant request body and receipt session. Observe `written` and the simulated board's output mask. `tests/ecut/test_ecut_machine_settings.py:198–210` constructs the adapter with a memory board. |
| R2, R3 | `coolant_pause` at `tests/test_sender_rules.py:1419`, and `SenderMachineProfileBlockTest.make_stream` at `tests/test_gcode_sender_workflow.py:460`. Track modal S from transmitted words, and calculate the native path independently using the operation order above. |
| R4, R5, P1 | `FakeGrbl` and `AxisFakeGrbl` at `tests/test_levelling_tool.py:169–336`; `edge_tool` at `tests/test_sender_rules.py:1135`. Override only the specified status or contact. Inspect the first forbidden following command, published data and resulting physical origin in the fixture. |
| R9, P2 | `sensor_api` and `SensorBoard` at `tests/ecut/test_ecut_sensors.py:13–68`. Record each native target, logical input, actual counts, `SET_POSITION` and homed axes. Check the first and second seek separately. |

External reference: [GRBL v1.1h.20190825](https://github.com/gnea/grbl/tree/v1.1h.20190825/grbl).
Used `nuts_bolts.c:25,53–93` (numerical input), `gcode.c:552–598,746–780,1013–1035,1058,1091–1127`
(offsets, arcs, storage and end), `motion_control.c:42,98–174,259–317,369–384` and
`config.h:397,407` (Check, arcs, probing, reset), `spindle_control.c:158–159,201–204` (zero RPM),
`system.c:98–107,151–156,180–198,248–266`, `main.c:66–105` and `protocol.c:52–63,331–367`
(startup, reset, Home and cycle start). These sources describe that GRBL tag. They do not certify
a vendor build, grblHAL or an E-Cut controller.

## Convergence and release conditions

The work is **not converged for physical release**. Earlier repairs demonstrably improved
clearance, ownership, command cancellation, queue handling and recovery. The remaining failures
repeat the same missing decisions at different boundaries: a second route bypasses a gate, a later
question invalidates permission, an acknowledgement substitutes for position, or controller behaviour
differs from nominal source. Two changes introduced independently reproduced regressions. Counting
audits or passing tests alone cannot establish that these classes are closed.

1. **Freeze the exposed motion surface.** Identify the controller builds, transports and features
   proposed for release. Keep experimental E-Cut sensor and hardware functions separately restricted.
   Record the exact source revision, controller identity, settings and startup policy.
2. **Close the shared rules first.** Correct the failures at the three decision points above and
   at their consumers. Preserve valid maintenance, controlled retreat and immediate protective actions.
   Resolve each conditional risk by a verified guard or an explicit, enforceable configuration limit.
3. **Make the pairs executable.** Put controller-boundary assertions in the topical suites for every
   applicable entry in section 8 of `tests/README_gates.md`. Verify the failing case on the old
   implementation and both outcomes on the fix. Include the two introduced regressions. Run the
   Sender selection, export tests and required project gates on the frozen revision. Repeat an
   independent audit against the final emitted commands and post-reset controller state.
4. **Only then qualify a machine, under separate authorization and supervision.** A qualified operator
   must verify independent emergency isolation, identity, travel, limits, interlocks and an empty or
   independently verified benign startup configuration. Remove the cutter, isolate spindle power,
   keep the workspace clear and use conservative bounded motion in free space. Compare commanded
   and observed direction, scale, clearance, home and stopping behaviour. Exercise safe Hold, Stop,
   recovery, disconnect, reconnect and exit with no unrequested restart. Keep deliberate faults,
   unsafe startup scripts and out-of-bounds inputs in simulation. Abort on any discrepancy.
5. **Record evidence per combination.** Log firmware, transport, configuration, commands, observed
   motion, residual outputs, reference after interruption and operator sign-off. An untested variant
   stays unqualified. E-Cut additionally needs independent SH-9001 firmware identification, actual
   I/O polarity, sensor release, native target, FIFO, backlash and stop-distance verification.

The audit supplies the software evidence and refusal/acceptance criteria. No physical safety claim,
release authorization or change to the development switch follows from this report.
