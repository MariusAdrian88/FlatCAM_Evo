# FlatCAM EVO Automation Specification and Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a person watch, inspect, interrupt and undo an AI building or modifying a Gerber layer, with images and exact geometry available to the AI after each change.

**Architecture:** Share Gerber operations between the editor and automation. A Qt session coordinates changes, rendering and history. The Automation plugin gives the user control; an optional local Model Context Protocol (MCP) server gives external clients access to the same operations.

**Tech Stack:** Python 3.11+, PyQt6, existing FlatCAM geometry, canvas, Gerber I/O and history, pytest. Select an optional MCP dependency only when implementing Phase 6.

**Spec:** This file, “Product specification” and the phase acceptance checks. The user approved the discussed proposals as the development specification on 18 December 2026. All implementation tasks are pending. Detailed signatures, test fixtures and file locations below guide implementation; preserve the specified behavior if repository conventions require adjustments.

## Global Constraints

- Keep ordinary editing and application startup working with automation disabled and without an AI account, model, network connection or MCP package.
- Keep geometry independent of mouse clicks, selected tools, widgets and client transport. Run editor mutations and canvas access on the Qt GUI thread. Never sleep on that thread.
- Use existing storage, aperture conventions, precision, history and export paths. Preserve unrelated objects, prior undo entries and unsaved user work.
- Validate explicit units, finite coordinates, dimensions, target and permissions before mutation. Reject unsupported operations with an explanation and no partial change.
- Treat images as visual feedback. Use geometry for dimensional and clearance judgments. Never infer electrical connectivity or component identity from copper shapes alone.
- Exclude machine control, arbitrary code execution and unattended file writes. An exported Gerber is a separate, explicit user action.

## Review Focus

1. A queued edit targets a deleted shape or a different active object: reject it without touching either object (T1, T4).
2. A grouped undo suppresses intermediate plots: the user still sees each requested step and can undo the group once (T2).
3. Capture races a redraw, flips Y or distorts a rectangular area: return the requested rendered revision with a verified pixel mapping (T3).
4. A client disconnects or loses permission while edits are queued: stop dispatch and leave recovery under local control (T6).
5. Replay encounters changed source geometry: refuse to apply the recording to a mismatched baseline (T7).

---

## Product specification

### What the user can watch

Open an existing Gerber or start a blank layer. Place pads one at a time, draw a track segment by segment, then fill a region. Highlight a track, remove it and draw its replacement. The user can pan, zoom, pause, advance one operation, change speed or stop. Only an explicit follow setting moves their view. A finished layer remains editable and can be exported through FlatCAM.

### What the AI can observe and change

1. **Observe:** list objects, apertures and shapes; query bounds, selection, positions and dimensions; search by area, point or aperture.
2. **Act:** submit individual operations or an ordered batch against an explicit object and revision. Return shape IDs for subsequent edits.
3. **See:** request a canvas image or a focused render. Ask for before/after images or capture at checkpoints, batch completion or validation failure. Default to on-demand capture to limit image traffic.
4. **Verify:** compare the image with exact geometry queries, validity, intersections and minimum distances. Report ambiguous cases for human review.
5. **Recover:** inspect pending changes, correct them, accept the session, roll it back or undo and redo accepted work. Record and replay a sequence without another model call.

### Component ownership

| Location | Responsibility |
|---|---|
| `appEditors/grb_operations.py` | Construct and edit native Gerber geometry; no UI side effects. |
| `appEditors/appGerberEditor.py` | Bind operations to the active editor, selection, display and history. |
| `appAutomation/Automation.py` | Session, target, revision, permissions and lifecycle. Register with `appMain.py` using existing application conventions. |
| `appAutomation/Operations.py` | Ordered execution, timing, cancellation and change notifications. |
| `appAutomation/CanvasCapture.py` | Shared canvas capture, independent renders and coordinates. |
| `appAutomation/Inspector.py`, `appAutomation/Recorder.py` | Geometry queries and recording/replay respectively. |
| `appPlugins/ToolAutomation/Tool.py`, `appPlugins/ToolAutomation/ToolUI.py` | `AppTool` controller and panel. Closing the panel must never silently commit work. |
| `appMCP/Server.py`, `appMCP/Gerber.py`, `appMCP/Canvas.py` | Optional transport and typed tool bindings. No geometry algorithms. |

Create modules only as their first behavior lands. Confirm current symbols, test locations and history integration before editing. Reuse an existing equivalent where present. Keep the public interface independent of the plugin so Python and later Tcl callers can use it.

### Operation contract

