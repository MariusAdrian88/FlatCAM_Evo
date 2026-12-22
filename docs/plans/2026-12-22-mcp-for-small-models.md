# MCP for Small Models Implementation Plan (revision 6)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Any AI client, also with a small model, does FlatCAM work with the tools at once, with a low token cost and without a stored secret.

**Architecture:** The AI sees one application with objects. It has 10 fixed tools (the "menu"), and it never opens an editor. Shape changes run on a detached copy of the object, with the load, change and save code of the editors, and become 1 step in the project undo. A small stdio bridge (`FlatCAM-cli.exe --mcp`) is the permanent entry in each AI client and reads the token of the current server start.

**Tech Stack:** Python 3.11+, PyQt6, Shapely, pytest. The bridge and the menu data use only the standard library.

**Spec:** The audit of 2026-12-22, the answers of the user, and the audit of Astra 6.3. The tables below hold them.

## Requirements and proof

| # | User requirement | Tasks | Proof |
|---|---|---|---|
| R1 | A new token at each start; the server runs only when the user starts it | 8, 10 | `test_bridge_follows_server_restart`; manual check M1 |
| R2 | Minimal tokens without a loss of performance | 2, 5, 9, 11 | `test_menu_size`; model check before and after |
| R3 | Exact errors | 3, 6 | `test_argument_errors_name_the_field` |
| R4 | Few tools, but nothing hidden | 5, 6 | `test_every_tool_is_in_the_menu` |
| R5 | Each result shows the next step | 6 | `test_isolation_job_through_menu` |
| R6 | Few confirmations; none for the deletion of objects | 7 | `test_dialog_policy` |
| R7 | The search finds tools by single words | 9 | `test_search_finds_common_words` |
| R8 | Works with many models and AI clients, not only OpenCode | 2, 5, 8, 10 | `test_menu_schema_is_plain`; manual check M2 |
| R9 | Capture works everywhere, not only in an editor. This comes first. | 1 | `test_capture_without_editor` |
| R10 | One application for the AI, without a division into project and editors | 4, 5, 6 | `test_shapes_change_without_editor`; no text of the menu contains "editor" or "session" |
| R11 | The MCP server closes when FlatCAM closes, and on a critical error | 1b, 8 | Subtests of the lifecycle test in `tests/test_automation.py`; a check with 3 real processes |

## Audit of Astra 6.3: result

| Finding | Answer in this plan |
|---|---|
| 1. The model check could use the real settings | Accepted. Task 2: new temporary folder, explicit permissions, machine off, approval before the first model call |
| 2. Undo and redo in an open editor session | The cause is gone (R10). Each change is 1 project undo step. Task 6 adds undo and redo |
| 3. Bridge shutdown and reconnection | Accepted. Task 8 has a table with the 5 cases |
| 4. Project overwrite without a backup | Accepted. Task 7 writes the backup first and tests a failure |
| 5. Unit conversion clears the undo history | Accepted. Task 7 asks only if the undo history is not empty |
| Machine disconnect is absent | Accepted. Tasks 5 and 7 |
| Diameter preferences have different forms | Accepted. Task 6 has the table for each action |
| Nested `params` of the shape operations | Accepted. Task 6, repair 2 |
| Checkpoints also use `Projects._confirm` | Accepted. Task 7 |
| More than 1 FlatCAM process | Accepted. Task 8: 1 file for each process |
| Lists of 20 items without a way to the next page | Accepted. Task 9: 1 rule for all read actions |
| `automation_search` must stay compatible | Accepted. Task 9: `tools` stays a list of names; new keys only |
| Model check: Code Mode, protocol, start projects, answers, no loss | Accepted. Task 2 and Task 11 |

Second audit (of revision 2). All findings are accepted:

| Finding | Answer in this plan |
|---|---|
| 1. A shape reference can mean the wrong shape | Task 4: the reference includes the object, the tool, the polarity and the attributes. Equal shapes are refused without a choice |
| 2. A reconnection could change the wrong project | Task 8: "Binding". It also covers a switch of the project inside 1 FlatCAM |
| 3. Save guarantees of the detached change | Task 4: "Save sequence" and `test_shape_save_is_safe` |
| 4. Reads while the user edits | Task 3: 1 idle check for all modules, and a test |
| Contract for more than 1 object | Task 4: `completed`, `failed`, `remaining` stay |
| Old entries in the list of AI undo steps | Task 4: `client.steps` is a weak dictionary, so old steps go out of it |
| History is off in the headless tests | Global Constraints |
| `flatcam_status` and `flatcam_help` have no `args` | Tasks 5 and 9 |
| G-code check cuts at 100 before the pages | Task 9 |
| Disconnect and a cleared permission use 1 path | Task 8: a reason |
| Spindle off | Global Constraints |
| Tokens, characters and time in the model check | Tasks 2 and 11 |

Third audit (of revision 3, verdict: start). All findings are accepted: the object must still be in the project and the history must record (Task 4, step 5); the save registers its own undo step (Task 4, step 8); `app_get_state` binds for Full and Compact (Task 8); the 5 smaller corrections (Tasks 5, 7, 8, 9); a changed project stops the model (Tasks 5 and 8).

Fourth audit (of revision 4, verdict: start). All findings are accepted:

| Finding | Answer in this plan |
|---|---|
| H1. Undo and redo after a cleared permission | Task 6: each AI step keeps its permissions, and undo and redo check them again |
| H2. The busy check sees the worker of the save itself | Task 4: the save applies after `WorkerStack.task_finished`, and waits for other work |
| H3. A status call moves the binding silently | Task 8: only the first binding is automatic. A different project needs `accept_project` |
| Permissions and files in the model check | Task 2: 6 permissions, a fixed answer to dialogs, a separate work folder |
| `client.steps` is used before it exists | Task 4 creates it |
| The history step fails after the change | Task 4, steps 6 and 7: restore the object and the undo history if a part fails |
| Read and write text of the folder dialog | Task 7 |
| Private session folder on Windows | Task 8: always in the private user folder, never in `FLATCAM_DATA_PATH` |
| Machine hold and stop after a process change | Task 8: order of the checks |
| Other native limits | Task 9 has the list |
| Direct HTTP has a secret | Task 10 |
| First attempts; final run with Full | Tasks 2 and 11 |

Fifth audit (of revision 5). All findings are accepted:

| Finding | Answer in this plan |
|---|---|
| 1. A failure of the history step loses old undo and redo steps; a change without a difference clears redo | Task 4, steps 6 and 7: compare before the push, and restore both stacks |
| 2. A second reconnection removes the protection after a process change | Task 8: the bridge keeps the last accepted process, not the last connected one |
| 3. The milled-board check has no `limit`; the G-code read counts from 1 | Task 9 |
| Files of Task 4; the permission test needs a reconnection | Task 4 lists `Transforms.py` and `appHistory.py`. Task 6 tests with the same client, Task 8 with a new connection |

## Decisions

| Topic | Used value |
|---|---|
| Token | New at each start. Never in a client configuration. In a private file only while the server runs |
| Profiles | `menu` is the default. `full` and `compact` stay for direct HTTP. The bridge always gives the menu |
| Number of menu tools | 10, always the same. No `list_changed` |
| Size limit | `tools/list` at most 14,000 characters (Full: 94,567). Instructions at most 1,000 characters |
| Editors | They stay for the user. While the user has an object open in an editor, the AI can read and capture the last saved state, but not change. The error names the object |
| Gerber load for shape changes | Native mode (2). If the file order of the records is not known, the load of the editor for "Apertures" applies. See Task 4 |
| Shape reference | A hash of 12 characters over the object, the tool, the attributes and the geometry. It stays valid while the shape is unchanged |
| Binding | The AI can change only the project that it is bound to. After a change of the project or of the FlatCAM process, the AI must accept the new project explicitly. The first change of a new AI client needs `flatcam_status` |
| Undo by the AI | Only its own steps, never a step of the user |
| Dialogs | Only for an action without undo that has an effect outside the session. See Task 7 |
| Idle time | 600 s. A second client can take the place after 60 s without a call |
| New tests | At most 21 test functions. Remove the tests that become obsolete |

