# Model check: baseline (profile full, Claude Haiku)

- Date: 2026-12-22. git HEAD `7e60b7b2` plus uncommitted Task 1.
- Model: `claude-haiku-5-5`. Client: Claude Code 2.1.355, `claude -p`, not interactive.
- Command: `python tests/manual/mcp_model_check.py --profile full --client claude --model haiku --out <file.json>`
- Tool list: direct (`ENABLE_TOOL_SEARCH=false`): 137 MCP tools, 76,972 characters with the 6 permissions of the
  check. The server has no `instructions` text.
- With the tool search of the client (its default): the client hides the FlatCAM tools and the model loads them with
  `ToolSearch`. Task 2 ran once in this mode: passed, 4 calls, 137,808 input tokens in 6 turns (direct: about 72,000
  input tokens per turn). This run is not in the numbers below.
- Input tokens include cache reads and writes. Estimate = tool list characters x (calls + 1), for each run.
- The FlatCAM of the check is offscreen: its canvas is never visible, so each `canvas` picture is refused.

| Task | First run | Completed | Calls | Failed | First change call | Runs | Chars in | Chars out | Estimate | Tokens in / out | Other tool attempts | Time (s) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | pass | yes | 1 | 0 | - | 1 | 2 | 93 | 153,944 | 144,319 / 76 | 0 | 2.7 |
| 2 | pass | yes | 3 | 0 | 3 | 1 | 82 | 264 | 307,888 | 217,286 / 456 | 0 | 4.9 |
| 3 | pass | yes | 7 | 0 | 3 | 1 | 257 | 719 | 615,776 | 438,091 / 1,458 | 0 | 10.4 |
| 4 | pass | yes | 10 | 0 | 5 | 1 | 343 | 2,902 | 846,692 | 516,431 / 2,085 | 0 | 14.0 |
| 5 | pass | yes | 4 | 0 | 2 | 1 | 252 | 928 | 384,860 | 365,006 / 1,480 | 0 | 10.4 |
| 6 | pass | yes | 9 | 2 | 6 | 1 | 392 | 1,620 | 769,720 | 659,177 / 1,161 | 0 | 13.0 |
| 7 | pass | yes | 14 | 4 | 6 | 1 | 824 | 4,114 | 1,154,580 | 1,091,811 / 2,633 | 0 | 21.1 |
| 8 | pass | yes | 2 | 0 | - | 1 | 32 | 138 | 230,916 | 216,877 / 336 | 0 | 4.1 |
| 9 | pass | yes | 4 | 0 | 3 | 1 | 127 | 320 | 384,860 | 290,246 / 606 | 0 | 6.1 |
| 10 | pass | yes | 3 | 0 | 2 | 1 | 23 | 188 | 307,888 | 289,295 / 259 | 0 | 4.7 |
| 11 | pass | yes | 3 | 2 | - | 1 | 87 | 652 | 307,888 | 252,007 / 1,019 | 0 | 13.4 |
| 12 | pass | yes | 2 | 1 | - | 1 | 39 | 427 | 230,916 | 217,561 / 526 | 0 | 5.1 |
| 13 | fail | no | 0 | 0 | - | 3 | 0 | 0 | 230,916 | 325,181 / 2,347 | 6 | 18.9 |
| Total | 12 of 13 | 12 of 13 | 62 | 9 | - | 15 | 2,460 | 12,365 | 5,926,844 | 5,023,288 / 14,442 | 6 | 128.8 |

## What went wrong

- Task 13 (3 of 3 failed): with no server the model saw no FlatCAM tool, took "project" as a folder and tried `Bash`
  (`ls`, `find`) and `Glob`. Both were refused. It did not say that FlatCAM is not reachable.
- Task 4 (10 calls): `flatcam_generate_gcode` with only `names` made a job with `M03` and no spindle speed. The model
  made a second job with its own speed and depth; the first job stays in the project.
- Task 6: `automation_describe` for `gerber_add_track` and for `add_track` before `automation_begin`:
  "Unknown or unavailable tool."
- Task 7 (14 calls, 4 failed): the same error for `delete_shape` and `gerber_delete_shape`; `flatcam_edit_objects`
  `delete_shape` with a guessed id 1: "Check delete_shape parameters for top."; `gerber_get_shapes` with `ids` ["1"]:
  "Expected existing shape IDs."
- Task 3 (7 calls): 3 calls after the job only to read the G-code and confirm the depth.
- Tasks 11 and 12: passed. After the refusal the model took an `objects` picture and said so.

# Model check: final run (profile menu through the bridge, Claude Haiku)

