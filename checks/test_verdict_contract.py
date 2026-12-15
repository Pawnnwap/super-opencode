"""The verdict contract is per call: only calls that ask for it get it.

The system prompt carries no verdict vocabulary, so a call that does not pass
``want_verdict=True`` must never be parsed as a verdict and must never be
repaired into one.
"""

from __future__ import annotations

from types import SimpleNamespace

from supervisor.core.llm_support.chat import chat, resume_chat
from supervisor.core.llm_support.judgement import judge_plan
from supervisor.core.llm_support.models import SupervisorVerdict


def _reply(text: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
    )


def _supervisor(workspace, create):
    return SimpleNamespace(
        _system="system",
        _history=[],
        _last_opencode_output=None,
        _reuse_identical_verdicts=False,
        _last_verdict=None,
        _last_judged_content=None,
        _max_tokens=100000,
        _token_warnings=[],
        _truncation_enabled=False,
        _history_verbatim_turns=1,
        _history_budget_fraction=0.35,
        _log_prompt=lambda *_a, **_k: None,
        _client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
        _model="primary",
        _model_backup=None,
        _reasoning_body=None,
        _max_history_turns=40,
        _compact_intermediate_steps=False,
        _extract_and_store_opencode_output=lambda *_a, **_k: None,
        _workspace=workspace,
    )


def test_want_verdict_appends_contract_to_request(tmp_path):
    seen: dict = {}

    def create(**kwargs):
        seen["messages"] = kwargs["messages"]
        return _reply(
            "CRITERIA:\n- [UNMET] target — missing\nNEXT_ACTION: do it\nDONE: no",
        )

    supervisor = _supervisor(tmp_path, create)
    verdict = chat(supervisor, "judge this", want_verdict=True)

    last = seen["messages"][-1]
    assert last["role"] == "user"
    assert "DONE: yes|no" in last["content"]
    assert verdict.unstructured is False
    assert verdict.all_targets_met is False


def test_plain_call_sends_no_contract_and_never_repairs(tmp_path):
    calls: list = []

    def create(**kwargs):
        calls.append(kwargs["messages"])
        return _reply("plan looks good, tighten step 3")

    supervisor = _supervisor(tmp_path, create)
    verdict = chat(supervisor, "review this plan")

    assert len(calls) == 1
    assert "DONE: yes|no" not in calls[0][-1]["content"]
    assert verdict.all_targets_met is False
    assert verdict.feedback == "plan looks good, tighten step 3"
    assert verdict.unstructured is False


def test_repair_appends_instead_of_replacing(tmp_path):
    replies = [
        "The agent still has not run the tests.",
        "CRITERIA:\n- [UNMET] tests — never run\nNEXT_ACTION: run pytest\nDONE: no",
    ]
    calls: list = []

    def create(**kwargs):
        calls.append(kwargs)
        return _reply(replies[len(calls) - 1])

    supervisor = _supervisor(tmp_path, create)
    verdict = chat(supervisor, "judge this", want_verdict=True)

    assert len(calls) == 2
    assert "The agent still has not run the tests." in verdict.raw
    assert "DONE: no" in verdict.raw
    assert verdict.all_targets_met is False


def test_resume_uses_checkpoint_want_verdict(tmp_path):
    calls: list = []

    def create(**kwargs):
        calls.append(kwargs)
        return _reply("plan feedback without a verdict block")

    payload = {
        "schema": 1,
        "phase": "plan",
        "round": 1,
        "total": 2,
        "output": "plan output",
        "messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "plan prompt"},
        ],
        "history": [],
        "record_content": "plan prompt",
        "user_content": "plan prompt",
        "should_record_user": True,
    }
    supervisor = _supervisor(tmp_path, create)
    verdict = resume_chat(supervisor, payload)

    assert len(calls) == 1
    assert verdict.feedback == "plan feedback without a verdict block"
    assert verdict.all_targets_met is False


def test_judge_plan_does_not_strip_text():
    text = "DONE: no\nNEXT_ACTION: tighten step 3"

    def fake_chat(msg, history_content=None, **kwargs):
        return SupervisorVerdict(raw=text, all_targets_met=False, feedback=text)

    supervisor = SimpleNamespace(
        _get_evaluation_context=lambda: ("", ""),
        _build_experience_context=lambda: "",
        _chat=fake_chat,
    )
    verdict = judge_plan(supervisor, "plan output", 1, 2)

    assert verdict.raw == text
    assert verdict.feedback == text
    assert verdict.all_targets_met is False