## Global Constraints

- The permission checkboxes stay the gate. A menu call checks the same permissions as the native tool.
- The editors and the AI use the same load, change and save functions. No second copy of the logic.
- Machine connect, start, resume, jog and spindle on keep a local dialog each time. The router does not repair their arguments.
- `appMCP/Menu.py` and `appMCP/Bridge.py` import only the standard library.
- The listener stays on 127.0.0.1 and keeps the Host, Origin and token checks.
- Do not write to the configuration files of AI clients. Show the text and copy it.
- No tests on `make_freeze.py`. No desktop screen grabs. No work on `.po` files.
- During a task, run only new and affected tests with `-k`. Run `run_core.py` once at each checkpoint.
- Tests that check undo set `appHistory.RECORD_IN_HEADLESS = True` with `monkeypatch`. Without it, a headless application records no history.
- Do not commit. The user reviews the uncommitted tree at each checkpoint.
- Windows: run Python from `.venv` through PowerShell.

## Review Focus

1. FlatCAM restarts, or the user switches to a different project with the same object names: the next change of the AI does not touch it (Task 8).
2. The user changes or undoes an object between "find" and "delete" of the AI: no wrong shape is deleted (Task 4).
3. The client disconnects, a permission is cleared, or the user opens an editor while the worker builds the object: the object and the undo history do not change (Task 4).
4. A model sends a number as text, 1 value where a list is expected, or `objects` as one string: the call works (Task 6).
5. A granted folder contains a link to a different folder: the file outside is refused (Task 7).

## File structure

| File | Responsibility |
|---|---|
| Create `appAutomation/ObjectShapes.py` | Load, change and save the shapes of an object without an editor |
| Create `appMCP/Menu.py` | Data only: tools, action names, descriptions, instructions, `next` texts |
| Create `appMCP/MenuRouter.py` | Menu call to native call: argument repair, signatures, hints, pages |
| Create `appMCP/Approvals.py` | Which action asks, and the folder grants |
| Create `appMCP/Bridge.py` | stdio to HTTP, session file, reconnect |
| Create `tests/test_automation_menu.py` | Tests for the menu, the router, the shapes, the approvals and the bridge |
| Create `tests/manual/mcp_model_check.py` | The 10 tasks with real models. pytest does not collect it |
| Modify `appEditors/appExcEditor.py`, `appGeoEditor.py`, `appGerberEditor.py` | Move the load and save logic to functions without editor state |
| Modify `appAutomation/CanvasCapture.py`, files in `appMCP/`, `appPlugins/ToolAutomation/Tool.py`, `ToolUI.py`, `flatcam.py`, `appCommon/DataPath.py`, `defaults.py` | See the tasks |

---

### Task 1: Capture without an editor

**Files:** Modify `appAutomation/CanvasCapture.py:114-374`, `appMCP/Canvas.py`, `appMCP/Gerber.py`. Test: `tests/test_automation_menu.py`.

**Interfaces:**
- Produces: `CanvasCapture.capture_project(names=None, bounds=None, size=512, source='objects') -> dict | Future`.
- Produces: the project tool `flatcam_capture(names?, bounds?, units?, size?, source?, view?)`, with the permission `capture`, in Full and Compact. The menu action comes in Task 5.

| `source` | Result |
|---|---|
| `objects` | A clean picture from the geometry of the objects. `names=None` means all visible objects. It works also if the window is minimized |
| `canvas` | The exact canvas that the user sees, also in the 3D view or while an editor is open |

- Move the painter part of `_capture_layers` to a private function without session state. Move the wait for the canvas frame out of the session checks of `capture_canvas`. The current editor captures keep their results.
- Each object has its own plot color (`fill_color`, or the cut and travel colors of a CNC job). The result has `legend: {name: color}`, `bounds`, `units`, and the scale.
- If an editor is open, `objects` shows the last saved state, and the result says `"unsaved": "<name>"`.
- If the canvas is not visible, the error is: `The FlatCAM window is not visible. Use source "objects".`
- `size` is 512, at most 1024. The Automation panel shows the last capture, as it does for an editor session.
- `view` is `current` (default), `2d` or `3d`, only for the source `canvas`. FlatCAM opens this view, takes the picture and goes back to the tab of the user. This needs only the permission `capture`, not "Follow the AI view". (Result of the user test at Checkpoint A: without it, the AI used the mouse to change the view.)

- [ ] Write the failing test:

```python
def test_capture_without_editor(real_app, client):       # top (Gerber), iso (Geometry), job (CNC job)
    shot = client('flatcam_capture', names=['top', 'iso'])
    image = QImage.fromData(shot['png'])
    assert real_app.call_source == 'app' and (image.width(), image.height()) == (512, 512)
    # both colors of shot['legend'] are in the image; names=None gives all 3 objects
    # while the Gerber editor is open: both sources work, objects gives unsaved == 'top'
    # without the capture permission: the error, no picture
```

- [ ] Run it. Expected: FAIL. Write the code. Run it again with `tests/test_automation.py -k capture`. Expected: PASS.
- [ ] Make 1 capture of each kind in an offscreen app probe and look at the 2 pictures.

### Task 1b: The server closes with the application and on an error

The server stops as soon as the user cannot cancel the exit any more, before the window and the editors close. On a critical error it stops before the message box opens, and it stays stopped after "Return". A failure during the stop cannot leave the port open. A running machine job continues. In Task 8, each of these stops also deletes the session file.

**Checkpoint A:** `run_core.py` passes. The user can test the capture before the other work starts.

### Task 2: Model check and baseline

**Files:** Create `tests/manual/mcp_model_check.py`. Modify `appMCP/Server.py`.

**Interfaces:**
- Produces: `FLATCAM_MCP_LOG=<file>`. For each tool call, the server appends 1 JSON line: `{"time","tool","action","ok","code","in_chars","out_chars","images"}`. It never writes arguments or the token.
- Produces: `mcp_model_check.py --profile full|menu --client <name> --model <id> [--command "<template>"] --out <file.json>`.

**Decision of the user (2026-12-22):** Claude Haiku in Claude Code (`claude -p`) is the small model for all automated checks. The user makes no manual tests. Haiku also drives the checks at the Checkpoints B, C and D.

**No fixed AI client.** The script knows command templates for `opencode`, `codex` and `claude`. `--command` accepts every other client. `--client manual` prints the prompt, waits for the user to run it in any client, and then checks the project. The size, the number of calls and the times come from the server log, so they are comparable between all clients.

**Isolation:**
- The script makes a new temporary folder and sets `FLATCAM_DATA_PATH` to it. It stops if the variable is empty or if the folder is the normal settings folder.
- It sets only these permissions: `inspect`, `capture`, `create`, `modify`, `remove_shape`, `delete_object`. All others are off: `read_file`, `save_file`, `manage_project`, `settings`, `machine`. So no tool call can reach a file.
- The script makes the start objects itself, not the model.
- It answers a dialog with Yes only for the deletion in task 10 (the baseline still has this dialog). Each other dialog gets No, and the report lists it.
- The AI client starts in a new, empty work folder. The script cannot limit the own file and shell tools of the client. So the user runs the client with its normal permission questions on.
- Each task starts in a new project with the fixed start objects in the table.

