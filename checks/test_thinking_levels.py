"""Per-model thinking levels come from each engine's own metadata.

The wizard's thinking controls must follow the selected model, not a fixed
list. These tests pin the parsers (codex catalog, pi table, endpoint entries)
and the wizard-side fallbacks.
"""

from __future__ import annotations

from model_ids import configured_model_ids

from services.config import thinking_levels as tl
from services.webui.pages import wizard
from services.webui.state import app_state

# Sample ids come from this machine's settings (checks/model_ids.py), so a
# local model swap never edits this file; the fallback keeps the suite
# hermetic on machines without configured models. Catalog slugs are bare even
# when the configured id carries a provider prefix ("vendor/model").
MODEL_ID = configured_model_ids()[0]
MODEL_SLUG = MODEL_ID.rsplit("/", 1)[-1].lower()

# -- pure parsers ----------------------------------------------------------- #


def test_levels_from_entry_reads_codex_shaped_levels():
    entry = {
        "id": MODEL_ID,
        "supported_reasoning_levels": [
            {"effort": "xhigh", "description": "deep"},
            {"effort": "low", "description": "fast"},
            {"effort": "medium", "description": "balanced"},
        ],
    }
    assert tl.levels_from_entry(entry) == ("low", "medium", "xhigh")


def test_levels_from_entry_reads_nested_capability_lists():
    entry = {
        "id": "m",
        "capabilities": {"reasoning_efforts": ["high", "low"]},
    }
    assert tl.levels_from_entry(entry) == ("low", "high")
    assert tl.levels_from_entry({"id": "plain"}) == ()


def test_levels_from_entries_keeps_only_models_with_levels():
    entries = [
        {"id": "a", "supported_reasoning_levels": [{"effort": "medium"}]},
        {"id": "b"},
        "not-a-dict",
    ]
    assert tl.levels_from_entries(entries) == {"a": ["medium"]}


def test_parse_codex_catalog_includes_the_default_level():
    doc = {
        "models": [
            {
                "slug": MODEL_SLUG,
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "xhigh"}],
            },
            {"slug": "no-levels"},
        ],
    }
    catalog = tl.parse_codex_catalog(doc)
    assert catalog == {MODEL_SLUG: ("low", "medium", "xhigh")}


def test_parse_pi_table_reads_the_thinking_column():
    text = (
        "provider     model                                      context  "
        "max-out  thinking  images\n"
        "local-swift  ukisai/Swift-1.5-Qwen3.8-Flash-Next-NVFP4  262.1K   "
        "16.4K    yes       yes\n"
        "spark-local  Spark-X2.5-4B                              16.4K    "
        "6.1K     no        no\n"
    )
    table = tl.parse_pi_table(text)
    assert table["local-swift/ukisai/swift-1.5-qwen3.8-flash-next-nvfp4"] is True
    assert table["spark-local/spark-x2.5-4b"] is False


def test_codex_lookup_matches_a_provider_prefixed_listing(monkeypatch):
    monkeypatch.setattr(
        tl,
        "_codex_catalog",
        lambda exe: {MODEL_SLUG: ("low", "medium", "xhigh")},
    )
    assert tl.codex_thinking_levels("codex", MODEL_SLUG) == (
        "low",
        "medium",
        "xhigh",
    )
    assert tl.codex_thinking_levels("codex", f"vendor/{MODEL_SLUG}") == (
        "low",
        "medium",
        "xhigh",
    )
    assert tl.codex_thinking_levels("codex", "unknown") is None


# -- wizard choice functions ------------------------------------------------ #


def test_codex_agent_levels_follow_the_catalog_and_fall_back(monkeypatch):
    monkeypatch.setitem(app_state.values, "opencode_executable", "")
    monkeypatch.setattr(
        "supervisor.runners.codex_runner.find_codex",
        lambda _exe="": "codex",
    )
    monkeypatch.setattr(
        tl,
        "codex_thinking_levels",
        lambda _exe, model: ("low", "medium", "xhigh") if model == MODEL_ID else None,
    )
    assert wizard._agent_variant_choices("codex", MODEL_ID) == [
        "low",
        "medium",
        "xhigh",
    ]
    from services.config.connectivity import REASONING_EFFORT_CHOICES

    assert wizard._agent_variant_choices("codex", "unknown") == list(
        REASONING_EFFORT_CHOICES,
    )


def test_pi_agent_levels_respect_the_models_thinking_flag(monkeypatch):
    monkeypatch.setitem(app_state.values, "opencode_executable", "")
    monkeypatch.setattr(
        "supervisor.runners.pi_runner.find_pi",
        lambda _exe="": "pi",
    )
    monkeypatch.setattr(
        tl,
        "pi_model_thinking",
        lambda _exe, model: model != "no-think",
    )
    from services.config.connectivity import PI_THINKING_CHOICES

    assert wizard._agent_variant_choices("pi", "no-think") == []
    assert wizard._agent_variant_choices("pi", "thinks") == list(PI_THINKING_CHOICES)


def test_supervisor_levels_use_endpoint_metadata_for_the_selected_model(monkeypatch):
    endpoint = "http://judge.test/v1"
    monkeypatch.setitem(app_state.values, "base_url", endpoint)
    monkeypatch.setitem(app_state.values, "codex_base_url", endpoint)
    monkeypatch.setattr(app_state, "supervisor_models_url", endpoint)
    monkeypatch.setattr(
        app_state,
        "supervisor_model_thinking",
        {MODEL_ID: ["low", "medium", "xhigh"]},
    )
    monkeypatch.setattr(
        tl,
        "codex_thinking_levels",
        lambda _exe, model: None if model == "unknown" else ("low", "medium", "xhigh"),
    )
    assert wizard._supervisor_thinking_choices(MODEL_ID) == [
        "low",
        "medium",
        "xhigh",
    ]
    from services.config.connectivity import REASONING_EFFORT_CHOICES

    assert wizard._supervisor_thinking_choices("unknown") == list(
        REASONING_EFFORT_CHOICES,
    )
