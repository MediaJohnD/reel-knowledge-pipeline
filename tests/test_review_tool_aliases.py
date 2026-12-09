"""Known tool identities must win over ambiguous search results."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def review():
    path = Path(__file__).resolve().parents[1] / "scripts" / "review_new_reels.py"
    spec = importlib.util.spec_from_file_location("review_aliases_under_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("name", ["Hermes", "Hermes Agent", "  HERMES   agent  "])
def test_alias_precedes_search(review, monkeypatch, name):
    monkeypatch.setattr(review, "extract", lambda *a: ([], [], [name]))
    monkeypatch.setattr(review, "searx", lambda *a: pytest.fail("alias must precede search"))
    seen = []

    def repo(full):
        seen.append(full)
        return {
            "full_name": full,
            "exists": True,
            "url": f"https://github.com/{full}",
            "readme_head": "Hermes Agent",
        }

    monkeypatch.setattr(review, "gh_repo", repo)
    monkeypatch.setattr(review, "repo_ok", lambda *a: True)
    monkeypatch.setattr(review, "is_library", lambda *a: True)
    monkeypatch.setattr(review, "context7", lambda *a: (None, "unavailable(no key)"))
    ev, _, fetched, independent = review.research(None, "", {}, "")
    assert seen == ["NousResearch/hermes-agent"]
    assert ev["sites"] == []
    assert "https://github.com/NousResearch/hermes-agent" in fetched & independent


@pytest.mark.parametrize(
    "library_id,accepted",
    [
        ("/meta/hermes", False),
        ("/other/hermes-agent", False),
        ("/NousResearch/hermes-agent", True),
        ("/unrelated/sdk", False),
    ],
)
def test_context7_checks_known_identity(review, monkeypatch, library_id, accepted):
    calls = []

    def http(method, url, **kwargs):
        calls.append(kwargs["params"])
        return SimpleNamespace(
            status_code=200, text="docs", json=lambda: {"results": [{"id": library_id}]}
        )

    monkeypatch.setattr(review, "http", http)
    text, status = review.context7("Hermes", "test-key")
    assert (text == "docs") is accepted
    assert len(calls) == (2 if accepted else 1)
    if not accepted:
        assert "mismatch" in status


def test_context7_selects_matching_result_after_collision(review, monkeypatch):
    calls = []

    def http(method, url, **kwargs):
        calls.append(kwargs["params"])
        return SimpleNamespace(
            status_code=200,
            text="correct docs",
            json=lambda: {
                "results": [{"id": "/meta/hermes"}, {"id": "/nousresearch/hermes-agent"}]
            },
        )

    monkeypatch.setattr(review, "http", http)
    assert review.context7("Hermes Agent", "test-key")[0] == "correct docs"
    assert calls[0]["libraryName"] == "NousResearch/hermes-agent"
    assert calls[1]["libraryId"] == "/nousresearch/hermes-agent"


def test_unknown_tool_keeps_context7_fallback(review, monkeypatch):
    def http(method, url, **kwargs):
        return SimpleNamespace(
            status_code=200, text="docs", json=lambda: {"results": [{"id": "/some/new-project"}]}
        )

    monkeypatch.setattr(review, "http", http)
    assert review.context7("New Project", "test-key") == ("docs", "ok /some/new-project")
