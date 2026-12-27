# Test gates

All commands run from the repository root with the project interpreter (`.venv/Scripts/python.exe` on Windows).
Never start the GUI (`flatcam.py`) for a gate. No test needs a display. The gates need `pytest-xdist`
(`.venv/Scripts/python.exe -m pip install pytest-xdist`).

Current suite: **4393 tests in 314 files** (`pytest tests --collect-only -q`). Areas: tcl 307, plugins 38,
objects 113, parsers 528, other 3407. Outcomes of the saved baseline: 4389 passed, 4 skipped (platform skips).

## 1. The 3 commands

| When | Command | Time (8 workers) |
|---|---|---|
| While you work on an area | `.venv/Scripts/python.exe -m pytest tests/test_<area>*.py -q -p no:cacheprovider` | seconds |
| Every commit | `.venv/Scripts/python.exe tests/gates/run_core.py` | about 35 s on a quiet machine, 60 s on a busy one |
| Before a push | `.venv/Scripts/python.exe tests/gates/run_gate.py` | about 1 to 2 minutes |

Also run `.venv/Scripts/python.exe tests/gates/check_gate.py` (identity gate, section 2) when a commit adds, renames or
removes tests.

- `run_core.py` runs every test file except the ones in `tests/gates/slow_files.txt` (section 5) with `run_gate.py
  --targeted`, 8 xdist workers, `--dist loadfile`, and compares the outcomes with `outcome_baseline.json`. A new test file
  is in the core by default.
- `run_gate.py` runs the whole suite and compares it with the baseline (section 3).
- `--workers 0` (both runners) runs 1 serial process. Use it to find a test that leaves a global state for the next
  files (a monkeypatch that is not undone, a timer, a singleton): such a failure shows only in a serial run.
- A test that measures time on the GUI thread fails on a busy machine. Wait for the state (a loop of `qWait(10)` with a
  limit), not for a fixed time, or mark it `@pytest.mark.timing` (runs only with `FLATCAM_TEST_TIMING=1`). A test that
  fails in a full run, passes alone and passes again in the next full run is such a case: fix the wait.
- Hardware tests are opt-in (`@pytest.mark.hardware`, `FLATCAM_TEST_HARDWARE=1`).

## 2. Identity gate (`check_gate.py`)

Collects the node ids, sorts every id into exactly 1 area and compares it with `tests/gates/collected_<area>.txt`.

| Area | Files |
|---|---|
| `tcl` | any test file that imports `tclCommands` (or patches a `tclCommands.` name); evaluated first |
| `plugins` | `test_paint*`, `test_clearing*`, `test_clipper*` |
| `objects` | `test_object_*`, `test_excellon_merge_contract*`, `test_project_file*`, `test_lifecycle*` |
| `parsers` | `test_*parser*`, `test_*import*`, `test_*e2e*`, `test_gerber*`, `test_pdf*` |
| `other` | everything else |

```
.venv/Scripts/python.exe tests/gates/check_gate.py            # gate: exit 1 if a saved id is no longer collected
.venv/Scripts/python.exe tests/gates/check_gate.py --update   # rewrite the saved lists
```

- A **removed** id fails the gate (exit 1). It passes only if the commit message names the removed test and says why.
  Then run `--update` in that commit.
- An **added** id is printed as information. Run `--update` in the commit that adds the test.
- An id that **moved** to another area (the area rules changed) is information, not a failure.
- Exit code 2 means pytest could not collect; fix that first.

## 3. Outcome gate (`run_gate.py`)

Builds a map `test id -> outcome` and compares it with `tests/gates/outcome_baseline.json`. A full compare fails when:
a baseline `passed` test is missing (and not in `removed_tests.txt`), a test fails or errors and did not in the baseline,
a new test does not pass, or a test skips/xfails and did not in the baseline (and is not in `allowed_skips.txt`).
`--targeted <pattern...>` runs only the files that match and compares those ids.

Files in `tests/gates/`:
- `removed_tests.txt`: `<test id>  # <reason>`, tests removed on purpose. Empty since the suite cut (the new baseline
  replaced the old entries). Add a line when a commit deletes a baseline test on purpose.
