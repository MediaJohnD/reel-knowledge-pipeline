"""The reviewer must stay off the desktop GPU while another holder has the lease."""

import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
LONG = "x" * 3000  # past condense()'s 2500-char shortcut, so it wants the model


@pytest.fixture
def review(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "review_gpu_under_test", ROOT / "scripts" / "review_new_reels.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "CLAIMS", tmp_path / "claims.json")
    return mod


def hold(mod, key=None, seconds=600):
    entry = {"who": "bench-session", "until": time.time() + seconds}
    mod.CLAIMS.write_text(json.dumps({key or mod.LEASE_KEY: entry}), encoding="utf-8")


@pytest.mark.parametrize("registry", [None, "not json", "[]", "{}"])
def test_missing_or_unreadable_registry_is_free(review, registry):
    if registry is not None:
        review.CLAIMS.write_text(registry, encoding="utf-8")
    assert review.gpu_holder() is None


def test_only_a_live_desktop_lease_holds(review):
    hold(review)
    assert review.gpu_holder() == "bench-session"
    hold(review, seconds=-1)
    assert review.gpu_holder() is None
    for other in ("local-gpu-tower.lease", "local-gpu-laptop.lease"):
        hold(review, key=review.LEASE_KEY.replace("local-gpu.lease", other))
        assert review.gpu_holder() is None


def test_waits_until_released(review):
    hold(review)
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        review.CLAIMS.unlink()

    review.wait_for_gpu(sleep=sleep)
    assert naps == [review.GPU_POLL_S]


def test_wait_budget_is_shared_across_the_run(review):
    hold(review)
    naps = []
    for _ in range(2):
        with pytest.raises(review.GpuBusy):
            review.wait_for_gpu(sleep=naps.append)
    assert sum(naps) == review.GPU_WAIT_S


def test_condense_does_not_call_ollama_while_held(review, monkeypatch):
    hold(review)
    calls = []
    monkeypatch.setattr(review, "http", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(review, "GPU_WAIT_S", 0)
    settings = SimpleNamespace(llm=SimpleNamespace(ollama_host="http://x"))
    with pytest.raises(review.GpuBusy):
        review.condense(settings, LONG, "w")
    assert not calls


def test_lease_taken_inside_a_model_call_defers_too(review, tmp_path, monkeypatch, capsys):
    import reel_pipeline.config
    from reel_pipeline.llm_client import GpuLeaseHeldError

    item = {"status": "done", "note_path": str(tmp_path / "note.md")}
    (tmp_path / "state.json").write_text(json.dumps({"items": {"a": item}}), encoding="utf-8")
    settings = SimpleNamespace(inbox_dir=tmp_path)
    monkeypatch.setattr(reel_pipeline.config, "load_settings", lambda: settings)
    monkeypatch.setattr(review, "MANIFEST", tmp_path / "review" / "reviewed.json")
    monkeypatch.setattr(review, "rereview_delivered", lambda *a: None)
    monkeypatch.setattr(review, "select", lambda *a: [("a", item)])

    def review_one(*a):
        raise GpuLeaseHeldError("bench-session")  # what call_llm() raises

    monkeypatch.setattr(review, "review_one", review_one)

    review.run(["--apply"])

    assert not review.MANIFEST.exists()
    assert (
        capsys.readouterr()
        .out.splitlines()[-1]
        .startswith("deferred: GPU lease held by bench-session")
    )


@pytest.mark.parametrize("taken_mid_item", [False, True])
def test_held_lease_defers_without_burning_an_attempt(
    review, tmp_path, monkeypatch, capsys, taken_mid_item
):
    import reel_pipeline.config

    item = {"status": "done", "note_path": str(tmp_path / "note.md")}
    (tmp_path / "state.json").write_text(json.dumps({"items": {"a": item}}), encoding="utf-8")
    settings = SimpleNamespace(inbox_dir=tmp_path)
    monkeypatch.setattr(reel_pipeline.config, "load_settings", lambda: settings)
    monkeypatch.setattr(review, "MANIFEST", tmp_path / "review" / "reviewed.json")
    monkeypatch.setattr(review, "rereview_delivered", lambda *a: None)
    monkeypatch.setattr(review, "select", lambda *a: [("a", item)])
    monkeypatch.setattr(review, "GPU_WAIT_S", 0)
    started = []

    def review_one(*a):
        started.append(a)
        hold(review)
        review.wait_for_gpu()  # what condense() does

    monkeypatch.setattr(review, "review_one", review_one)
    if not taken_mid_item:
        hold(review)

    review.run(["--apply"])  # returns normally: exit code 0

    assert len(started) == int(taken_mid_item)
    assert not review.MANIFEST.exists()
    assert capsys.readouterr().out.splitlines()[-1].startswith("deferred: GPU lease held by")


def test_lease_taken_outside_the_review_loop_defers(review, tmp_path, monkeypatch, capsys):
    """rereview_delivered and --rereview call the model with no per-item handler."""
    import reel_pipeline.config
    from reel_pipeline.llm_client import GpuLeaseHeldError

    (tmp_path / "state.json").write_text(json.dumps({"items": {}}), encoding="utf-8")
    monkeypatch.setattr(
        reel_pipeline.config, "load_settings", lambda: SimpleNamespace(inbox_dir=tmp_path)
    )

    def rereview_delivered(*a):
        raise GpuLeaseHeldError("bench-session")

    monkeypatch.setattr(review, "rereview_delivered", rereview_delivered)

    review.run(["--apply"])

    assert (
        capsys.readouterr()
        .out.splitlines()[-1]
        .startswith("deferred: GPU lease held by bench-session")
    )