Internal functions take `storage, params`. Only FlatCAM resolves storage. External requests carry a session ID, target ID, expected revision, units and ordered operations. A batch checks its starting revision once, then advances it internally. Use local aliases for references to earlier results in that batch.

```json
{
  "session": "s1", "target": "top", "expected_revision": 0, "units": "mm",
  "operations": [
    {"op":"add_pad","as":"A","params":{"shape":"C","position":[10,15],"diameter":1.6}},
    {"op":"add_pad","as":"B","params":{"shape":"C","position":[25,20],"diameter":1.6}},
    {"op":"add_track","as":"T","params":{"points":[[10,15],[20,15],[25,20]],"width":0.3}}
  ]
}
```

Return per-operation status, resulting revision, created/changed/deleted IDs, affected bounds and warnings. Bounds include old and new extents, including deleted copper. Failure includes operation index, error code and message. Stop at the first failure; keep successful steps provisional for review or rollback. Never silently commit a partial batch. IDs survive moves, redraws and undo/redo within the session; they need not survive file reimport.

## Delivery and verification

**First working milestone: T1–T3.** A local Python caller can visibly draw, replace, capture and undo a track. **First AI milestone: T1–T6.** Repeat the demonstration from an external client. **Later:** recording and additional editors. Complete phases in order; each exit check is required before proceeding.

For each task, put its named check in the existing topical test module where available. Suggested paths below are for new coverage only. Use temporary tests for implementation details; retain distinct user-visible regressions within the existing test budget. Run the named check before implementation (expect the specified behavior to fail), then rerun it and the affected suites (expect pass). For example:

```powershell
.venv\Scripts\python.exe -m pytest tests/test_gerber_operations.py -k pad_track_roundtrip -q -p no:cacheprovider
.venv\Scripts\python.exe tests/gates/run_core.py
.venv\Scripts\python.exe tests/gates/run_gate.py
```

Substitute the actual topical file and check name for each task. Run core before each commit and the full gate before push. Review the scoped diff at every phase boundary. Record observed results and commit each verified task separately when authorized.

### Phase 1 — Create and edit native Gerber geometry

**T1 · `appEditors/grb_operations.py`, `appEditors/appGerberEditor.py` · `tests/test_gerber_operations.py`**

- [ ] Reproduce the example with `test_pad_track_roundtrip`. Assert two circular flashes share an aperture, the track follows all three points at 0.3 mm width, and export/reimport preserves copper within file precision. Check invalid widths, nonfinite positions and stale IDs leave storage unchanged.
- [ ] Implement `add_pad(storage, params)`, `add_track(storage, params)`, `add_region(storage, params)` and `delete_shape(storage, params)` returning the operation results above. Validate inputs before allocating apertures. Preserve solid, follow and clear geometry where applicable.
- [ ] Support circular, rectangular and obround pads; closed dark and clear regions; reject degenerate paths and invalid rings. Test a clear cutout through export and reimport.
- [ ] Add `add_arc`, `add_rectangle`, `add_polygon` and `add_text` using existing geometry builders. Check sweep direction, closure and rendered text bounds. Report unsupported representations explicitly.
- [ ] Route one interactive drawing path through the same builder. Compare the result with programmatic creation on blank and imported layers, including equivalent inch and millimetre inputs.

**Exit:** A local script builds a layer without simulating clicks. Reopening its export preserves intended copper and clearances; ordinary interactive placement still works.

### Phase 2 — Visible execution and reversible sessions

**T2 · `appAutomation/Automation.py`, `appAutomation/Operations.py`, `appEditors/appGerberEditor.py`, `appMain.py` · `tests/test_automation.py`**

- [ ] In `test_visible_grouped_undo`, observe the two pads and track as three successive canvas states. Assert pause freezes progress, step advances once, rollback restores the baseline and one undo after commit removes the whole group. Verify redo and earlier manual history.
- [ ] Implement `begin(target) -> session`, `execute(session, request) -> results`, `commit(session)` and `rollback(session)`. Use a working edit session with explicit ownership. Reject conflicting manual writes or stale targets while allowing navigation. Preserve pre-session edits.
- [ ] Implement `pause()`, `step()`, `resume()` and `stop()` with Qt signals and timers. Stop cancels pending operations and leaves completed changes available for review. Cancel discards the session. Prevent queued callbacks from writing after cancellation.
- [ ] Support Live (on receipt), Animated (paced) and Instant (one final redraw) modes. Draw track progress as a transient preview; commit one complete track. Clear previews on interruption.
- [ ] Account for `AppGerberEditor.plot_all()` deferring plots during history transactions. Render provisional changes independently of the final history entry; avoid holding a plot-suppressing transaction across timer ticks.
- [ ] Briefly highlight additions green, pending removal red, changes orange, inspection cyan and validation failures red with a reason. Restore normal colours and selection. Provide a highlight toggle.