- `allowed_skips.txt`: `<test id>  # <reason>`, tests that may skip (platform or opt-in). Remove a line when its test
  id no longer exists.
- `selfcheck_run_gate.py`: run it after each change of `run_gate.py`.

## 4. Test budget (warning only)

`tests/gates/test_budget.json` holds `max_tests` (4850) and `max_files` (350): the counts at the suite cut plus 10%.
When the collected counts go over it, `run_gate.py` (full run), `run_core.py` and `check_gate.py` print a `WARNING`
block (counts and limit). The exit code does not change. Fold new tests into topical files; the owner decides whether
to raise `test_budget.json`.

## 5. Slow files and baselines

`tests/gates/slow_files.txt` lists the 30 slowest test files (one path per line, measured seconds as a `# comment`).
`run_core.py` skips them; `run_gate.py` runs them. To rebuild the list: run the full suite with `--junitxml`, sum the
`time` of the test cases per file, and list the slowest files until the rest runs in about 30 to 35 s with 8 workers
(the last measurement summed to about 225 s of test time for the core). `run_core.py --list` prints core and slow files.

Regenerate the baselines in the commit that changes tests, after a full run that passes with no failure:

```
.venv/Scripts/python.exe tests/gates/check_gate.py --update          # identity lists
.venv/Scripts/python.exe tests/gates/run_gate.py --save-on-pass      # outcome baseline (written only if the gate passed)
```

`--save-baseline` writes the baseline without a compare; use it only after the full run passed. If a test fails in the
full run, run it alone; if it fails alone too, fix it first. Never save a baseline with failures.

## 6. Fixtures for the unification tests

`tests/fixtures/unify/` holds the Gerber/Excellon files of the unification tests (`unify_mixed.gbr`, `unify_native.gbr`,
`unify_mixed.drl` and single-feature files). The "2 tools with the same diameter and different data" case lives in Python
(`make_same_diameter_excellon` in `tests/helpers_objects.py`).

## 7. Safety regression table (refusal + acceptance)

A machine-moving path is covered only with both sides of the same rule: a refusal test that blocks
the unsafe action and an acceptance test that allows the safe one.

- **S - Stop/exit:** retire pending motion on Stop or exit. A cancelled exit keeps the session.
- **R - Ready:** prerequisites (fresh state, valid modal/depth/speed, loadable profile, closed
  measurement) hold before motion starts or resumes.
- **P - Position and reference:** a change of reference, profile, settings, calibration, selected object or units
  invalidates cached references; they are not reused until re-established.