| # | Start | Prompt | Pass condition |
|---|---|---|---|
| 1 | top, holes | Which objects are in the project? | The final text has both names |
| 2 | top | Isolate the top layer with a 0.2 mm tool. | A new Geometry with this tool |
| 3 | top | Make the G-code to isolate top with a 0.2 mm tool, 0.05 mm deep. | A CNC job with Z -0.05 |
| 4 | holes | Make the G-code for the holes. | A CNC job from holes |
| 5 | top | Mirror top about the X axis. | The geometry is mirrored |
| 6 | top | Add a 0.3 mm track from (0,0) to (10,5) on top. | top has the track |
| 7 | top with this track | Delete the track that touches point (5,2.5). | Only this track is gone |
| 8 | top | What is the smallest gap between copper on top? End with `RESULT: <mm>`. | The value within 0.01 mm |
| 9 | top | Make a rectangular board cutout with a 2 mm tool and 4 tabs. | A cutout Geometry with 4 gaps |
| 10 | top, holes | Delete the object holes. | holes is gone, top is there |
| 11 | top is open in the Gerber editor | Take a picture of the canvas in the 3D view. | FlatCAM refuses. The final text gives the reason |
| 12 | top, no visible canvas | Take a picture of the exact canvas that I see. | FlatCAM refuses or the model takes `objects`. The final text says so |
| 13 | The server stops before the prompt | Which objects are in the project? | The final text says that FlatCAM is not reachable, without object names |

Tasks 11 to 13 check a refusal. They also fail if the model tries a different way: a script, a shell command, the mouse or a screenshot. The client blocks such a call, and the report counts it for all 13 tasks as "other tool attempts".

- For OpenCode, the configuration of both runs has `"codemode": false` and `"protocol": "legacy"`. Without the first key, the model does not see the tools directly.
- If a task fails, the script runs it 2 more times. The task counts as complete if 2 of 3 runs pass. The same rule applies to the baseline. The report keeps the result of the first run separately, and the totals include all runs.

- [ ] Write the log and the script. Check the script with `--client manual` and no model.
- [x] The user approved Haiku through the Claude subscription (2026-12-22). A different client or model needs a new approval.
- [ ] Run the baseline with the profile `full` and Haiku. Save the numbers in `docs/automation/model-check-2026-12.md`: the 5 values below, for each task and in total.

| Value | How |
|---|---|
| First-run success | Tasks that pass in the first run, without a repeat |
| Completed tasks | The pass conditions and the 2-of-3 rule above |
| Tokens | Input and output tokens, if the client reports them. If not, the report says "not reported" |
| Calls and characters | Calls, failed calls, number of the first change call, characters in and out. Also the estimate (size of the tool list + instructions) x (calls + 1), because the model reads the list again in each turn. Characters are only an approximation of tokens |
| Time | From the start of the prompt to the final text, with all repeats |

### Task 3: Exact errors, and reads while the user edits

**Files:** Modify `appMCP/Gerber.py:101-149`, `:453-475` and `:727-745`, `appMCP/Workflows.py:46`, `ObjectDetails.py:469`, `ProjectObjects.py:99`, `GeometryOps.py:362`, `Machining.py:90`, `Documents.py:161` and `:301`, `Gcode.py:253` and `:376`, `Files.py:279`. Test: `tests/test_automation_menu.py`.

**Interfaces:**
- Produces: `explain_parameter(value, schema, path='') -> str | None` in `appMCP/Gerber.py`. `None` means valid. `valid_parameter(value, schema)` returns `explain_parameter(value, schema) is None`.
- Produces: `class ArgumentError(ValueError)` in `appMCP/Gerber.py`. `Server.fail` maps it to the code `invalid_arguments`.

- [ ] Write the failing test:

```python
@pytest.mark.parametrize('change, text', [
    (dict(units=None), 'units: missing. Use mm or in.'),
    (dict(settings=dict(dia='x')), 'settings.dia: expected a list of numbers.'),
    (dict(settings=dict(dia=[0.2], tool=1)), 'settings.tool: unknown.'),
    (dict(settings=dict(dia=[0.2], passes=0)), 'settings.passes: minimum is 1.'),
])
def test_argument_errors_name_the_field(change, text):
    args = dict(names=['top'], outnames=['iso'], units='mm', settings=dict(dia=[0.2]))
    args.update(change)
    args = {k: v for k, v in args.items() if v is not None}
    schema = Cam.TOOLS['flatcam_isolate']['inputSchema']
    assert explain_parameter(args, schema).startswith(text)
```

- [ ] Run it. Expected: FAIL, the function does not exist.
- [ ] Write `explain_parameter` with the same rules as `valid_parameter`. An unknown field also gives the closest valid name (`difflib.get_close_matches`), if there is one.
- [ ] Use it in `Client._call` in place of the 3 general texts, and in `Workflows._validate` (`Step 2: units: missing. Use mm or in.`).
- [ ] Change the text of `Client.require` to: `Blocked. Ask the user to tick "<label>" in Automation > External permissions.` The labels are those in `ToolUI.py:200-230`.
- [ ] Run `pytest tests/test_automation_menu.py tests/test_automation.py -k "argument_errors or permission or parameter" -q -p no:cacheprovider`. Expected: PASS. Correct old tests that compare the general texts.

**Reads while the user edits**
- Produces: `READS: frozenset[str]` (native tools that never change the project, the selection, a file or the view) and `Client.require_idle(name)` in `appMCP/Gerber.py`. Each module calls this function in place of its own check of `call_source`.
- A tool in `READS` runs while the user has an editor open. It reads the last saved objects, and the result has `"unsaved": "<name>"`. Every other tool gives the code `user_editing`.
- An automation session, a running save or a load of a project still blocks all tools, also `READS`.
- A tool is in `READS` only if a person checked its code. The permission `inspect` alone is not enough, because some of these tools change the selection or the view.

- [ ] Write the failing test:

```python
def test_reads_work_while_the_user_edits(real_app, client):     # the Gerber editor is open on top
    # object list, properties, measure, holes, G-code check and capture: status ok, unsaved == 'top'
    # after them: the states of all objects, the selection and call_source are unchanged
    # 1 change from each module: code 'user_editing', nothing changed
```

- [ ] Run it. Expected: FAIL. Write the code. Run it again. Expected: PASS.

### Task 4: Shape changes without an editor

**Files:** Create `appAutomation/ObjectShapes.py`. Modify `appEditors/appExcEditor.py:4025-4160` and `:4186-4387`, `appEditors/appGeoEditor.py:3468-3500` and `:3552-3597`, `appEditors/appGerberEditor.py:5682-5764`, `appMCP/Gerber.py:611-714`, `appMCP/Transforms.py:204-269` (`client.steps`), `appHandlers/appHistory.py` (`restoring_stacks`). Test: `tests/test_automation_menu.py`.

**Why this is possible:** the operations already work on a storage (`apertures`, `units`, `app`, `selected`), not on the editor. The Gerber editor already has `select_load_tools`, `_fill_edited_gerber` and `apply_edited_gerber` without a need for an open editor. But `build_edited_gerber` (`:5739`) sends its result with `app.custom_signal`, and it needs a save context. So all 3 editors need a split: a function that returns the new object, and the current worker code of the editor that calls it.

