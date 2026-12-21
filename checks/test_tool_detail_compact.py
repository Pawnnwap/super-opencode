"""Tool-breadcrumb compaction checks (compact_tool_detail + both engines).

Windows shell tool calls used to fill the 200-char marker with wrapper noise
that repeats on every single call:

    [shell] "C:\\WINDOWS\\...\\powershell.exe" -Command
    '$env:PYTHONIOENCODING="utf-8"; & "C:/Users/<user>/.conda/.../python.exe" -c @" ...'

The compact form keeps the PAYLOAD (the loop detector keys on the marker, so
distinct calls must stay distinct) and drops the ever-repeating wrapper:
absolute exe paths become bare names, `$env:VAR="…"; ` preludes vanish.
"""

import json
import time

from supervisor.analyzers.loop_detector import LoopDetector
from supervisor.runners.codex_support.stream import classify_line as codex_classify
from supervisor.runners.command_common import compact_tool_detail
from supervisor.runners.opencode_support.stream import (
    classify_line as opencode_classify,
)

USER_SAMPLE = (
    '"C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command '
    "'$env:PYTHONIOENCODING=\"utf-8\"; & \"C:/Users/<user>/.conda/envs/work/python.exe\" "
    '-c @" import sys,re sys.stdout.reconfigure(encoding=\'utf-8\'); '
    'import urllib.request; print(\'ok\')"'
)


def test_windows_powershell_wrapper_compacted():
    out = compact_tool_detail(USER_SAMPLE)
    assert out.startswith("python -c")
    for noise in (
        "WINDOWS", "conda", "PYTHONIOENCODING", "C:/", "C:\\", "&",
        "powershell", "-Command",
    ):
        assert noise not in out, noise
    # The actual payload survives.
    assert "sys.stdout.reconfigure" in out
    assert "urllib.request" in out


def test_powershell_command_wrapper_stripped_plain():
    assert compact_tool_detail('powershell -Command "Get-ChildItem -Force"') == "Get-ChildItem -Force"
    assert (
        compact_tool_detail("powershell -NoProfile -NonInteractive -Command 'rg -l pattern E:\\data'")
        == "rg -l pattern E:\\data"
    )
    # Call-operator leading the payload is dropped too.
    assert compact_tool_detail('powershell -Command "& python -c \'print(1)\'"') == "python -c 'print(1)'"


def test_unquoted_cmd_path_becomes_bare_name():
    assert compact_tool_detail("C:\\Windows\\System32\\cmd.exe /c echo hi") == "cmd /c echo hi"
    assert compact_tool_detail("& 'C:/tools/nodejs/node.exe' build.js") == "node build.js"


def test_plain_commands_untouched():
    for cmd in ("git status --short", "python -m pytest -q", "ls -la /tmp"):
        assert compact_tool_detail(cmd) == cmd


def test_env_prelude_stripped_alone():
    assert compact_tool_detail('$env:FOO="bar"; $env:BAZ=\'x\'; pytest -q') == "pytest -q"


def test_identical_semantics_stay_deduped():
    # Same command behind different env preludes (or spellings of the exe
    # path) collapse to ONE marker — they are the same command.
    a = compact_tool_detail('"C:\\A\\python.exe" -c "print(1)"')
    b = compact_tool_detail('"C:\\B\\python.exe" -c "print(1)"')
    c = compact_tool_detail('$env:PY="x"; & "C:\\B\\python.exe" -c "print(1)"')
    assert a == b == c
    # Different payloads stay distinct (loop-detector requirement).
    d = compact_tool_detail('"C:\\A\\python.exe" -c "print(2)"')
    assert d != a


def test_cap_respected():
    out = compact_tool_detail("python -c \"print('" + "x" * 500 + "')\"")
    assert len(out) <= 200