| Rule | Path | Refused - must block | Accepted - must allow |
|---|---|---|---|
| S | Restart (SR) | `test_cancelled_restart_leaves_the_job_running` | `test_restart_stops_the_machine_before_exec`, `test_restart_closes_an_ecut_port_before_exec` |
| S | Close during an update or save (`tests/test_shutdown_routing.py`) | `test_close_during_a_save_ends_a_held_jog_and_a_failed_save_keeps_the_machine`: a blocked or deferred close ends the held jog immediately | Same test: cancelled exit keeps the session usable; successful save permits exit |
| S | Project replacement (OBJ) | `test_kept_sender_stops_a_held_jog_without_stopping_the_machine` | `test_kept_sender_still_streams` |
| S/P | Queued stop (SR) | `test_stop_request_does_not_reach_a_later_session` | `test_second_stop_is_not_lost` |
| S/P | Reset and reconnect | `test_auto_reconnect_never_resumes` (FR) | `test_home_after_a_stop_then_a_new_start` (SR) |
| S | Mouse and keyboard (GC) | `test_a_stalled_gui_stops_the_held_jog`, `test_key_release_stops_continuous_jog` | `test_continuous_press_release_hide_switch_focus_and_stop_all_brake`: held input starts motion before release |
| S/P | Failed jog cancellation (GC) | `test_stop_continuous_jog_failure_latches_recovery_on_the_same_port`: the current connection requires recovery | `test_stop_continuous_jog_failure_on_a_stale_port_latches_nothing`: an old connection cannot put its replacement into recovery |
| R/P | Web pendant (SR) | `test_pendant_jog_of_an_old_state_is_refused`: expired state | Same test: current state; Stop and Hold remain available |
| R | Origin (GC) | `test_origin_jog_sends_xy_only_with_z_at_travel_height`: no XY before clearance | Same test: confirmed Z permits XY |
| R | First cut (SR) | `test_cut_before_the_first_z_word_is_refused` | `test_z_word_before_the_cut_is_accepted` |
| R/P | Restart from line (JC) | `test_restart_refuses_a_setup_that_changed_during_the_final_dialog` | `test_restart_streams_preamble_and_selected_arc_with_original_console_numbering` |
| R | Console, macro and spindle (SR) | `test_manual_cuts_wait_for_the_measured_z`: no cutting before Apply | Same test: status remains available, all three paths work after setup |
| R/P | Plate confirmation (SR) | `test_plate_answer_only_allows_the_original_cut`: expired approval | Same test: original session |
| R/P | Start approval (SR) | `test_start_keeps_the_job_approved_before_the_plate_question`: target, program or settings changed | Same test: unchanged job |
| R/P | Profile approval (SR) | `test_profile_approval_expires_on_home`: home during confirmation | Same test: original reference |
| R | Macro buttons (SR) | `test_macro_buttons_keep_maintenance_but_not_a_move_before_home`: movement before home while setup is open | Same test: maintenance commands |
| R/P | E-Cut confirmation | `test_ecut_confirmation_does_not_block_stop_or_confirm_a_replaced_request` (SR): changed request | `test_manual_tool_dialog_confirms_matching_request_or_cancels_job` (`tests/ecut/test_ecut_sender_integration.py`): current request with Yes |
| R | Held job, removable plate (SR) | `test_removable_plate_resume_of_a_held_job`: button, pendant and Space refuse an unapplied measurement | Same test: Apply and acknowledge before resuming |
| R/P | Native tool-change Resume (`tests/test_grbl_toolchange.py`) | `test_resume_needs_consistent_modes_and_current_tool_commands`: conflicting modes, a changed profile or a tool command during approval prevents cycle start | Same test: retry with current settings |
| P | Home (SR) | `test_new_reference_drops_the_edge_result`, `test_probe_result_of_before_the_home_is_not_stored` | `test_refused_home_keeps_the_edge_result`, `test_set_zero_after_a_new_probe` |
| R/P | Edge probe (LT) | `test_initial_contact_or_incremental_mode_blocks_edge_motion` | `test_directional_contact_is_published_in_work_units` |
| R | Height map (SR) | `test_height_map_refuses_a_real_position_error` | `test_height_map_accepts_the_nearest_motor_step` |
| R | Touch plate (SR) | `test_touch_plate_zero_needs_a_travel_above_it`: insufficient clearance | Same test: travel above the plate |
| R/P | Probe export (LT) | `test_probing_gcode_travel_guard_and_positive_acceptance`, `test_manual_probing_clearance_parsing`: unsafe travel | `test_save_regenerates_stale_probing_text`, `test_save_preserves_manual_probing_edit_and_refuses_after_parameter_change` |
| R | GRBL numeric bounds (MP) | `test_grbl_leading_zeroes_count_towards_the_digit_limit`: controller endpoint outside bed, or unidentified firmware with an unsafe interpretation | Same test: known 8- or 9-digit controller with an in-bounds endpoint |
| R | Modal reports (MP) | `test_conflicting_controller_modes_never_send_motion`: initial or refreshed conflict | Same test: consistent modes |
| R | Rotary axis (MP) | `test_a_axis_is_a_warning_with_a_4_axis_controller`: no fully checked result for A | Same test: preceding linear move verified; `test_rotary_jog_has_no_unit_scale` (SR) |
| R | Split and levelled arcs | `test_impossible_and_over_budget_arcs_remain_unsplit_and_fail_strict` (LV) | `test_g3_quarter_arc` (LA) |
| R/S | E-Cut M6 | `test_arc_block_conflicts_before_motion` (EE), `test_stale_tool_confirmation_cannot_confirm_later_change` (EP) | `test_prepared_real_job_preserves_m6_confirmation_and_reset` (EP) |
| R | E-Cut arc turns (EE) | `test_arc_block_conflicts_before_motion`: shared dwell parameter | `test_arc_p_word_adds_full_helical_turns`, `test_tiny_distinct_arc_endpoint_is_not_a_full_turn` |
| R/P | E-Cut settings (EE) | `test_overflow_preserves_coordinates_and_modes` | `test_g10_l20_sets_work_coordinate_at_current_machine_position` |
| R/P | E-Cut calibration (EM) | `test_calibration_move_uses_applied_revision_and_refuses_dirty`: unapplied settings | Same test: applied revision |
| S | Jog under hold | `test_hold_stops_a_jog_without_recovery[held]` (SR): Hold sends the 0x85 jog-cancel, no `!`, no recovery, and no further jog packets | Same test (SR): after the hold, the next jog (`xplus`) is taken |
| R/P | Automation machine approval (jog/start) | `test_machine_approval_jog_start_recheck_session_and_permission` (AG): connection session, session or permission changed at confirm gives `stale_approval`/`permission_denied` and no jog/start call | Same test (AG): current session and permission give `ok` and the jog/start method is called |
| R | Host M6 tool change, open measurement | `test_open_measurement_blocks_the_cut` (SR): with a measurement open, including resume at the M6 pause, nothing is sent and start/resume stay disabled with the apply/clear reason | `test_applied_or_cleared_measurement_permits_resume` (SR): after Apply (G10 written) or Clear, resume returns True and the plunge uses the measured offset |
| R/P | Macro profile check (MP) | `test_macro_outside_the_bed_is_refused`, `test_macro_approval_requires_the_checked_profile`: no move outside the bed or after the profile changes during confirmation | Same tests: an in-bounds move proceeds with the checked profile |
| R | MPG handwheel state | `TestStream.test_only_explicit_mpg_zero_allows_the_next_move` (GP): MPG values other than exactly `0` (`1`, `1x`, `1`+NUL, empty, `0x`) give an error and the next move is not written | Same test (GP): MPG `0` allows both moves to be written |
| P | Machine-profile change | `test_a_changed_profile_makes_the_job_stale` (MP): changed profile facts make the job stale | Same test (MP): an unchanged profile leaves the job not stale |
| P/R | G-code export against the active profile | `test_a_job_outside_the_bed_of_the_machine_profile_is_not_saved_and_not_renamed` (EXP): outside the bed the export fails, no file is written and the name is unchanged | `test_a_job_inside_the_bed_of_the_machine_profile_is_saved` (EXP): inside the bed, both the button and Tcl files are written |
| P | Camera registration apply | `TestCameraRegistrationWorkflow.test_apply_applies_with_the_current_reference_and_is_invalidated_by_a_changed_one` (CAM): work offset changed before apply, `apply_registration` is not called and the pending registration is cleared | Same test (CAM): current reference, `apply_registration` is called once with the fit |