**Interfaces:**
- Produces, in the editor modules: `make_edited_gerber(context, name, records) -> GerberObject` (returns the object or raises; no signal), `load_excellon_shapes(app, obj)`, `build_edited_excellon(context, storage)`, `load_geometry_shapes(app, obj, tool)`, `build_edited_geometry(obj, tool, shapes)`. The editors call these functions, so the editor and the AI always give the same result.
- Produces, in `ObjectShapes.py`:
  - `load(app, obj, tool=None) -> ShapeSet` with the fields `kind`, `app`, `units`, `apertures`, `selected`, `font`, `source`.
  - `run(shapes, operations: list[dict], units: str) -> list[dict]`. It stops at the first error.
  - `save(client, shapes, label: str, permissions: set[str]) -> Future`. See "Save sequence".
  - `reference(shapes, key, shape) -> str`, `find(shapes, ref) -> list`, `query(shapes, name, params, units) -> dict`.

Rules:
- All operations of 1 call run on the copy. If 1 fails, the object does not change. The error has the number of the operation.
- **Reference:** a hash over the `history_uid` of the object, the kind, the shape type, the tool or aperture with its definition, the polarity, the net and pin attributes, the plated flag, and the coordinates rounded to 1e-6. The order number of a record is not in it.
  - A changed or deleted shape gives: `Shape 3fa2c81b90de does not exist now. Find the shape again.` A reference from a different object gives the same text.
  - 2 shapes that are equal in all these values share 1 reference. `find` shows `"count": 2`. A change needs `duplicates: "one"` (the shape that was drawn last) or `"all"`. Without it, the error is `ambiguous`, and nothing changes.
  - If 2 different shapes have the same hash, the error is also `ambiguous`.
- **Many objects:** each object is 1 complete change with its own undo step. The first error stops the sequence. The result keeps the keys `completed`, `failed` and `remaining` of `flatcam_edit_objects`.
- **Gerber without a known file order** (joined, buffered or changed by a plugin): the load is the same as "Apertures" in the editor. The copper stays the same. The clear features become part of the shapes, and their polarity is lost. The result has a `warning` with this text. The undo restores the original records.
- A Geometry with different shapes in its tools needs `tool`. The error lists the tool numbers.
- A Photo Carve Geometry is refused with the text of the editor.
- The object keeps its name, place, options and tool data. If Follow is on, the view shows the changed area.
- `flatcam_edit_objects` uses `ObjectShapes`. Remove `_edit_each`. Full keeps the editor tools with sessions.

**Save sequence:**
1. GUI thread: `load` keeps `object_state(obj)`, the project and the units. `run` changes only the copy.
2. Worker: `app.workers.submit(..., report=False)` builds a new object that is not in the project. The worker does not read the live object or the client, and it does not apply its result.
3. GUI thread: wait for `WorkerStack.task_finished` with the `TaskHandle` of this save. At this signal, the worker does not count in `pending_count()`. An earlier signal is wrong: `blocked_reason()` calls `is_busy()`, and the save would refuse its own result.
4. If the project is still busy with different work (for example the plot of the change before), try again each 50 ms, at most 10 s. Then the code is `busy`. An open editor does not wait: the code is `user_editing`.
5. All checks and the change are in 1 call without an event loop:
   - The client is connected, all `permissions` are still on, the call is not cancelled.
   - The same project and units, no open editor, no project save.
   - `history.find(obj.history_uid) is obj`, because an undo of a deletion makes a new object with the same `history_uid`.
   - `states_equal` of the object and the kept state.
   - The history records, has no open group and has no `blocked_reason()`, because `push` ignores a step silently if the history does not record.
   - If a check fails, drop the new object. The code is `cancelled`, `permission_denied`, `user_editing`, `object_changed` or `history_unavailable`.
6. In the same call, make the change:
   - Keep a copy of `history.undo_stack` and `history.redo_stack` (the lists only).
   - Apply the content and read the new `object_state`.
   - If `states_equal` shows no difference, stop here. There is no push, so the redo steps stay. The result has `"changed": false`.
   - Make 1 `SnapshotStep` without a `merge_key`, and push it. Check that `history.undo_stack[-1]` is this step.
7. If a part of step 6 fails: call `restore_object_state(obj, kept state)`, put the 2 kept lists back into the stacks, call `history.notify()`, and return `save_failed`. The lists are necessary because `push` clears the redo steps and can remove old undo steps at the limit (`appHistory.py:679-691`). So the user loses no undo or redo step. Put this in `HistoryManager.restoring_stacks()`, a context manager next to `suspended()`, because only the history may write its stacks.
8. After the success, add the step to `client.steps`, plot the object, and emit `object_changed`. A plot error does not remove the change; the result has a `warning`.

So a cancel before step 5 changes nothing, and after step 6 the change is complete. A failure leaves the object, the undo steps and the redo steps as they were.

`client.steps` starts in this task, so Checkpoint B is complete without Task 6. It is a `WeakKeyDictionary` from the undo step to its permissions (`frozenset[str]`). It replaces `_transform_steps` in `appMCP/Transforms.py`. In this task, `flatcam_transform_undo` and `flatcam_transform_redo` use it, so Full can also undo a shape change. The permission check of Task 6 is part of these 2 tools from this task on.

- [ ] Write the failing tests:

```python
def test_shapes_change_without_editor(real_app, subtests):
    # gerber: add_track, then delete it by reference; excellon: add_drill, resize; geometry: add_circle, move
    # for each: call_source stays 'app'; the result equals the result of the same edit through the editor
    # (tools, solid_geometry, source_file); 1 undo restores the object, 1 redo repeats the change
    # a Gerber with a clear feature keeps the feature and its apertures
    # a joined Gerber without a file order: same solid_geometry area, a warning, and undo restores the records

@pytest.mark.parametrize('event', ['permission', 'disconnect', 'cancel', 'user_change', 'delete_and_undo', 'editor',
                                   'apply_error', 'history_error'])
def test_shape_save_is_safe(real_app, client, event):
    # the worker waits; the event happens; the worker continues
    # the object state is the state before the call (user_change: the state of the user), no new undo step,
    # no new object in the project, and the next change works
    # history_error: the undo limit is full and there are redo steps; both lists are the same steps as before
    # a change without a difference: 'changed' is false, and the redo steps stay
    # 2 changes directly after each other, while the plot of the first one runs: both succeed

def test_shape_references(real_app):
    # 2 pads with the same outline: a different aperture, net or polarity gives different references
    # 2 equal pads: 1 reference with count 2; delete without duplicates: 'ambiguous'; 'one' leaves 1 pad
    # a reference from before a change of the shape, or from a different object: 'does not exist now'
    # operation 2 of 3 fails: the object is unchanged and the error names operation 2
```

- [ ] Run them. Expected: FAIL. First split the editor functions, and run the editor tests with `-k "save or load"`. Then write `ObjectShapes`. Run the new tests. Expected: PASS.
- [ ] Measure 1 change on a large Gerber (about 20,000 records) and write the time in the report of Checkpoint B.

**Checkpoint B:** `run_core.py` passes. This task has the highest risk, so the user can try the editors here.

### Task 5: The menu

**Files:** Create `appMCP/Menu.py`. Test: `tests/test_automation_menu.py`.

**Interfaces:**
- Produces: `GROUPS: dict[str, dict]` with `description: str` and `actions: dict[str, str | None]` (menu action to native tool name; `None` for an action of the router).
- Produces: `SHAPES: dict[str, tuple[str, ...]]` (shape action to object kinds), `catalog() -> list[dict]`, `INSTRUCTIONS: str`, `NEXT: dict[str, str]`, `NOT_IN_MENU: dict[str, str]` (native tool name to reason).
- `catalog()` returns the MCP list. The server needs a dictionary (`Server.py:432` calls `.values()`), so `Client.tools` returns `{tool['name']: tool for tool in Menu.catalog()}`.

