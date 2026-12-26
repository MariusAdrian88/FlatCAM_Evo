# Sender audit, including the automation and application workflows affected by the refactor.
param([int]$Workers = 8)

$tests = @(
    'tests/test_automation_menu.py'
    'tests/test_grbl_console.py'
    'tests/ecut'
    'tests/test_automation_gcode.py'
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
    'tests/test_move_tool.py'
    'tests/test_object_workflow.py'
    'tests/test_preferences.py'
)

Push-Location (Split-Path $PSScriptRoot)
try {
    # Small batches let idle workers pick up tests from expensive Qt classes.
    & .venv\Scripts\python.exe -m pytest -q -p no:cacheprovider -n $Workers --dist=load --maxschedchunk=2 @tests
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