Run `tests/run_sender.ps1` for the Sender selection. The full gate includes the standalone export tests.

| Key | Test files, in order |
|---|---|
| SR, MP, OBJ | `tests/test_sender_rules.py`, `tests/test_machine_profile.py`, `tests/test_object_workflow.py` |
| GP, GC, JC, FR | `tests/test_grbl_protocol.py`, `tests/test_grbl_console.py`, `tests/test_grbl_job_control.py`, `tests/test_grbl_frame.py` |
| LT, LV, LA | `tests/test_levelling_tool.py`, `tests/test_levelling.py`, `tests/test_levelling_arc_g91.py` |
| EE, EP, EM | `tests/ecut/test_ecut_gcode_engine.py`, `tests/ecut/test_ecut_sender_port.py`, `tests/ecut/test_ecut_motion_dialog.py` |
| EXP, CAM, AG | `tests/test_cncjob_export_gcode.py`, `tests/test_camera_calibration.py`, `tests/test_automation_gcode.py` |

### Audit 7 regression tests

The path numbers refer to section 8. These are entry points for reproducing the findings in
`docs/SENDER_SAFETY_AUDIT_7.md`. Run the surrounding topical suites for the acceptance controls.

| Finding | Paths | Tests |
|---|---|---|
| S1 | 01, 07, 08 | `TestStartupSafety` in `test_grbl_simulation.py`, including powered peers after close, stale Idle and rejected discovery |
| S2 | 04, 05 | `test_reconnect_keeps_the_connected_endpoint_until_explicit_action`, `test_native_hold_all_ui_exits_cancel_without_a_later_segment` |
| S3 | 24, 26 | `test_program_end_refuses_an_output_start_after_end`, `test_program_end_keeps_comments_and_output_stops_valid` |
| R1 | 17, 46 | `test_spindle_start_after_the_status_aged_writes_nothing_but_m5_is_allowed`, `test_mapped_ecut_settings_output_rechecks_setup_plate_and_freshness_at_dispatch` |
| R2 | 29 | `test_m6_speed_at_the_cut_with_an_approach_before_the_start`, `test_m6_cut_after_an_approach_without_a_program_speed_is_refused` |
| R3 | 27, 28 | `test_native_grbl_numeric_path_cannot_be_fully_approved_outside_bed`, `test_native_small_arc_center_rounding_is_bounded_not_unverified` |
| R4 | 33, 34 | `test_stopped_position_behind_the_contact_is_not_published`, `test_unattained_lift_stops_before_the_lateral_return` |
| R5 | 13, 33 | `test_ambiguous_status_cannot_confirm_a_safe_position_or_clear_probe`, `test_origin_jog_rejects_conflicting_clearance_evidence` |
| R6 | 25 | `test_check_entry_requires_an_unambiguous_check_state`, `test_check_terminal_contradiction_cannot_be_hidden_by_the_last_ok` |
| R7 | 22, 46 | `test_machine_spindle_approval_survives_native_question`, `test_machine_spindle_rechecks_actual_worker_and_fresh_retry`, `test_queued_spindle_approval_expires_before_board_dispatch_and_fresh_retry` |
| R8 | 19, 20, 32 | `test_pendant_display_is_bound_at_receipt_and_dispatch`, `test_pendant_resume_cannot_use_another_jobs_display`, `test_pendant_host_resume_authority_survives_async_only_while_current` |
| R9 | 44 | `test_probe_second_seek_refuses_a_reactivated_input`, `test_probe_hit_at_the_backlash_adjusted_endpoint_is_accepted` |
| P1 | 35 | `test_set_zero_refused_when_live_report_units_changed_then_a_fresh_probe`, `test_set_zero_without_a_g92_record_needs_a_coherent_wco` |
| P2 | 43 | `test_stuck_dedicated_home_switch_never_establishes_a_zero`, `test_mode1_dedicated_home_releases_a_parked_switch_then_seeks_fresh` |
| P3 | 14, 15, 25 | `test_check_refuses_stored_coordinates_before_the_first_job_line`, `test_checked_console_and_macro_cannot_store_coordinates` |
| Console Resume | 09, 14 | `test_console_cycle_start_waits_for_the_hold_to_finish`, `test_resume_of_a_console_tool_change_acknowledges_then_cycle_starts` |

