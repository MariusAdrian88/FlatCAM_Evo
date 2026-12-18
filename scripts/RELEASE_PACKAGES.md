# Linux and macOS release packages

`.github/workflows/release-packages.yml` builds these assets with cx_Freeze:

- `FlatCAM_EVO-<tag>-linux-x86_64.AppImage`
- `FlatCAM_EVO-<tag>-linux-x86_64.AppImage.zsync` (for AppImageUpdate; the AppImage embeds
  `gh-releases-zsync|<owner>|<repo>|latest|FlatCAM_EVO-*-linux-x86_64.AppImage.zsync`)
- `FlatCAM_EVO-<tag>-macos-arm64.dmg` (Apple Silicon)

There is no Intel Mac package: the workflow builds Linux x86-64 and macOS arm64 only.

## Publish a release

1. Commit and push the workflow and scripts before tagging the release. The tagged source must contain
   `scripts/freeze_release.py`, `scripts/check_release.py` and `requirements.txt`.
2. Publish a GitHub Release, or publish a prerelease. Saving a draft does not start a build.
3. Open **Actions → Release Linux and macOS packages** to follow the three independent jobs.
4. Each successful job checks frozen startup, saves a workflow artifact and attaches its package to the release.
   Packages appear after the release is published, as the jobs finish.

The workflow uses GitHub's built-in token with `contents: write`. No personal access token or Apple credentials
are needed. GitHub Actions must be enabled and repository/organization policy must permit release uploads.

Upload the Windows installer and Windows updater bundle yourself. The automated jobs replace only an asset with
their own exact filename when rerun; they don't delete other release assets or change release notes.

If publishing through another workflow, note that releases created with its built-in `GITHUB_TOKEN` do not trigger
another release workflow. Use the manual run below, or explicitly dispatch this workflow from that automation.

## Retry or build for an existing release

Rerun a failed job from its Actions run, or select **Run workflow** and enter the existing release tag. Manual
dispatch requires this workflow on the default branch. Select a workflow branch with the desired workflow fixes;
application source is still checked out from `refs/tags/<tag>`, not from that branch or the latest commit.
An unknown release/tag fails rather than creating a new release. Duplicate runs for the same tag are serialized.

## Packaging configuration

`scripts/freeze_release.py` is the tracked Linux/macOS cx_Freeze configuration. The local, git-ignored Windows
`make_freeze.py` is not required. It follows that script's `lib/` resource layout and includes the dynamically
loaded OpenGL and OR-Tools modules and the in-app update-checking package. It doesn't build the Windows updater.

Builds use Python 3.13 and conda-forge for Rasterio (1.4.0 or newer, it brings the GDAL library), FreeType, Tcl/Tk
and NumPy 2. `requirements.txt` must not list the GDAL Python package (`gdal`): pip builds it from source, and the
build fails when its version is newer than the conda-forge GDAL library. Conda
installs NumPy, so pip doesn't replace the NumPy that the native libraries are built against. The Python requirements
come from `requirements.txt`. OR-Tools is pinned to 9.14.6206 and cx_Freeze to 8.7.3.

### Windows package contents

`PRUNE_PATTERNS` in `make_freeze.py` removes the parts that FlatCAM does not load. The list was checked on
2026-12-17 against the Python 3.15 build:

- **OR-Tools**: FlatCAM uses only the routing solver (`appCommon/RouteSolver.py`). The build keeps
  `constraint_solver`, `sat/sat_parameters_pb2` and `util/optional_boolean_pb2`. It removes the other solver
  subpackages and their Python dependencies `absl`, `immutabledict` and `pybind11_abseil`. All DLLs in
  `ortools/.libs` stay, because `ortools.dll` links each of them.
- **Rasterio**: the Image Import tool reads only the pixel bands. It does not use a CRS or a reprojection. The build
  removes the PROJ data and most of the GDAL data. It keeps the licence files and the `.xsd` schemas of
  `gdal_data`. Rasterio sets `GDAL_DATA` only when `gdal_data/gdalvrt.xsd` exists. Without that file, GDAL prints
  `Warning 3: Cannot find gdalvrt.xsd (GDAL_DATA is not defined)` at startup.
- **VisPy**: the stray `python313.dll` and the `_sdf_cpu` modules for other Python versions in `vispy/visuals/text`.
- **Python**: `profiling/sampling` (the sampling profiler). `cProfile` uses only `profiling/tracing`.

The Qt runtime is trimmed by `trim_qt_runtime`. `QtTest` stays because the VisPy Qt backend imports it.
`QtNetwork` stays for the single-instance server and the release notes in the update dialog.
`opengl32sw.dll` stays as the software OpenGL fallback.

The FFmpeg multimedia plugin and its `av*`/`sw*` DLLs (about 19 MB) stay for the Sender camera. The Windows Media
Foundation backend (`QT_MEDIA_BACKEND=windows`) gave a preview from an integrated YUYV camera on 2026-12-17. It is
not checked with a USB camera that sends only MJPEG. Do not remove FFmpeg before that check passes.

