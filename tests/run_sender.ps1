# Sender audit, including the automation and application workflows affected by the refactor.
param([int]$Workers = 8)

# Desktop-focus, editor-session and server tests run serially, clear of concurrent workers.
$serialTests = @(
    'tests/test_automation_menu.py'
    'tests/test_grbl_console.py'
    'tests/test_sender_rules.py'
    'tests/test_shutdown_routing.py'
)

$tests = @(
    'tests/ecut'
    'tests/test_automation_documents.py'
    'tests/test_automation_gcode.py'
    'tests/test_automation_inspection.py'
    'tests/test_camera_calibration.py'
    'tests/test_editor_save_modes.py'
    'tests/test_gcode_sender_workflow.py'
    'tests/test_grbl_frame.py'
    'tests/test_grbl_job_control.py'
    'tests/test_grbl_protocol.py'
    'tests/test_grbl_sender_construct.py'
    'tests/test_grbl_simulation.py'
    'tests/test_grbl_toolchange.py'
    'tests/test_grbl_view3d.py'
    'tests/test_levelling.py'
    'tests/test_levelling_arc_g91.py'
    'tests/test_levelling_tool.py'
    'tests/test_machine_profile.py'
    'tests/test_tcl_commands.py::test_write_gcode_outside_the_bed_of_the_machine_profile_raises_and_writes_no_file'
    'tests/test_tcl_commands.py::test_write_gcode_with_no_machine_profile_writes_the_whole_text'
    'tests/test_tcl_commands.py::test_list_machine_profiles_shows_none_first_and_marks_the_active_one'
    'tests/test_tcl_commands.py::test_set_machine_profile_takes_none_or_a_saved_name_and_refuses_an_unknown_one'
    'tests/test_tcl_commands.py::test_check_gcode_reports_the_violations_of_a_job_larger_than_the_bed'
    'tests/test_tcl_commands.py::test_check_gcode_with_no_profile_says_it_did_not_check'
    'tests/test_move_tool.py'
    'tests/test_object_workflow.py'
    'tests/test_preferences.py'
)

Push-Location (Split-Path $PSScriptRoot)
try {
    & .venv\Scripts\python.exe -m pytest -q -p no:cacheprovider @serialTests
    $serialExit = $LASTEXITCODE

    # Small batches let idle workers pick up tests from expensive Qt classes.
    & .venv\Scripts\python.exe -m pytest -q -p no:cacheprovider -n $Workers --dist=load --maxschedchunk=2 @tests
    $parallelExit = $LASTEXITCODE

    if ($serialExit -ne 0) {
        exit $serialExit
    }
    exit $parallelExit
} finally {
    Pop-Location
}