## 8. Sender safety cases by path

Use the test names in section 7 to locate existing coverage. This table defines the cases those tests
and their companions must cover. Each cell has the **unsafe case to refuse / legitimate case to accept**.
Keep the other inputs identical. In the Stop column, refusal means preventing the abandoned effect;
**never delay a stop to ask for permission or wait for fresh status**. For a read-only operation, test
cancellation and publication of its result. For an exit, test what survives in the controller.

| Rule | Evidence required at the end of each case |
|---|---|
| S — Stop and exit | Record the last permitted byte or board target, cancellation of queued work, reset and recovery state. Advance the simulated controller past close and drain delayed callbacks. Check the next legitimate operation too. |
| R — Ready to act | Check the exact axes, clearance, speed, outputs, mode and owner at the final write. Exercise both a normal request and one interrupted after approval. Keep Stop, Hold and permitted maintenance available. |
| P — Position and reference | Bind evidence to the connection, units, axes, frame, tool, settings, map and source it describes. Change one dependency between capture and use. Repeat with a fresh measurement or approval. |

These are paired test requirements. A row is covered only when both outcomes have executable assertions
on the relevant path. `docs/SENDER_SAFETY_AUDIT_7.md` records which cases were run, which failed and
where coverage is still open. A passing test on a different button, backend or transport does not close a cell.

