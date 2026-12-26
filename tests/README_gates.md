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