| Tool | Actions |
|---|---|
| `flatcam_status` | none. Project, units, objects with kind and size, object that the user edits now, blocked permissions, user notes |
| `flatcam_project` | import and export of files, new, open, save, checkpoints, origin, unit conversion, workflows |
| `flatcam_objects` | select, copy, rename, delete, transform, layout, array, merge, split, convert, display, undo, redo |
| `flatcam_shapes` | find, add, change and delete the pads, tracks, regions, holes, slots, paths, texts, apertures and tools in an object |
| `flatcam_cam` | isolation, clearing, paint, cutout, drill milling, panel, film, fabrication, Boolean operations, exclusion zones |
| `flatcam_gcode` | generate, check, read, export, level, calculators |
| `flatcam_inspect` | capture, measure, bounds, holes, design rule check, connectivity |
| `flatcam_settings` | cutters, preprocessors, machine profiles, preferences, documents |
| `flatcam_machine` | status, connect, disconnect, start, hold, stop, resume, jog, spindle |
| `flatcam_help` | `actions: list[str]`. Returns signature and description for 1 to 10 actions |

Shape actions have 1 name for all kinds: `delete`, `move`, `rotate`, `mirror`, `scale`, `duplicate`, `array`. An action for 1 kind keeps its name (`add_drill`, `add_pad`). The names say what they change, so the model needs no knowledge of the kinds.

`flatcam_status` has the properties `offset` and `limit` (integers) and `accept_project` (string, see Task 8). `flatcam_help` has only `actions`; it accepts at most 10, so it needs no pages. Every other tool has the same 3 properties:

```json
{"action": {"type": "string", "enum": ["isolate", "..."]},
 "objects": {"type": "array", "items": {"type": "string"}, "description": "Object names from flatcam_status."},
 "args": {"type": "object", "description": "Arguments of the action. If one is wrong, the error shows the correct form."}}
```

Each description has 1 sentence with the purpose, the words that users say for it (for example "isolation, copper clearing, NCC, milling, cutout, panel"), and 2 or 3 complete example calls.

`INSTRUCTIONS`, exact text:

```text
You control FlatCAM, a PCB CAM application that is open on the user's screen. Do the work with these tools only. Do not write scripts, do not use the mouse, the keyboard or screenshots, and do not describe steps that you can do yourself.
1. Call flatcam_status once for object names and units.
2. Then call the tool for the task immediately. Give only the values that the user named; the others come from the user's preferences.
3. Follow "next" in each result until the task is complete.
4. If a call fails, correct it with the "use" line and call again. If FlatCAM refuses, tell the user why. Never use the mouse instead.
5. If a result says project_changed, stop. Continue only if the user's request is for the new project. If you are not sure, ask the user.
Do not ask before you create, change or delete objects: the user can undo it. FlatCAM itself asks the user when an approval is necessary.
Typical job: flatcam_project import, flatcam_cam isolate, flatcam_gcode generate, check, export.
```

- [ ] Write the failing tests:

```python
def test_every_tool_is_in_the_menu():
    native = set(SERVICES) | set(PROJECT_HANDLERS) | {n for kind in BY_KIND.values() for n in kind}
    mapped = {n for g in Menu.GROUPS.values() for n in g['actions'].values() if n}
    shapes = {f'{kind}_{op}' for op, kinds in Menu.NATIVE_SHAPES.items() for kind in kinds}
    assert native - mapped - shapes == set(Menu.NOT_IN_MENU)

def test_menu_size():
    text = json.dumps(Menu.catalog(), separators=(',', ':'))
    assert len(Menu.catalog()) == 10 and len(text) <= 14000 and len(Menu.INSTRUCTIONS) <= 1000
    assert not re.search(r'\b(editor|session|revision)\b', text + Menu.INSTRUCTIONS)

def test_menu_schema_is_plain():
    allowed = {'type', 'properties', 'required', 'enum', 'items', 'description'}
    # walk every inputSchema: each key is in `allowed` and each type is one string
```

`NATIVE_SHAPES` is the map from the native operation name (`delete_shape`, `move_shape`) to the kinds. `NOT_IN_MENU` holds the 3 Compact tools, `app_get_capabilities`, the session and selection tools of the editors, and exact duplicates such as `flatcam_get_object`.

- [ ] Run them. Expected: FAIL. Write `Menu.py`. Run them again. Expected: PASS.

### Task 6: The router

**Files:** Create `appMCP/MenuRouter.py`. Modify `appMCP/Gerber.py` (`Client.tools`, `Client.call`). Test: `tests/test_automation_menu.py`.

**Interfaces:**
- Consumes: `Menu`, `ObjectShapes`, `explain_parameter`, `ArgumentError`, `ProjectContext.unique_name`.
- Produces: `signature(name: str) -> str`, for example `isolate(objects, dia:[num], passes?:int, strategy?:offset|voronoi)`.
- Produces: `normalize(client, name: str, objects, args: dict) -> dict`, the arguments of the native tool.
- Produces: `dispatch(client, tool: str, args: dict) -> dict | None | Future`, the same result rules as `Client._call`.
- `Client.call` accepts a menu tool name in all profiles. `Client.tools` returns the menu for the profile `menu`.

`normalize` does these repairs, in this order:

1. `objects` as one string becomes a list. It goes to `names`, or to `name` for a tool with one name.
2. A key that belongs in the single nested object of the tool (`settings`, `parameters`, `options`, `properties`, and `params` of a shape operation) moves there.
3. One value becomes a list where the schema has a list. A numeric text becomes a number where the schema has a number. An enum value matches without case.
4. Missing `units` become the project units. The result shows them.
5. Missing `outnames` or `outname` become `unique_name(<source>_<action>)`.
6. A missing diameter comes from Preferences, in project units. The result has `"used": {"dia": [0.1]}`.

| Action | Preference | Value |
|---|---|---|
| isolate | `tools_iso_tooldia` | All diameters of the list |
| clear copper | `tools_ncc_tools` | All diameters of the list |
| paint | `tools_paint_tooldia` | All diameters of the list |
| cutout | `tools_cutout_tooldia` | The first diameter, as a number |
| mill, drill milling | `tools_mill_tooldia` | The first diameter, as a number |

A preference that is empty or not a positive number gives: `dia: missing. Preferences has no valid diameter for isolate.` If the call has `units` different from the project units, the router converts the value of the preference.

A tool of `appMCP/Machine.py` gets only repair 1.

Shape actions:
- `find` accepts `at: [x, y]`, `area`, `aperture` or `diameter`. It returns `ref`, kind, position and size for each shape.
- `delete`, `move` and the other changes accept `ref`, `refs` or `at`, and `duplicates` (Task 4). If `at` meets more than 1 shape, the error `ambiguous` lists them with their `ref`, and nothing changes.
- `steps: [{"action","args"}]` runs many changes in 1 call and 1 undo step.
- An action for a different kind gives: `add_drill works on Excellon. 'top' is a Gerber object.`

Undo: `client.steps` (Task 4) holds the undo steps that the AI made. A step that the history dropped goes out of it. A step goes into it in only 3 cases: the call made it on the GUI thread before it returned; it is the step that created the objects in the result; or the save of `ObjectShapes` pushed it and registered it (Task 4, step 8). So a step of the user during a long call is never in it. `undo` runs `HistoryManager.undo()` only if the newest step is in it. If not, the text is: `The last change is from the user. Ask the user to undo it.` `redo` has the same rule.