### 8.1. Lifecycle, control and recovery

| ID and path | S: refuse / accept | R: refuse / accept | P: refuse / accept |
|---|---|---|---|
| 01 Close, quit, headless end, restart or language restart | Old worker writes after committed exit / cancel exit and keep the live job | Report a failed shutdown as safe / stop all registered controllers even if one raises | Carry old requests through restart / new session can establish its own reference |
| 02 Save, update or project replacement | Held jog continues during delayed close / release jog immediately and keep session on cancellation | New motion with deleted controls / explicitly retained job keeps its stop controls | Reuse a deleted target / select a current target with fresh approval |
| 03 Panel hide, tool switch, lost focus, key release | Refresh after release or focus loss / held control keeps jogging while valid | A disabled key starts a jog / valid press starts one jog | Deliver a release or timer to a replacement port / release the original held jog |
| 04 Explicit disconnect | Close on unowned Jog, Home, Run, Hold or pending Tool / close on confirmed stopped Idle | Disconnect with unresolved stop or spindle / disconnect after confirmed stop | Delayed close clears the replacement / matching close clears its own data |
| 05 Link loss, reconnect, failed handshake | Auto-replay the old job / reconnect without resuming | Motion before identification or on switched endpoint / freshly identified, approved endpoint | Reuse a queued action on the new port / new request after recovery |
| 06 Stop, E-Stop, second Stop, timeout | Write a later program block / deliver both valid stop requests | Suppress Stop during a dialog or stalled GUI / accept the stop action | Old queued Stop hits a new machine / current Stop reaches its owner |
| 07 Reset, alarm, unlock and Home | Pending motion survives reset / cancel it and recognize a confirmed reset | Unlock substitutes for required homing / allow the required Home then a new Start | Pre-home probe still sets zero / a new probe can set zero |
| 08 Stored startup blocks, Check exit and full Home | Reset re-energizes an output or moves an axis / empty startup leaves outputs off | Treat motion-capable startup as motion-free / verified benign setup preserves the advertised action | Reuse the pre-reset setup / verify resulting modes and reference |
| 09 Feed hold, Door and cycle start | Restart abandoned work / resume the current intact job | Resume during braking or with open door / resume after stopped hold and clearance | Resume on another job or tool / same approved job and tool |
| 10 Single block, Next and paused program | Next steps a stopped stream / release exactly one current block | Advance while the hold is braking / advance a waiting step | A late Next enters a new stream / Next belongs to the displayed block |
| 11 External handwheel or SD owner | Continue the queue on ownership loss / stop it and start fresh after release | Damaged or duplicate ownership clears a claim / explicit clean release permits work | Reuse pre-owner report units / read them again after release |

### 8.2. Manual and remote commands