def test_opencode_step_finish_tokens_22x_sum():
    # opencode 2.2.x dropped "tokens.total" (captured live on v2.2.7); the
    # context total is input+output+reasoning. Without the fallback the
    # supervisor's context tracking read 0 for every step on 2.x.
    line = json.dumps(
        {
            "type": "step_finish",
            "part": {
                "type": "step-finish",
                "reason": "tool-calls",
                "cost": 0,
                "tokens": {
                    "input": 16030,
                    "output": 51,
                    "reasoning": 291,
                    "cache": {"read": 0, "write": 0},
                },
            },
        },
    )
    event = opencode_classify(line)
    assert event.kind == "tokens"
    assert event.tokens_total == 16030 + 51 + 291


def test_opencode_step_finish_tokens_explicit_total_wins():
    # Older shapes that still carry "total" keep working.
    line = json.dumps(
        {
            "type": "step_finish",
            "part": {"type": "step-finish", "tokens": {"total": 16531, "input": 16030}},
        },
    )
    assert opencode_classify(line).tokens_total == 16531


def test_opencode_step_finish_tokens_garbage_is_zero():
    for part in (
        {"type": "step-finish", "tokens": {"cache": {"read": 0}}},
        {"type": "step-finish"},
        {},
    ):
        assert opencode_classify(json.dumps({"type": "step_finish", "part": part})).tokens_total == 0


def test_long_url_and_path_runs_stay_linear():
    # Regression: the old `(?:[^\s"']*?[\\/])*` backtracked exponentially on
    # separator runs that never reach an interpreter name. On 2026-11-10 a
    # long URL in a shell command held the GIL for 11+ hours inside this
    # function and froze every job in the worker. 26 segments already took
    # >8s; these must be instant.
    for detail in (
        "https://api.example.com/" + "/".join(f"v{i}" for i in range(40)),
        "C:/" + "/".join(f"seg{i}" for i in range(300)) + "/file.txt",
        "C:\\" + "\\".join(f"seg{i}" for i in range(300)) + "\\file.txt",
    ):
        started = time.perf_counter()
        compact_tool_detail(detail)
        elapsed = time.perf_counter() - started
        assert elapsed < 2.0, (len(detail), elapsed)


def test_urls_are_not_mistaken_for_exe_paths():
    # The scheme's `s:/` matches a drive-letter prefix; it must not be
    # rewritten (and must not trigger the path scan at all).
    for url in (
        "https://api.example.com/v1/tools/python",
        "curl -s https://example.org/~user/bin/node -o out.bin",
    ):
        assert compact_tool_detail(url) == url, compact_tool_detail(url)


def test_oversized_detail_keeps_the_same_prefix():
    detail = "git log --oneline " + "x" * 100_000
    out = compact_tool_detail(detail)
    assert out.startswith("git log --oneline xxx")
    assert len(out) == 200


def test_codex_engine_emits_compact_marker():
    item = {
        "type": "item.completed",
        "item": {"type": "command_execution", "command": USER_SAMPLE},
    }
    event = codex_classify(json.dumps(item))
    assert event is not None and event.kind == "tool"
    assert event.marker.startswith("[shell] python -c")
    assert "conda" not in event.marker and "powershell" not in event.marker


def test_opencode_engine_emits_compact_marker():
    part = {
        "type": "tool",
        "tool": "bash",
        "state": {"input": {"command": USER_SAMPLE}},
    }
    event = opencode_classify(json.dumps({"type": "tool_use", "part": part}))
    assert event is not None and event.kind == "tool"
    assert event.marker.startswith("[bash] python -c")
    assert "conda" not in event.marker and "powershell" not in event.marker


def test_codex_error_item_keeps_its_message():
    # Session-init problems (stale model metadata, MCP init failures) arrive
    # as an `error` ITEM; the marker must carry the message, not render an
    # unexplained bare `[error]`.
    event = codex_classify(json.dumps({
        "type": "item.completed",
        "item": {
            "type": "error",
            "message": "Model metadata for `deepseek-ai/X` not found. "
                       "Defaulting to fallback metadata.",
        },
    }))
    assert event is not None and event.kind == "tool"
    assert event.marker.startswith("[error] Model metadata for")
    assert "fallback metadata" in event.marker