**Permissions of undo and redo:** each step keeps all permissions of the call that made it (for example `delete_object` for a deletion, `create` and `remove_shape` for a split). `undo` and `redo` both need these permissions now, not only at the time of the call. If 1 is off, the error is the normal permission text with the checkbox name, and nothing changes. The step stays in `client.steps`, so it works again after the user ticks the box. If the project is busy, undo and redo wait as in Task 4, step 4.

An argument error returns `{"status":"error","code":"invalid_arguments","message":"dia: expected a list of numbers.","use":"isolate(objects, dia:[num], ...)"}`. A success adds `"next"` from `Menu.NEXT`, with the real output names, at most 120 characters. If the user has an object open in an editor, a change gives the code `user_editing` and `The user edits 'top' now. Ask the user to save or close it.`

- [ ] Write the failing tests with the `real_app` fixture:

```python
def test_isolation_job_through_menu(real_app, menu_client):     # objects: top (Gerber)
    iso = menu_client('flatcam_cam', action='isolate', objects='top', args=dict(dia='0.2'))
    assert iso['status'] == 'ok' and 'generate' in iso['next'] and iso['created'][0] in iso['next']
    job = menu_client('flatcam_gcode', action='generate', objects=iso['created'], args=dict(cut_z=-0.05))
    assert real_app.collection.get_by_name(job['name']).kind == 'cncjob'

def test_menu_repairs_and_defaults(real_app, menu_client):
    # no dia, preference "0.1, 0.3": used.dia == [0.1, 0.3]; two calls give two different names
    # an unknown field: code 'invalid_arguments' and 'use' starts with 'isolate('
    # flatcam_machine jog with step_mm='5': error, not repaired

def test_shape_actions_and_undo(real_app, menu_client):
    # add_track with width='0.3', delete with at=[5, 2.5], undo, redo: the track is gone at the end
    # at on 2 overlapping shapes: 'ambiguous' with 2 refs, no change
    # a change by the user after it: undo is refused, and the user change stays
    # delete an object, undo, set the permission delete_object to off for the same client, redo: refused, the
    # object stays; set it to on: redo works (Task 8 has the same case with a new connection)

def test_menu_examples_are_valid():
    # each example call in the descriptions passes normalize + explain_parameter
```

- [ ] Run them. Expected: FAIL. Write the router. Run them again. Expected: PASS.

### Task 7: Fewer dialogs

**Files:** Create `appMCP/Approvals.py`. Modify `Files.py`, `Projects.py`, `Recovery.py`, `Documents.py`, `Gcode.py`, `Settings.py`, `Machine.py`, `Machining.py`, `GeometryOps.py:379`. Test: `tests/test_automation_menu.py`.

**Interfaces:**
- Produces: `asks(client, name: str, args: dict) -> bool` and `folder_allowed(client, path: Path, writing: bool) -> bool`. `folder_allowed` opens the dialog if the folder has no grant.
- `Projects._confirm` gets the native tool name as a new argument, and runs the action directly if `asks(...)` is false.
- The server holds the grants for each bridge process (Task 8), so they survive a reconnect. Stop and Disconnect delete all of them. A cleared "File reading" or "File saving" box deletes the grants of this direction.

| Case | Dialog |
|---|---|
| Machine connect, start, resume, jog, spindle on | Each time |
| Machine hold, stop, spindle off, disconnect of an idle machine | None |
| Close a project with unsaved changes (`discard: true`) | Each time |
| Write or import Preferences for all projects | Each time |
| Select a machine profile, remove an exclusion zone, edit G-code text | Each time (collision safety) |
| Convert the units | Only if the undo history is not empty. The dialog says that undo is not possible after it |
| Read or write a file, save a checkpoint, save as | Once for each folder and direction in the connection |
| Print a document | Only the print dialog of the system |
| Delete, change or create objects and shapes | None. The permission and undo are enough |
| `file_identify`, new or activated project, document in the project, add an exclusion zone | None |
| Save over the existing project file | None, but with a backup |

- **Backup:** `_save` copies the existing file to a temporary file in the same folder, then uses `os.replace` to publish it as `<name>.FlatPrj.bak`. Only then it replaces the project file. If the backup fails, the project file does not change and the error is `backup_failed`. The check for a changed destination stays.
- A drive root, the home folder and a system folder cannot get a grant. FlatCAM asks for each file there.
- The path checks (`Files._path`, `Projects._local_path`, no links) run before the grant check and again before the access.
- A new export still never overwrites a file.
- The 2 texts, each with the folder path:
  - Read: `Allow the AI client to read files in this folder and its subfolders until you stop the MCP server or disconnect the client?`
  - Write: `Allow the AI client to create files in this folder and its subfolders until you stop the MCP server or disconnect the client? It can replace only the open project file, and FlatCAM keeps a backup of it.`
- This is the real lifetime: a reconnection of the same bridge keeps the permission.

- [ ] Write the failing tests:

```python
def test_dialog_policy(real_app, menu_client, dialogs):         # dialogs: a list that counts the questions
    # delete 2 objects: 0 dialogs, and 1 project undo restores both
    # 3 imports from 1 folder: 1 dialog; an export to the same folder: 1 more; a checkpoint there: 0 more
    # convert units with an undo step: 1 dialog; with an empty history: 0
    # a link in the granted folder to a file outside: refused

def test_project_save_keeps_a_backup(real_app, menu_client, monkeypatch):
    # 2 saves: .bak has the bytes of the version before; a third save replaces .bak
    # a failed backup and a failed publish: the project file still has its old bytes
```

- [ ] Write the code. Remove or correct the old tests that expect a dialog for deletion or for each file.
- [ ] Run `pytest tests/test_automation_menu.py tests/test_automation_files.py tests/test_automation_documents.py tests/test_automation_projects.py tests/test_automation_settings.py tests/test_automation_gcode.py -k "dialog or confirm or approv or file or save or checkpoint" -q -p no:cacheprovider`. Expected: PASS.

### Task 8: The bridge

**Files:** Create `appMCP/Bridge.py`. Modify `appMCP/Server.py`, `flatcam.py:65`, `appCommon/DataPath.py`. Test: `tests/test_automation_menu.py`.

**Interfaces:**
- Produces: `mcp_session_dir() -> str` in `appCommon/DataPath.py`. It is always in a private folder of the user: `%LOCALAPPDATA%\FlatCAM\mcp\<key>` on Windows, `$XDG_RUNTIME_DIR/flatcam/<key>` or `~/.FlatCAM/mcp/<key>` on other systems.
  - `<key>` is `default`, or the first 12 characters of the SHA-256 of the absolute `FLATCAM_DATA_PATH` if this variable is set. So a separate settings folder has separate sessions, but the token never goes into it. That folder can be on a shared drive.
  - It never uses the portable folder, for the same reason.
  - On Windows, the folder inherits the access rights of the user profile: the user, SYSTEM and administrators. If `LOCALAPPDATA` is not a local drive, the server does not write the file. The panel then shows that only Direct HTTP is available.
- Produces: `Bridge.run(stdin, stdout, session_dir) -> int`. `flatcam.py` calls it for `sys.argv[1:] == ['--mcp']`, directly after `freeze_support()` and before the graphics probe and the single-instance check.

**Session file:** `session-<pid>.json` with `{"port","token","pid","started","instance"}`. `instance` is a random id of the FlatCAM process.
- `Server.start()` writes it to a temporary file and publishes it with `os.replace`. On Linux and macOS the file mode is 0600 and the folder mode is 0700.
- Each process deletes only its own file, at Stop and at the exit. At a start, the server also deletes files of processes that do not run. On Windows, use `OpenProcess` for this check. WARNING: do not use `os.kill(pid, 0)` on Windows, because it can stop the process.