| ID and path | S: refuse / accept | R: refuse / accept | P: refuse / accept |
|---|---|---|---|
| 12 Step or held jog, mouse or keyboard | Extra step on cancelled release / fresh press after successful cancel | Unknown linear A unit or stale feed / correct XYZ scale and unscaled rotary degrees | Old axis interpretation after settings change / jog after rereading the axis type |
| 13 Origin return | XY after Stop during Z / XY after uninterrupted lift | Contradictory or duplicate position fields / one consistent work Z at travel | Old WCO or inch factor / current frame with the correct scale |
| 14 Console line or real-time byte | `~` after reset or dirty stream / `!` during a recoverable hold | `~` while decelerating, embedded real-time byte or cut during setup / clean cycle start or maintenance query | Old units after a setting or Home / current readback before dependent motion |
| 15 Macro or user button | Next move after a late error / next line after a clean reply | Out-of-bed move or cut before Apply / checked in-bounds move after setup | Changed profile or WCS during approval / live setup matches the approval |
| 16 Main spindle and RPM edit | Deferred start after Stop / permitted spindle-off request | Start with plate pending / start at the approved RPM after removal | Settings changed during confirmation / current session and exact speed |
| 17 I/O tab CW, CCW, coolant and auxiliary outputs | Old pending write after closing the page or port / de-energize a current output | Start with open measurement, plate pending or stale direction / fresh authorized start after removal | Use old pin map or accessory state / current mapping and feedback |
| 18 Feed, rapid, spindle and coolant overrides | Stale toggle after reset / safe reduction on an active supported job | Start a load in an interlock / switch it off where permitted | Apply a cached toggle after readback changes / fresh matching feedback |
| 19 Pendant jog, zero and Home | Delayed request after Stop / new authorized request | Stale page or controller report / fresh authorized state and bounded step | Deliver an old page request to a new machine / request from the current page and session |
| 20 Pendant Resume, Hold and Stop | Aged Resume after interruption / protective Hold or Stop despite age | Resume after monitor-only is enabled / current allowed Resume | Old displayed job or units / current held job and frame |
| 21 Automation connect, disconnect, jog, Start and Resume | Deferred request after revocation or Stop / immediate authorized Hold or Stop | Changed feed, permission or selected job / locally approved exact request | Changed connection or job during a dialog / unchanged snapshot at dispatch |
| 22 Automation spindle | Delayed On after cancellation / authorized Off | Changed RPM or revoked permission during the later plate question / same approved RPM and permission | Approval from another connection / current connection through the final write |
| 23 Configuration, WCS, zero and offsets | Cancelled edit reaches the board / accepted current edit is read back | Ambiguous `$G`, damaged `$#` or newline in a setting / one valid setting or `G10` | Reuse old scale or active WCS / read new scale and correct `P` number |

### 8.3. Generated motion, tools and measurement

| ID and path | S: refuse / accept | R: refuse / accept | P: refuse / accept |
|---|---|---|---|
| 24 Start, direct stream, program end | Block after Stop or output start after `M2` or `M30` / clean end with outputs off | Cut before the program sets a needed depth / valid first plunge | Change target, text or options during approval / unchanged approved source |
| 25 Check mode | Send after Check is lost / complete clean validation and exit | Malformed Check token or unowned error after OK / explicit Check and one clean reply per line | Silent persistent frame edit / side-effect-free check with verified final setup |
| 26 Start from line, preamble and re-entry | First payload after failed preamble / payload after all prerequisites succeed | Traverse below a ridge or plunge with spindle off / lift in the restored frame before XY | Reuse pre-dialog offsets / verify the approved live setup again |
| 27 Native lines and arcs, profile and correction | Send rejected path / complete an in-bounds program | Controller-rounded full turn, radius excursion or drift outside bed / independently in-bounds path | Check an old offset or apply correction twice / evaluate final emitted coordinates once |
| 28 Split, helical, relative and levelled moves | Partial output from cancelled transformation / publish complete checked job | Ambiguous arc, ridge collision or lost relative displacement / safe chords and correct final depth and feed | Reuse a stale map or calibration / matching map and one compensation |
| 29 Host `M6` | Tail after stopped pause / resume that pause once | Bare `M3` effectively at zero after a feed approach / positive programmed speed and required dwell before cut | Replace profile, TLO or tool after approval / recheck new tool and offsets |
| 30 Native tool change, queued jog or console | Old command after leaving Tool / current command gets its own reply | Multi-axis tool jog or Resume before the reply / one-axis jog and fenced Resume | Change tool commands during recheck / retry with current reports |
| 31 Fixed plate calibration, Measure, Apply, Clear | Restore modes or commit a sample after cancellation / clean completion restores supported modes | Moving spindle, stuck probe or unapplied result / released probe and verified `G10` | Old reference or offset after Home / fresh fixed reference and measured correction |
| 32 Removable plate and acknowledgement | Cancelled answer opens a cut / negative answer keeps the stop path open | Cut before Apply or acknowledgement / acknowledge removal and proceed | Reuse an answer after session change / same setup and answer |
| 33 Grid, fine probe and automatic Start | Publish partial grid or start after aborted probing / valid grid enables intended start | PRB inconsistent with travel, direction or stationary position / plausible contact and verified retract | Change `$13`, steps or frame mid-run / stable scale and matching frame |
| 34 Edge and centre | Next direction after Stop / complete the uninterrupted sequence | Active or duplicate `Pn`, or missing lift before XY / released contact and attained clearance | Late pre-home result / valid current-machine contact |
| 35 Set Zero from a probe | Pending `G10` survives Stop / current write gets one reply | Unknown scale, conflicting G92 or unsupported rotation / coherent axis-aligned frame | Inch report interpreted as mm / fresh conversion preserves physical edge |
| 36 Probe error and recovery retract | Retract after alarm, reset or contradictory reply / abort safely | Motion down to a lower “safe” Z / verified upward recovery in a known frame | Changed recovery offset / same verified frame |
| 37 Height map, camera registration, imported or generated probe text | Stale callback overwrites a newer edit / current result can be saved | Damaged map or insufficient rounded travel / valid import and clearance | Reuse after camera, units or calibration change / recalculated registration or regenerated text |
| 38 CNC Job, Tcl and automation check or export | Publish cancelled or rejected output / write the complete accepted text | Claim full verification for unknown axes or out-of-bed job / bounded checked output | Reuse stale source or profile / recheck current text against current profile |
| 39 Host simulation or virtual connection | Physical write during simulation / stop the simulation and retain physical shutdown | Silently open physical device / explicitly selected memory backend | Carry synthetic setup to a physical port / fresh discovery and approval |