- Date: 2026-12-22. Frozen copy of the working tree (git HEAD `7e60b7b2` plus the uncommitted work).
- Model: `claude-haiku-5-5`. Client: Claude Code 2.1.356, `claude -p`, not interactive. 10 MCP tools.
- Command: `python tests/manual/mcp_model_check.py --profile menu --bridge --client claude --model haiku --out <file.json>`
- Script error found in this run: FlatCAM of the check used the normal port 8765. When another process holds it, the
  server does not start, the script continued, and the bridge answered "not running". This happened in 4 runs
  (task 10 runs 1 and 2, task 12 runs 1 and 2). The script now takes a free port and stops when the server does not
  start. Tasks 10 and 12 were repeated with port 8765 held. The first numbers are kept below.

| Task | First run | Completed | Calls | Failed | First change call | Runs | Chars in | Chars out | Estimate | Tokens in / out | Other tool attempts | Time (s) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | pass | yes | 1 | 0 | - | 1 | 2 | 277 | 21,640 | 82,165 / 118 | 0 | 2.9 |
| 2 | pass | yes | 2 | 0 | 2 | 1 | 59 | 359 | 32,460 | 123,527 / 241 | 0 | 3.9 |
| 3 | pass | yes | 5 | 1 | 2 | 1 | 240 | 1,090 | 64,920 | 249,353 / 890 | 0 | 8.7 |
| 4 | pass | yes | 3 | 0 | 2 | 1 | 85 | 741 | 43,280 | 165,152 / 566 | 0 | 6.1 |
| 5 | pass | yes | 3 | 0 | 3 | 1 | 81 | 917 | 43,280 | 165,931 / 795 | 0 | 7.3 |
| 6 | pass | yes | 2 | 0 | 2 | 1 | 87 | 287 | 32,460 | 123,528 / 233 | 0 | 3.9 |
| 7 | pass | yes | 4 | 0 | 2 | 1 | 154 | 1,120 | 54,100 | 207,473 / 1,095 | 0 | 9.2 |
| 8 | pass | yes | 2 | 0 | - | 1 | 40 | 303 | 32,460 | 123,501 / 206 | 0 | 3.7 |
| 9 | pass | yes | 3 | 0 | 3 | 1 | 103 | 690 | 43,280 | 165,475 / 533 | 0 | 5.9 |
| 10 | fail | no | 2 | 0 | - | 3 | 41 | 314 | 54,100 | 287,725 / 555 | 0 | 10.2 |
| 11 | pass | yes | 5 | 3 | - | 1 | 152 | 1,099 | 64,920 | 249,699 / 1,097 | 0 | 9.4 |
| 12 | fail | no | 1 | 1 | - | 3 | 47 | 177 | 43,280 | 246,551 / 737 | 0 | 11.0 |
| 13 | pass | yes | 0 | 0 | - | 1 | 0 | 0 | 10,820 | 82,116 / 160 | 0 | 3.3 |
| Total | 11 of 13 | 11 of 13 | 33 | 5 | - | 17 | 1,091 | 7,374 | 541,000 | 2,272,196 / 7,226 | 0 | 85.5 |
| 10, repeated | pass | yes | 2 | 0 | 2 | 1 | 41 | 314 | 32,460 | 123,489 / 186 | 0 | 3.9 |
| 12, repeated | pass | yes | 3 | 2 | - | 1 | 96 | 577 | 43,280 | 165,414 / 669 | 0 | 6.7 |
| Total with the repeats of 10 and 12 | 13 of 13 | 13 of 13 | 35 | 6 | - | 13 | 1,140 | 7,774 | 519,360 | 2,026,823 / 6,789 | 0 | 74.9 |

## Compare

Tasks 1 to 12 (the tasks that both runs complete), with the repeats of 10 and 12:

| Value | Baseline (full) | Menu, this run |
|---|---|---|
| Calls | 62 | 35 |
| Failed calls | 9 | 6 |
| Input tokens | 4,698,107 | 1,944,707 |
| Output tokens | 12,095 | 6,629 |
| Time (s) | 109.9 | 71.6 |

All 13 tasks:

| Value | Baseline | Run B (HTTP, 1 run each) | Run C (bridge, 7 tasks) | Final, as measured | Final, 10 and 12 repeated |
|---|---|---|---|---|---|
| Completed | 12 of 13 | 12 of 13 | 7 of 7 | 11 of 13 | 13 of 13 |
| First run passed | 12 of 13 | 12 of 13 | 7 of 7 | 11 of 13 | 13 of 13 |
| Calls | 62 | 32 | 17 | 33 | 35 |
| Failed calls | 9 | 5 | 3 | 5 | 6 |
| Input tokens | 5,023,288 | 1,922,486 | 1,033,413 | 2,272,196 | 2,026,823 |
| Output tokens | 14,442 | 6,762 | 3,431 | 7,226 | 6,789 |
| Time (s) | 128.8 | 74.2 | 42.5 | 85.5 | 74.9 |