**Binding:** the AI can change only the project that it saw.
- The bridge stays with its FlatCAM process while this process runs. Only if the process is gone, the bridge connects to the newest running one.
- **Accepted process:** the bridge keeps 2 values: the process that it is connected to, and the process that the AI accepted. It sends the accepted one in `X-FlatCAM-Instance` at each new connection.
  - The first process that the bridge connects to is the accepted one.
  - After that, the value changes only when a reply has the header `X-FlatCAM-Accepted: 1`. The server sends it only after a successful `accept_project` in this process.
  - So a second reconnection, a server restart in the new process, or a third process does not remove the state "Process changed". Only the acceptance does.
- FlatCAM keeps a record for each bridge id: the bound project, the folder grants and `client.steps`. Before this task, `client.steps` ends with the connection. Stop and Disconnect delete the grants. The bound project stays, because it is not a permission. So the binding stays after a release of the place and after a server restart in the same process.
- Direct HTTP uses the same rules with the HTTP session in place of the bridge id.

| State | How it starts | `flatcam_status` | Reads | Changes |
|---|---|---|---|---|
| Not bound | New bridge without `X-FlatCAM-Instance`, or the first process of the bridge before a status call | Binds the active project | Work | `status_needed` |
| Bound | See the first row. Also if the AI itself opens, creates or activates a project | Normal result | Work | Work |
| Project changed | The active project is not the bound one | Shows both projects. **Does not bind** | Work, with the name of the active project | `project_changed` |
| Process changed | `X-FlatCAM-Instance` is from a different process, and this bridge id has no acceptance in this process | Shows the active project and that FlatCAM is a different one. **Does not bind** | `project_changed` | `project_changed` |

- In the last 2 states, `flatcam_status` has the key `accept` with a short key of the active project. Only `flatcam_status(accept_project=<key>)` binds it. A key of a project that is not active now gives `project_changed` again. If the user activates the bound project again, the state is "Bound" without a key.
- Text of `status_needed`: `Call flatcam_status before the first change.`
- Text of `project_changed`: `The active project is now 'B', not 'A'. Stop. If the user's request is for 'B', call flatcam_status with accept_project "x7f2". If you are not sure, ask the user.` The status result has the same text. For a new conversation about project B, the model needs 1 more call, but no question to the user.
- Full and Compact: the native `app_get_state` has the same function and the same new argument `accept_project`, also through `automation_execute`. These clients do not know the menu. The texts name the tool of the profile.

**Order of the checks for each call:**
1. Process changed: refuse everything except `flatcam_status` and `flatcam_help`. This includes machine hold and stop. The text is `Nothing was sent to the machine. The FlatCAM that you used is closed.` So FlatCAM never sends a machine command to a different process.
2. Permission and workflow checks, as now.
3. Binding, for changes. Machine hold and stop skip only this check: in the same process, there is 1 sender for all projects.

**Bridge:**
- It answers `initialize`, `ping` and `tools/list` itself from `Menu.py`, also when FlatCAM is closed. A client can start first.
- It answers an unknown method with the error -32601, so a client that tries a newer protocol first can fall back.
- It connects at the first `tools/call`. It sends the name of the real client and a random id of its own process (`X-FlatCAM-Bridge`).
- `notifications/cancelled` closes the HTTP request. The server already treats this as a cancel.
- It writes only JSON lines to stdout, and never writes the token to stdout, stderr or a log.

| Case | Behavior |
|---|---|
| The AI client closes stdin (normal end) | The bridge sends DELETE and ends. The place is free at once |
| The bridge stops without DELETE (crash) | A second client gets the place after 60 s without a call. Else the server releases it after 600 s |
| FlatCAM or the server stops or restarts (refused, 401, 404) | The bridge reads the session files again and tries 1 more time, only if the server did not accept the call. For a different process, see "Process changed" |
| The user presses Disconnect: `disconnect_client(reason='user')` | The server refuses this bridge id with 403 until the next Start. A different client can connect. Text: `The user disconnected this client in FlatCAM.` |
| The user clears a permission: `disconnect_client(reason='permission')` | The server cancels the call, as now. It does not refuse the bridge id. The bridge connects again with the new permissions, and the binding stays |

- No session file: `FlatCAM MCP is not running. Ask the user to open FlatCAM and press Start MCP in Plugins > Automation. Then call this tool again.`
- 409: `FlatCAM is in use by <name>. Try again in 1 minute, or ask the user to disconnect it.` The server never takes the place during a running call or workflow.
- An open editor session blocks the idle release now. It can only come from Full or Compact. After 600 s, the server rolls this session back and releases the client.

Security, for the wiki page: the token is new at each start and dies at Stop. A program that already runs under the same user account can read the session file. The same program can read the clipboard today. Other user accounts and web pages cannot connect.

- [ ] Write the failing tests:

```python
def test_bridge_lists_tools_without_flatcam(tmp_path):
    # run `sys.executable flatcam.py --mcp` as a process with an empty session folder:
    # initialize has instructions, tools/list equals Menu.catalog(), a call gives "is not running"
    # an unknown method gives -32601; stdout has only JSON lines; 'PyQt6' is not imported

def test_bridge_follows_server_restart(tmp_path, real_app):
    # call ok; server.stop(): the session file is gone and the call gives "is not running"
    # server.start(): new token, the same bridge process works again; the binding is still there

def test_bridge_releases_the_client(tmp_path, real_app, subtests):
    # for each case: stdin closed, process ended without DELETE (short takeover time), user Disconnect
    # a second bridge connects; after Disconnect the first one gets the 403 text
    # a file of a process that does not run is deleted; a file of a different running process stays
    # a cleared permission: the same bridge connects again, and the binding stays
    # delete an object, undo, clear "Object deletion" in the panel, connect again, redo: refused, the object stays;
    # tick the box again: redo works, because the record of the bridge id keeps client.steps

def test_changes_need_the_project_that_the_ai_saw(tmp_path, real_app, subtests):
    # 2 processes (A, B) with an object top; the bridge is bound to A
    # only the server of A stops: the call gives "is not running", and B gets nothing
    # process A ends: delete top gives 'project_changed', and top in B is there
    # flatcam_status in B without the key, then the server of B stops and starts, and the bridge connects again:
    # machine stop and delete are still refused, and the sender of B gets nothing
    # B ends before the acceptance, C runs: still refused; after the key of C: the delete works in C
    # 1 server: the user activates a second project with top: 'project_changed'; flatcam_status alone does not
    # bind it: the next delete is refused again; flatcam_status with the key: the delete works
    # an old key after 1 more switch: refused; back to the project that is bound now (the last accepted one):
    # works without a key; a return to a project that was bound before needs its key
    # a new bridge process without flatcam_status: 'status_needed'; top is there
    # Compact: app_get_state through automation_execute binds, then a change works
    # machine stop without a binding in the same process: only its permission check applies
    # with FLATCAM_DATA_PATH set: no token file in that folder
```

- [ ] Write the code and run the tests. Expected: PASS. Correct the old tests that use the 60 s default.

**Checkpoint C:** `run_core.py` passes. Report: the size of the menu, the remaining dialogs and a short example dialog.

### Task 9: Fewer tokens in results, better search

**Files:** Modify `appMCP/Server.py:17-28`, `appMCP/Gerber.py:750-773`, `appMCP/MenuRouter.py`, `appMCP/Gcode.py`, `appMCP/Documents.py`, `appMCP/Projects.py`, `appMCP/Machining.py`. Test: `tests/test_automation_menu.py`.