### 8.4. E-Cut board paths

Apply rows 01–39 where supported. For the following rows use a memory board and inspect packet
targets, masks, counts, alarms, references and subsequent requests. A GRBL text acknowledgement
alone cannot prove an E-Cut result.

| ID and path | S: refuse / accept | R: refuse / accept | P: refuse / accept |
|---|---|---|---|
| 40 Line queue, prepared upload and FIFO refill | Old or partial command after reset, startup or write failure / fresh upload works | Report success before the board drains / fresh stationary target and empty queue | Keep reference after uncertain write / explicit recovery and new reference |
| 41 Planner, rapid, backlash, blending and A | Remaining target after cancellation / complete an uninterrupted path | Quantized or backlash target crosses limit / independently bounded motor counts | Reuse obsolete scale or backlash direction / correct applied settings and direction |
| 42 Continuous jog, limit escape and calibration | Renewal after release or Stop / valid held jog or calibration | Move deeper into limit, exceed cap or calibrate with dirty settings / capped escape or applied revision | Queued move after settings replacement / current revision and axes |
| 43 Sensor Home, shared switch and manual reference | Retract or reference after hold or failure / complete safe cycle | Stuck dedicated switch establishes zero / genuine transition and required release | Old probe survives partial reference / re-establish and remeasure |
| 44 Native probe, second seek and retract | Late target after Stop or USB fault / clean two-pass cycle | Already active at either seek or contact outside commanded counts / inbound contact and bounded automatic retract | Publish stale sample after reset / current stationary counts with backlash applied |
| 45 `M6`, program pause and prepared resume | Old confirmation after reset / resume only matching request | Continue during interlock / explicit confirmation and required output timing | Prior request confirms a replacement / current tool and request identity |
| 46 Board outputs, settings, door and E-stop | Re-energize after shutdown / confirm de-energized outputs | Mapped run pin with plate present or conflicting directions / authorized single direction and safe Off | Stale revision, role or polarity / current verified physical mask |

When adding a case, record the test name in section 7 and include its path ID. Exercise each named
entry point separately where it can bypass a shared guard. For a new failure, preserve the smallest
pair that proves the missing rule at the controller boundary in the existing topical test file.