def test_truncated_markers_stay_distinct():
    prefix = (
        "cd D:\\workspace\\some\\long\\study\\path; Add-Content "
        "-LiteralPath indicator.py -Encoding ascii -Value @' "
    )
    a = compact_tool_detail(prefix + "def step_1(): pass " + "x" * 300)
    b = compact_tool_detail(prefix + "def step_2(): pass " + "y" * 300)
    assert len(a) == 200 and len(b) == 200
    assert a != b


def test_truncated_identical_payloads_still_collapse():
    payload = "cd D:\\ws; Add-Content -LiteralPath a.py -Value @' " + "z" * 400
    assert compact_tool_detail(payload) == compact_tool_detail(payload)


def test_quoted_program_files_wrapper_is_unwrapped():
    out = compact_tool_detail(
        '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -Command '
        '"Set-Content -LiteralPath out.py -Value 1"'
    )
    assert out == "Set-Content -LiteralPath out.py -Value 1"


def test_quoted_spaced_long_path_stays_linear():
    detail = (
        '"C:/Program Files/dir with space/'
        + "/".join(f"seg{i}" for i in range(200))
        + '/pwsh.exe"'
    )
    started = time.perf_counter()
    compact_tool_detail(detail)
    assert time.perf_counter() - started < 2.0


# --------------------------------------------------------------------------- #
# Tool-call identity must include the call arguments.                        #
#                                                                            #
# Incident (2026-12-21 study batch): the run was killed as a "tool loop:    #
# repeated the same tool call ([read] ab_workflow.py)".                      #
# The seven reads were a sequential scan of one 93 KB file with different   #
# offset/limit pairs; the marker dropped offset/limit, so all seven looked   #
# identical and max_consecutive=6 fired.                                     #
# --------------------------------------------------------------------------- #

_AB_WORKFLOW = r"D:\studies\llm_research\template_studies\study_example\ab_workflow.py"

# The seven chunked reads from the killed session (10:37:48-10:38:05), in
# trace order.
_INCIDENT_READS = (
    (1, 125),
    (860, 140),
    (1200, 60),
    (225, 200),
    (660, 145),
    (1107, 95),
    (425, 240),
)


def _opencode_tool_marker(tool, inp):
    part = {
        "type": "tool",
        "tool": tool,
        "state": {"status": "completed", "input": inp},
    }
    event = opencode_classify(json.dumps({"type": "tool_use", "part": part}))
    assert event is not None and event.kind == "tool"
    return event.marker


def test_chunked_reads_of_one_file_are_distinct_markers():
    markers = [
        _opencode_tool_marker(
            "read", {"path": _AB_WORKFLOW, "offset": off, "limit": lim},
        )
        for off, lim in _INCIDENT_READS
    ]
    assert len(set(markers)) == len(_INCIDENT_READS), markers
    for (off, lim), marker in zip(_INCIDENT_READS, markers):
        assert f"offset={off}" in marker, marker
        assert f"limit={lim}" in marker, marker
        assert "ab_workflow.py" in marker, marker


def test_incident_chunked_read_scan_never_fires_the_loop_detector():
    detector = LoopDetector()
    signals = [
        detector.record_tool(
            _opencode_tool_marker(
                "read", {"path": _AB_WORKFLOW, "offset": off, "limit": lim},
            ),
        )
        for off, lim in _INCIDENT_READS
    ]
    assert signals == [None] * len(_INCIDENT_READS)


def test_identical_read_chunks_are_STILL_a_loop():
    # Negative control: the same slice repeated six times is the real loop
    # the detector exists for, and the marker still collapses it to one key.
    detector = LoopDetector()
    marker = _opencode_tool_marker(
        "read", {"path": _AB_WORKFLOW, "offset": 1, "limit": 125},
    )
    signals = [detector.record_tool(marker) for _ in range(6)]
    assert signals[-1] is not None
    assert "repeated the same tool call" in signals[-1].reason