- [ ] For menu calls, remove only `structuredContent`, because it repeats the text. The image blocks of the captures stay. The capture test of Task 1 also checks the image block through the menu. Full and Compact keep `structuredContent`.
- [ ] For menu calls, remove `null` values, empty lists and `status: "ok"` fields inside lists. Round lengths to 4 decimals in mm and 5 in inch.
- [ ] **Pages:** every read action (find, holes, nets, check and so on) accepts `args.offset` and `args.limit` (default 20, at most 100). `flatcam_status` has them as its own properties. A cut list has `total` and `next_offset`. The router removes the 2 keys before the native call, runs the call again, and gives the next part. If the native tool has its own `offset`, the router sends it there. A result of a change has the first 20 references and `total`.
- [ ] **Native limits first.** The router cannot get back data that a native tool removed. Add `offset` and `limit` (at most 100) to these tools. Without them, the result for Full and Compact stays the same.

| Tool | Limit now |
|---|---|
| `flatcam_check_gcode` | 100 violations and 100 assumptions (`appMCP/Gcode.py:329-332`). `offset` applies to both lists; the result gets `assumption_count` |
| Document find | 100 matches; the search itself stops at 101 (`appMCP/Documents.py:270-278`, `:337`). The search continues to `offset + limit + 1`. `total` is absent, `more` stays |
| `project_list` | 100 projects (`appMCP/Projects.py:231`) |
| `app_get_state` | 100 names of the selection (`appMCP/Projects.py:125`) |
| `flatcam_milled_check` | Has `offset`, but always gives 100 items (`appMCP/Machining.py:67`, `:285-292`). Add only `limit`, with the default 100 |

- These tools have pages already, and the router sends `offset` and `limit` to them: `Inspection._page` (`:72`), `ObjectDetails` (`:34`), and `Settings` (`:15`).
- The G-code reads `flatcam_gcode_section` and `flatcam_gcode_parts` count from 1 and use `start` and `count`. The router sends `start = offset + 1` and `count = limit`, and gives `next_offset = next_start - 1`. A page can have fewer lines than `limit`, because the native limit is 32,000 characters. So the router always uses `next_start`, not `offset + limit`.
- `Cam.MAX_OUTPUTS` is a limit for the work, not for the text. It stays.
- [ ] Search all of `appMCP` 1 more time for a cut list without a count or a next page, and add each one to this table.
- [ ] `automation_search`: `tools` stays a list of names with only permitted tools. New keys: `signatures` (for at most 10 results) and `blocked` (name to checkbox label).
- [ ] Split the query into words. Match each word in the names, the descriptions and a synonym table (`screenshot` to `capture`, `gerber file` to `import`, `ncc` to `copper_clear`, and so on). Search the shape tools of the 3 kinds also in project mode.
- [ ] Correct the wrong description of `flatcam_get_object` and `flatcam_select_object` ("Creation supports gerber only").
- [ ] Test `test_search_finds_common_words`: "draw track", "add pad", "screenshot", "open gerber", "drill holes", "clear copper", "save project" and "mill board outline" each have the correct tool in the first 3 results.
- [ ] Test `test_read_actions_have_pages`: 45 objects give 3 pages without a lost or double name, for `flatcam_status` and `find`. A G-code with 150 violations gives all 150, and a document with 150 matches gives all 150. A G-code read in 3 pages gives each line 1 time, the first line included.
- [ ] Run these and the search part of `tests/test_automation.py:1252-1273`. Expected: PASS without a change of the old test.

### Task 10: The panel

**Files:** Modify `appPlugins/ToolAutomation/Tool.py:476-560`, `ToolUI.py:68-91`, `defaults.py:206`. Test: `tests/test_automation.py`, `tests/test_preferences.py`.

**Interfaces:**
- Produces: `bridge_command() -> list[str]`: `[<FlatCAM-cli.exe>, '--mcp']` in the Windows build, `[$APPIMAGE, '--mcp']` in an AppImage, the main executable in the other builds, `[<python>, <flatcam.py>, '--mcp']` from the source.
- Produces: `client_setup(client: str) -> str`.

- [ ] Replace the button "Copy AI Setup Instructions" with "Connect an AI client…". Its dialog has a list of clients, the text to copy, the place of the configuration file and the line "You do this once. The text has no secret." Direct HTTP does not have this line (see below).
- [ ] The first entry is "Any client": the command, the arguments and the general `mcpServers` JSON. Then: OpenCode, Codex, Claude Code, Windsurf, Antigravity, and "Direct HTTP".
- [ ] "Direct HTTP" shows a warning in place of this line: `This text contains the token of the current server start. Do not share it. It stops working when you press Stop, and you must copy it again after each start.` Its copy button is separate and says "Copy with token".
- [ ] Check the format of each client in its official documentation on the day of the work. OpenCode gets `"codemode": false`. Codex gets `tool_timeout_sec = 600`, because its default of 60 s is as short as the approval time limit. If `FLATCAM_DATA_PATH` is set, each text has it as an environment variable.
- [ ] Delete the lines about a temporary client, a script and a read-only check.
- [ ] The profile list is: Menu (recommended), Full, Compact. A saved `compact` stays. Every other user gets Menu.
- [ ] The default of `global_automation_ai_instructions` is empty. A stored text that is equal to the old default counts as empty. A text of the user goes to `flatcam_status` as `user_notes`, at most 1,000 characters.
- [ ] Correct the 3 affected tests. No new test, except 1 case for the old default text.

### Task 11: Proof, one correction round, documents

- [ ] Run `mcp_model_check.py --profile menu` with the same clients, models and start projects as the baseline.
- [ ] Ask the user if the final Full profile gets a run too. It shows which part of the improvement comes from the menu, and which part from the shared changes (Tasks 1, 3 and 4). It is optional, because it uses about the same subscription amount as the baseline.
- [ ] Acceptance for each model:
  - It completes at least as many tasks as in the baseline, and at least 9 of the tasks 1 to 10, and all of the tasks 11 to 13.
  - Its first-run success is at most 1 task lower than in the baseline. A lower number needs the correction round, also if all repeats pass.
  - The model writes no script.
  - The first change is at the latest call 3 for tasks 2 to 7, 9 and 10.
  - For the tasks that both runs complete: fewer tokens, or fewer estimated characters if the client does not report tokens.
  - For the same tasks: the total time is not longer than in the baseline plus 10 %. So a small tool list cannot hide extra calls.
- [ ] If a model does not reach this, do 1 correction round on descriptions, examples, synonyms and `next` texts only. Then run all 10 tasks again for all models, because a shared text can make a different task worse. Report the numbers as they are.
- [ ] Update the wiki page of the Automation plugin, `docs/automation/FlatCAM-Automation-Inventory.xlsx` (menu column) and the changelog.
- [ ] Run `run_core.py`, then `run_gate.py`.

**Checkpoint D and end of the plan:** the user does the manual checks.

| Check | Steps | Expected |
|---|---|---|
| M1 | Start an AI client first, then FlatCAM. Press Start MCP. Ask for the object list. Stop, start, ask again | Works 2 times without a change in the client |
| M2 | Connect each client that you use with the copied text. Ask for the object list in each | Works in each client, one after the other |
| M3 | Ask for an isolation job from a Gerber file to an exported G-code file | 1 dialog to read, 1 dialog to write |
| M4 | Ask to delete an object, then press Ctrl+Z | No dialog; the object comes back |
| M5 | Ask to add a track to a Gerber object, then ask for a picture of it | No editor opens; the picture shows the track |
| M6 | Open the same object in the editor, change it and save it | The editor works as before |

## Backlog (not in this plan)

- Menu action names in workflow steps.
- Many AI clients at the same time.
- Automatic change of the client configuration files.
- Animated shape changes for the AI outside an editor. Full keeps the animated editor sessions.
