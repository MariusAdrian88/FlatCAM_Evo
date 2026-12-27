# GCode Sender: test on the real machine

The automated tests use virtual controllers. Only this test can show how the Sender works with real hardware.

- Steps 1 to 15 come from the plan of 26.12.2026 (Task 11).
- Steps 16 to 20 are for the repairs of 27.12.2026 (commit `a492d897`).

**WARNING: Remove the tool and keep a hand on the hardware E-Stop. The software stop is the thing under test.**

**WARNING: Do step 9, the first cut, after all other steps. Before that, a defect can break a tool or the machine.**

Date: ____________  Controller and firmware: ____________  Commit: ____________

## Steps

| Done | Step | Action | Correct result | Measured result |
|---|---|---|---|---|
| [ ] | 1 | Jog, Home, Stop during a jog, `Pause` from a floating dock. | The machine stops each time. | |
| [ ] | 2 | Run a job in the air with the spindle on. Change the language and answer Yes. | Motion and spindle stop before the restart. | |
| [ ] | 3 | Pull the USB cable during a job in the air. | Write down what the machine does. | |
| [ ] | 4 | Edge probe, Home, "Set zero". | The Sender refuses. A new probe gives the correct zero within 0.05 mm. | |
| [ ] | 5 | M6 job with 2 tools: Measure, Resume without Apply, then Apply and Resume. | The first Resume is refused. The second uses the new Z. | |
| [ ] | 6 | Levelled job in the air, 5 mm above a board with a known slope. | The tool follows the slope. | |
| [ ] | 7 | E-Cut: feed hold at F3000, and a stop on a probe contact at the slowest feed. | Measure the travel. See "Measurements of step 7". | |
| [ ] | 8 | grblHAL, if available: native M6 with a jog during the change. Rotary A jog in inch units. | No motion at the next M6. The time of the rotary jog is correct. | |
| [ ] | 9 | After all other steps: first cut in scrap material. | Depth and position are correct. | |
| [ ] | 10 | Safety door or `Hold` at the M6 pause: open, close, Resume 2 times. Use E-Cut also, with `Pause`. | The first Resume moves nothing. The second continues the job. | |
| [ ] | 11 | E-Cut: read the homing Order in the settings, then Home all axes. Repeat with Z on its home switch. | The axes move in this order. Z leaves the switch and homes. | |
| [ ] | 12 | Pendant page on the phone: reload it, jog, Hold, Stop. | Each command works. A Stop always works. | |
| [ ] | 13 | Console: `$C`, then `$C` again. | No `!` and no Reset message. The Sender asks for a new reference where it needs one. | |
| [ ] | 14 | grblHAL, if available: a tool measurement or a probe that the controller refuses with an error, then a second try. `$$` during a native M6. | The second try works. Resume works after the M6. | |
| [ ] | 15 | Start from line in the air, 1 time with levelling. | The tool lifts, moves to X/Y, then goes down. | |
| [ ] | 16 | G54 job with an M6, in the air. At the pause, type `G55` in the console. Try Zero Z, Measure and Apply. | The Sender refuses each one, and the Z zero of G55 does not change. | |
| [ ] | 17 | GRBL or grblHAL: store `$N0=S1000`. Start the spindle at a different speed, then use Home and Check. Stop the spindle and use Home again. | With the spindle on, the Sender refuses and names the startup line. The speed does not change. With the spindle off, Home works. | |
| [ ] | 18 | E-Cut: grid probe and edge probe on a flat plate. Repeat with `$13=1`. | Each probe finishes with no Reset. The zero is correct within 0.05 mm. | |
| [ ] | 19 | E-Cut: do the limit switch procedure below. | See the procedure. | |
| [ ] | 20 | Levelled job with 2 tool changes, in the air. At each pause, set Z on the board with Zero Z where the height map is 0. Try Zero Z also at a point where the map is not 0. | Zero Z is refused where the map is not 0. The job resumes after each tool change and finishes. | |

After step 17, set `$N0` back to its earlier value. After step 18, set `$13` back to its earlier value.

## Limit switch procedure of step 19

1. Jog slowly with short steps toward the switch until the limit input is active. The axis must stop, and the Sender
   must show an alarm.
2. Press Reset while the switch is still active. The Sender must accept the Reset and ask for Home.
3. Try to jog toward the switch. The Sender must refuse, and the axis must not move.
4. Jog away from the switch and press Stop during this jog. The axis must stop.
5. Jog away again until the switch is free.
6. Try to start a job before Home. The Sender must refuse.
7. Home all axes. After that, jog and jobs must work again.

## Measurements of step 7

- **Feed hold:** the test on the virtual board gave a travel of about 26 mm at F3000. Write down the real travel.
- **Probe contact:** the PC reads the probe input, and the firmware does not stop the axis on contact. A slow PC can
  give more travel after the contact. Write down the real travel at the slowest feed.

## Known limits

- If you resume after a tool change with no new Z, the Sender asks no question. The job then uses the old Z.
- The Sender refuses Hold during console, macro and probe moves. Use Stop there.
- `M64` outputs stay on when you close the application.