Linux builds run on Ubuntu 22.04. This doesn't guarantee compatibility with every Linux distribution: native
library requirements and host graphics drivers still matter. The AppImage tool and runtime are downloaded by
cx_Freeze. The build uses extraction mode so FUSE isn't required on the runner.

macOS builds use macOS 15 runners for each CPU architecture. Apps are ad-hoc signed and signatures verified before
the DMG is assembled. They aren't Developer ID signed or notarized. Users may need to approve the app through
**System Settings → Privacy & Security → Open Anyway** after trying to open it. Copy the app to Applications first.
These packages should not be advertised as supporting macOS versions older than the build and dependency baseline.

The Apple Silicon (`arm64`) package targets M1 and later M-series processors natively. The macOS bundle's name is
**FlatCAM Evo**. Its application version and numeric build identifier come from `App.version` and `App.version_date`
in the tagged `appMain.py`: for example, version `1.0` dated `2026/10/25` becomes application version `1.0.0` and build
`2026.10.25`. Reading these literals doesn't import or start the application during packaging. Asset filenames still
use the full release tag.

## Validation

Before uploading, `scripts/check_release.py` starts the frozen program from a temporary directory with separate
settings and no inherited Python, Qt, Tcl or loader path overrides. It requires the bundled default preprocessor
and compiled translations, and parses every bundled translation catalog to reject corrupt files. It also requires
the MCP start/stop icons in both the light and dark resource folders, and `FLATCAM_TERMINAL_SMOKE_OK`: the lazy
system-terminal modules (pyte/wcwidth, pywinpty on Windows) and the MCP server module import and render into a
pyte screen in RAM, without spawning a shell. Its Tcl command
checks that the running app registered the default preprocessor and can find translations from its application
directory, then requires a success marker and a zero exit status. Linux checks the extracted final AppImage; macOS
checks the signed app used in the DMG. This catches missing startup imports, basic Qt/Tcl failures, missing or corrupt
resources and working-directory assumptions.

The same flow requests `FLATCAM_RELEASE_VIRTUAL_SMOKE=1` and requires
both `FLATCAM_VIRTUAL_CONTROLLER_SMOKE_OK` (virtual ports answer a job) and `FLATCAM_SENDER_DRO_PANEL_SMOKE_OK`
(the DRO panel shows the result). They do not prove the Sender job UI. For each of
`virtual_grbl`, `virtual_grblhal` and `virtual_ecut`, it opens a fresh RAM-only port, checks the virtual
banner and `$I` response, then sends an absolute millimetre move. An acknowledgement alone doesn't pass:
the production status parser must report Idle at machine X1 Y2 Z0, the offscreen Sender position panel
must display those coordinates, and the port must close. No serial or USB device is needed.
Source tests alone do not verify a frozen binary;
run `python scripts/check_release.py <frozen-executable>` against the final package.

### Sender dependencies and limits

Virtual-controller checks do not validate physical E-Cut HID access or camera capture. Physical HID needs
the Python HID binding (`hidapi` in `requirements.txt`; the E-Cut USB link is absent without it), its native hidapi library/backend, OS device permissions and a compatible device.
Qt camera capture needs `PyQt6.QtMultimedia`, `PyQt6.QtMultimediaWidgets`, the platform multimedia plugins,
OS codecs/drivers and camera permission. Build environments and freezer hooks must provide these if those
features are shipped; an importable Python module alone is not proof that its native backend is bundled.
Check the final package on each target OS with the intended device separately. No hardware support or
packaged-binary verification follows from the RAM smoke check. See the
[Sender operator brief](../docs/SENDER_SIMULATION.md) for simulation and pendant safety limits.

The headless check doesn't exercise the VisPy/OpenGL GUI, all CAM operations or Gatekeeper on another machine.
Test the first downloaded packages on clean Linux and macOS machines before treating them as validated releases.

### Clean-installed Sender GUI checklist (manual, per package)

- [ ] Record the package name/version, architecture and OS. Install or extract the distributed artifact on a clean
  system and start it from its launcher, outside the source tree, with fresh settings and no controller attached.
- [ ] Open G-code Sender. Confirm the initial choice is physical grblHAL; do not connect to it. Explicitly select
  a virtual controller and confirm its virtual identity after connecting.
- [ ] Load a two-line job (`G21 G90`, then `G1 X1 Y2 F600`) and run it using the Sender controls. Check the preview,
  job completion, Idle state and machine coordinates X1 Y2 Z0 mm. Disconnect and repeat from a fresh connection
  for the other two virtual controllers. Check that the readout clears or indicates disconnection.
- [ ] Close and relaunch the installed app; confirm Sender opens again without a stale active job. Record pass/fail
  for each backend. Track device-dependent HID and camera checks separately from these no-device results.