def test_offset_zero_is_part_of_the_identity():
    marker = _opencode_tool_marker(
        "read", {"path": _AB_WORKFLOW, "offset": 0, "limit": 100},
    )
    assert "offset=0" in marker, marker
    assert "limit=100" in marker, marker


# A six-chunk scan of one driver file was flagged as "repeated the same tool
# call" because the worker process had loaded a pre-fix marker builder.
_CHUNK_SCAN_READS = (
    (1, 230),
    (680, 260),
    (1000, 380),
    (1500, 330),
    (259, 240),
    (554, 130),
)


def test_six_chunked_reads_of_one_file_are_distinct_and_not_a_loop():
    markers = [
        _opencode_tool_marker(
            "read", {"path": _AB_WORKFLOW, "offset": off, "limit": lim},
        )
        for off, lim in _CHUNK_SCAN_READS
    ]
    assert len(set(markers)) == len(markers), markers
    detector = LoopDetector()
    assert [
        detector.record_tool(marker) for marker in markers
    ] == [None] * len(markers)


def test_unknown_argument_names_stay_in_the_identity():
    # A future/renamed paging argument must not fall out of the marker and
    # collapse distinct reads back into one loop-detector key.
    a = _opencode_tool_marker(
        "read", {"path": _AB_WORKFLOW, "startLine": 1, "endLine": 50},
    )
    b = _opencode_tool_marker(
        "read", {"path": _AB_WORKFLOW, "startLine": 51, "endLine": 100},
    )
    assert a != b, (a, b)
    assert "startLine=1" in a and "startLine=51" in b


def test_chunked_reads_stay_distinct_when_the_path_hits_the_cap():
    long_path = "D:\\" + "\\".join(f"segment{i}" for i in range(40)) + "\\big.py"
    a = _opencode_tool_marker("read", {"path": long_path, "offset": 1, "limit": 50})
    b = _opencode_tool_marker("read", {"path": long_path, "offset": 51, "limit": 50})
    assert len(a) <= 208 and len(b) <= 208  # marker prefix + capped detail + digest
    assert a != b


def test_command_is_kept_when_a_description_is_present():
    # `description` wins the primary-detail slot for readability; the command
    # must still be in the identity, or two different commands sharing one
    # description collapse into a single marker.
    a = _opencode_tool_marker(
        "bash",
        {"description": "check the probe", "command": "python probe_a.py"},
    )
    b = _opencode_tool_marker(
        "bash",
        {"description": "check the probe", "command": "python probe_b.py"},
    )
    assert a != b, (a, b)
    assert "probe_a.py" in a and "probe_b.py" in b


def test_shell_command_identity_unchanged():
    marker = _opencode_tool_marker("bash", {"command": "ls -l probe.txt"})
    assert marker == "[bash] ls -l probe.txt"


def test_grep_pattern_identity_includes_the_searched_path():
    a = _opencode_tool_marker("grep", {"pattern": "sweep_share", "path": "D:\\a"})
    b = _opencode_tool_marker("grep", {"pattern": "sweep_share", "path": "D:\\b"})
    assert a != b, (a, b)


def test_write_and_edit_identity_includes_content_digests():
    w_a = _opencode_tool_marker("write", {"path": "out.txt", "content": "alpha"})
    w_b = _opencode_tool_marker("write", {"path": "out.txt", "content": "beta"})
    w_a2 = _opencode_tool_marker("write", {"path": "out.txt", "content": "alpha"})
    assert w_a != w_b
    assert w_a == w_a2  # identical writes still collapse to one key
    e_a = _opencode_tool_marker(
        "edit",
        {"path": "design.md", "oldString": "one", "newString": "two"},
    )
    e_b = _opencode_tool_marker(
        "edit",
        {"path": "design.md", "oldString": "one", "newString": "three"},
    )
    assert e_a != e_b