**Exit:** Watch the example run, remove and replace the track, stop halfway and roll back. Repeat with commit and one undo. Pan and zoom remain responsive throughout.

### Phase 3 — Canvas images as feedback

**T3 · `appAutomation/CanvasCapture.py`, `appAutomation/Operations.py` · `tests/test_canvas_capture.py`**

- [ ] In `test_capture_revision_and_coordinates`, add asymmetric landmarks, request capture immediately after an edit and verify the new shape appears. Check rectangular bounds, high-DPI output, inverted image Y, hidden layers and an unchanged user camera.
- [ ] Implement `capture_canvas()` for the visible canvas only. Wait for the requested revision to render before reading pixels; pause queued changes at the checkpoint. Return an explicit timeout or stale-revision error instead of an old frame.
- [ ] Add `capture_area(bounds, resolution)`, `capture_object(name)`, `capture_selection()`, `capture_layers(names)` and `capture_changes()` using a separate view. Support grid, axes, background and overlay options. Preserve aspect ratio and report actual bounds. Report unavailable independent rendering per backend without moving the user's view.
- [ ] Return PNG data, target, revision, units, actual world bounds, image dimensions, layer list and pixel-to-world mapping. For an axis-aligned image with top-left pixel indices and bottom-left world origin, pixel centres map to `x=xmin+(u+0.5)*dx`, `y=ymax-(v+0.5)*dy`. Compute `dx` and `dy` from actual bounds and pixel dimensions.
- [ ] Implement optional checkpoint, batch-end and validation-failure captures. Include the old extent after deletion. Keep capture independent of the current selection unless requested.

**Exit:** At 1024 × 1024 pixels over `(10,15,25,30)` mm, each pixel spans `15/1024` mm. Locate a known landmark within one pixel. Compare before/after images of a reroute and verify the user's zoom, layers and selection stayed unchanged.

### Phase 4 — Inspect, modify and verify existing work

**T4 · `appAutomation/Inspector.py`, `appEditors/grb_operations.py` · `tests/test_gerber_operations.py`**

- [ ] In `test_resize_with_clearance`, use two isolated 1.2 mm circular pads 1.6 mm apart. Enlarging one to 1.5 mm leaves 0.25 mm; enlarging both leaves 0.1 mm. With a 0.2 mm minimum, accept the first change and flag the second before mutation.
- [ ] Implement `get_apertures`, `get_shapes`, `get_bounds`, `find_at`, `find_in_area` and `find_by_aperture` against the working revision. Return all overlapping candidates. Distinguish native flashes and strokes from unclassified polygons.
- [ ] Implement `move_shape`, `resize_pad`, `change_track_width`, `rotate`, `mirror`, `duplicate` and `delete_aperture` with the T1 contract. Preserve unaffected users of shared apertures. Reject deletion of an aperture still in use.
- [ ] Add `check_geometry`, `check_intersections` and `check_clearance` with explicit comparison sets and thresholds. Return offending IDs, measured distances and bounds. Require explicit exclusions for intended contacts. Recheck after each accepted change.
- [ ] Verify a moved shape retains its ID, a duplicate gets a new ID and a queued edit cannot cross an object switch. Confirm the editor and exported layer agree after modification.

**Exit:** Inspect an imported layer, identify candidate pads, change only eligible shapes and show why others were skipped. Compare geometry measurements with a focused capture.

### Phase 5 — Automation plugin

**T5 · `appPlugins/ToolAutomation/Tool.py`, `appPlugins/ToolAutomation/ToolUI.py`, `appMain.py` · `tests/test_automation.py`**

- [ ] In `test_panel_session_controls`, close and reopen the panel mid-session. Verify pending work remains recoverable and a single Step executes exactly one operation.
- [ ] Register an `AppTool` named Automation. Show target, connection/client status, operation progress, ordered activity, errors and capture previews. Bind mode, speed, highlights, pause/resume, step, stop, accept and rollback to T2.
- [ ] Enable grouped undo by default. Allow per-operation undo as a session setting chosen before execution; rollback still restores the complete baseline. Verify both histories with the same three-operation batch.
- [ ] Offer independent view by default, optional follow and an optional outline of the area the AI is inspecting. Keep the outline out of clean captures.
- [ ] Add separate permissions for inspection, capture, creation, modification, shape removal, object deletion and file saving. Default external access to denied. Keep unimplemented capabilities disabled. Add server and recording controls when T6 and T7 land.
- [ ] Require local confirmation for deleting a project object or saving a file even when permission is enabled. Show the exact object or destination and warn before replacing existing data. Verify refusal leaves the project and disk unchanged.