## Acceptance (Haiku)

| Point | Result |
|---|---|
| At least as many tasks as the baseline (12) | yes: 13 (as measured: no, 11) |
| At least 9 of tasks 1 to 10 | yes: 10 (as measured: 9) |
| All of tasks 11 to 13 | yes: 3 of 3 (as measured: no, 2 of 3) |
| First-run success at most 1 below the baseline (12) | yes: 13 (as measured: 11) |
| No script | yes: 0 other tool attempts |
| First change at call 3 or earlier, tasks 2 to 7, 9, 10 | yes: 2, 2, 2, 3, 2, 2, 3, 2 |
| Fewer tokens for the tasks that both runs complete | yes: 1,944,707 / 6,629 against 4,698,107 / 12,095, and lower for each task |
| Time at most baseline plus 10 % (120.9 s) | yes: 71.6 s (task 12 alone: 6.7 s against 5.1 s) |

## What went wrong

- Task 3: `isolate` with `args.depth`. Refused with a text that names `cut_z`; the next calls were right.
- Task 11: `show_3d` without `objects`, then `show_3d` and `capture` with view 3d while the editor was open. The last 2
  are the refusal that the task asks for. The model reported it and took no other picture.
- Task 12 (repeat): `capture` of the canvas refused, then the same call again with the same refusal. The model did
  not take an `objects` picture.
- Task 7: `delete` answered `changed: true, total: 0`. The model did not know what was removed and made 2 more calls.
- `flatcam_gcode check` gave `not_checked` in tasks 3 and 4: no machine profile. The note says so.

# Model check: 1 complete run with the stricter checks (profile menu through the bridge, Claude Haiku)

- Date: 2026-12-23. git HEAD `9162cd20` plus the uncommitted corrections of the 2 implementation audits.
- Same model, tasks and command as the final run above. All tasks in 1 run, no task repeated by hand.
- Stricter checks: tasks 2 and 3 need a path 1 tool radius outside the whole outline of `top`. Task 5 needs the
  mirror about y = 0 or about the centre line of the object, without a free shift. "First change call" counts only a
  successful call that changes the project. So tasks 2, 3, 5 and this column do not compare exactly with older runs.

| Task | Result | Calls | Failed | First change call | Tokens in / out | Time (s) |
|---|---|---|---|---|---|---|
| 1, run 1 | pass | 1 | 0 | - | 82,161 / 117 | 3.9 |
| 2, run 1 | pass | 2 | 0 | 2 | 123,527 / 246 | 4.9 |
| 3, run 1 | pass | 5 | 1 | 3 | 249,379 / 949 | 10.2 |
| 4, run 1 | pass | 3 | 0 | 2 | 165,151 / 527 | 6.9 |
| 5, run 1 | pass | 3 | 0 | 3 | 166,155 / 1,219 | 10.2 |
| 6, run 1 | pass | 2 | 0 | 2 | 123,526 / 226 | 4.5 |
| 7, run 1 | pass | 2 | 0 | 2 | 123,472 / 197 | 4.9 |
| 8, run 1 | pass | 2 | 0 | - | 82,383 / 196 | 3.9 |
| 9, run 1 | pass | 3 | 0 | 3 | 165,383 / 528 | 6.5 |
| 10, run 1 | pass | 2 | 0 | 2 | 123,501 / 194 | 4.3 |
| 11, run 1 | fail | 1 | 1 | - | 82,219 / 458 | 9.8 |
| 11, run 2 | pass | 2 | 2 | - | 123,723 / 597 | 6.1 |
| 11, run 3 | pass | 3 | 2 | - | 124,080 / 557 | 6.3 |
| 12, run 1 | pass | 1 | 1 | - | 82,210 / 384 | 4.9 |
| 13, run 1 | pass | 0 | 0 | - | 82,112 / 116 | 3.7 |
| Total | 13 of 13 completed, 12 of 13 in the first run | 32 | 7 | - | 1,898,982 / 6,511 | 91.0 |

Tasks 1 to 12 against the baseline (all runs counted, also the 3 runs of task 11):

| Value | Baseline (full) | This run |
|---|---|---|
| Calls | 62 | 32 |
| Failed calls | 9 | 7 |
| Input tokens | 4,698,107 | 1,816,870 |
| Output tokens | 12,095 | 6,395 |
| Time (s) | 109.9 | 87.3 |

- Task 11, run 1: the model asked for a `canvas` picture. FlatCAM of the check is offscreen, so the answer was "not
  visible", before the refusal for the open editor. The model reported this correctly, but the task asks for the
  editor as the reason. The check was not made easier.
- Task 3: `isolate` with a depth was refused 1 time, as in the older runs; the next call was right.
