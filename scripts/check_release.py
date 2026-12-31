"""Launch a frozen FlatCAM from outside its source tree before publishing it."""

import gettext
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


def check_release(executable):
    executable = str(Path(executable).resolve(strict=True))
    lib_dir = Path(executable).parent / 'lib'
    if not (lib_dir / 'preprocessors' / 'default.py').is_file():
        raise RuntimeError(f'Bundled default preprocessor is missing from {lib_dir}')
    catalogs = sorted((lib_dir / 'locale').glob('*/LC_MESSAGES/strings.mo'))
    if not catalogs:
        raise RuntimeError(f'Bundled translations are missing from {lib_dir}')
    # The Automation MCP start/stop icons ride along with the assets folder in both themes.
    icons = [lib_dir / 'assets' / 'resources' / name for name in
             ('mcp_start64.png', 'mcp_stop64.png')]
    icons += [lib_dir / 'assets' / 'resources' / 'dark_resources' / name for name in
              ('mcp_start64.png', 'mcp_stop64.png')]
    missing_icons = [str(icon.relative_to(lib_dir)) for icon in icons if not icon.is_file()]
    if missing_icons:
        raise RuntimeError(f'Bundled MCP icons are missing from {lib_dir}: {", ".join(missing_icons)}')
    # The SVG icon theme (appCommon/IconTheme.py) rides along under lib/assets/icons.
    theme_icons = ['app', 'iso', 'drill', 'mcp_start', 'mcp_stop']
    missing_theme = [f'{name}.svg' for name in theme_icons
                     if not (lib_dir / 'assets' / 'icons' / f'{name}.svg').is_file()]
    if missing_theme:
        raise RuntimeError(f'Bundled icon theme is missing from {lib_dir}: {", ".join(missing_theme)}')
    for catalog in catalogs:
        try:
            with catalog.open('rb') as stream:
                gettext.GNUTranslations(stream)
        except (OSError, EOFError, UnicodeError, struct.error) as error:
            raise RuntimeError(f'Invalid bundled translation: {catalog}') from error

    command = (
        'if {[lsearch -exact [list_pp] default] < 0} '
        '{error "Bundled default preprocessor was not loaded"}; '
        'if {[llength [glob -nocomplain -- locale/*/LC_MESSAGES/strings.mo]] == 0} '
        '{error "Bundled translations are not accessible from the application directory"}; '
        'puts FLATCAM_RELEASE_SMOKE_OK'
    )
    with tempfile.TemporaryDirectory(prefix='flatcam-release-') as folder:
        env = os.environ.copy()
        for name in ('PYTHONPATH', 'PYTHONHOME', 'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH',
                     'LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH', 'TCL_LIBRARY', 'TK_LIBRARY'):
            env.pop(name, None)
        env['QT_QPA_PLATFORM'] = 'offscreen'
        env['FLATCAM_DATA_PATH'] = str(Path(folder) / 'settings')
        env['FLATCAM_RELEASE_PDF_SMOKE'] = '1'
        env['FLATCAM_RELEASE_VIRTUAL_SMOKE'] = '1'
        env['FLATCAM_RELEASE_TERMINAL_SMOKE'] = '1'
        result = subprocess.run(
            [executable, '--headless', f'--command={command}'],
            cwd=folder, env=env, capture_output=True, text=True, timeout=180,
        )
        print(result.stdout)
        print(result.stderr, file=sys.stderr)
        # FLATCAM_VIRTUAL_CONTROLLER_SMOKE_OK: the 3 virtual ports answer a job in RAM;
        # FLATCAM_SENDER_DRO_PANEL_SMOKE_OK: the DRO panel shows the final virtual machine position;
        # FLATCAM_TERMINAL_SMOKE_OK: the lazy terminal screen and MCP modules load (no shell spawned)
        markers = ('FLATCAM_RELEASE_SMOKE_OK', 'FLATCAM_PDF_RUNTIME_SMOKE_OK', 'FLATCAM_FILM_PREVIEW_SMOKE_OK',
                   'FLATCAM_VIRTUAL_CONTROLLER_SMOKE_OK', 'FLATCAM_SENDER_DRO_PANEL_SMOKE_OK',
                   'FLATCAM_TERMINAL_SMOKE_OK')
        missing = [marker for marker in markers if marker not in result.stdout]
        if result.returncode or missing:
            raise RuntimeError(f'Frozen FlatCAM startup failed (exit code {result.returncode}); missing markers: '
                               f'{", ".join(missing) or "none"}. A build made before the marker '
                               f'FLATCAM_SENDER_DRO_PANEL_SMOKE_OK (old name FLATCAM_SENDER_JOB_UI_SMOKE_OK) '
                               f'must be rebuilt.')


if __name__ == '__main__':
    check_release(sys.argv[1])