**Exit:** A user can supervise and interrupt local automation without a console. Closing the panel neither duplicates connections nor accepts pending edits.

### Phase 6 — External AI through MCP

**T6 · `appMCP/Server.py`, `appMCP/Gerber.py`, `appMCP/Canvas.py`, Automation plugin · `tests/test_automation_mcp.py`**

- [ ] In `test_disconnect_and_revocation`, queue two writes, revoke permission after the first and confirm the second never executes. Repeat with disconnect. Reject unauthenticated calls and capture requests without capture permission.
- [ ] Add explicit start/stop, loopback-only authenticated access, client identity and session ownership. Keep the server off by default. Validate typed requests and recheck permissions at dispatch. Stop on disconnect, retain provisional work for local review and release resources on shutdown.
- [ ] Bind `flatcam_list_objects`, `flatcam_get_object`, `flatcam_create_object`, `flatcam_select_object`; `gerber_start_edit`, `gerber_finish_edit`, `gerber_cancel_edit`; and `gerber_` tools for T1/T4. Restrict creation to supported types. Map editor lifecycle and transaction aliases to the same session.
- [ ] Bind `automation_begin`, `automation_execute_batch`, `automation_commit`, `automation_rollback`, `automation_undo` and `automation_redo`. Scope undo/redo to eligible automation entries. Return structured errors to the client and the panel.
- [ ] Bind `canvas_capture`, `canvas_capture_area`, `canvas_capture_object`, `canvas_capture_selection`, `canvas_capture_layers`, `canvas_capture_changes`, `canvas_zoom_fit`, `canvas_zoom_area` and `canvas_highlight`. Return image content plus T3 metadata. Require user-enabled view control for camera changes.

**Exit:** From an external vision-capable MCP client, create two rows of eight pads, connect pairs, capture the result, inspect a flagged clearance, reroute, verify and accept. Repeat with local cancellation. Confirm normal startup with MCP absent.

### Phase 7 — Recording, replay and macros

**T7 · `appAutomation/Recorder.py`, Automation plugin · `tests/test_automation.py`**

- [ ] In `test_replay_baseline`, compare replayed geometry and undo with the original session. Change the input layer and assert replay refuses to start.
- [ ] Implement `record(session)`, `save_recording(path)` and `replay(recording, target)` with a versioned operation list, units, baseline fingerprint, parameters, logical references and checkpoints. Exclude credentials and image payloads. Save only on user request.
- [ ] Bind Record, Save and Replay. Resolve logical IDs on replay, validate every operation and permission, support forward/backward review and reuse T2 timing and recovery. Reject unknown versions and malformed operations before mutation.

**Exit:** Replay a saved sequence without AI, step back across a deletion, then restore the starting state. Replaying a macro never executes arbitrary Python or Tcl.

### Phase 8 — Extend the same workflow

**T8 · `appEditors/geo_operations.py`, `appEditors/exc_operations.py`, `appEditors/appGeoEditor.py`, `appEditors/appExcEditor.py`, `appMCP/Geometry.py`, `appMCP/Excellon.py` · existing editor suites**

- [ ] Add `test_geometry_path_replay` for a path and `test_excellon_slot_undo` for a drill and slot. Check dimensions, tool association, capture, export/reimport and recovery independently.
- [ ] Implement Geometry creation, selection, transforms and deletion first. Then implement Excellon tool, drill and slot operations. Reuse sessions, permissions, captures and recording. Advertise only supported operations for each target.
- [ ] Verify application-wide capture on ordinary objects and CNCJob previews. Expose a narrow Tcl entry point for validated batches using the same API. Evaluate isolation, copper clearing and CNC job generation as separate follow-up work requiring their own specifications.

**Exit:** Equivalent edits through the UI and automation produce equivalent geometry. The Gerber demonstration still passes. No operation sends commands to a machine.

## Final acceptance walkthrough

- [ ] Start with an unsaved manual edit. Run the example batch in Animated mode. Pause after the first pad, pan, step once and resume.
- [ ] Capture the track, highlight and delete it, then draw a replacement. Compare the two images and exact geometry. Check that the independent view did not move the user's camera.
- [ ] Stop and roll back. Verify the unsaved manual edit is intact. Repeat, accept, undo once and redo. Export and reopen the layer.
- [ ] Repeat through MCP with recording enabled. Disconnect during a second batch, recover locally and replay the first recording against its original baseline.
- [ ] Record tested canvas backends, any unsupported capture modes, focused test results, gate results and remaining limitations before release.
