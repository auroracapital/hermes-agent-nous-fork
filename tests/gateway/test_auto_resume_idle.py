"""An idle scheduler tick should not resolve a profile's external secret sources."""
from types import SimpleNamespace

import pytest

from gateway import run_auto_resume
from persistence_assembly import open_persistence, profile_scope
from tests.contracts.authority.test_subagent_ledger_contract import S, seed


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    hydrated = []
    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", hydrated.append)
    monkeypatch.setattr(run_auto_resume, "_profile_homes", lambda runner: [("test", tmp_path)])
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        yield store.coordination, hydrated


def test_idle_profile_does_not_request_secrets(scheduler):
    ledger, hydrated = scheduler
    seed(ledger, state=S.COMPLETED)
    assert run_auto_resume.tick_profiles(SimpleNamespace()) == []
    assert hydrated == []


@pytest.mark.parametrize("state,promised", [(S.RESUMABLE, False), (S.EXPIRED, True)])
def test_resume_and_owed_expiry_still_enter_profile(scheduler, tmp_path, monkeypatch, state, promised):
    ledger, hydrated = scheduler
    seed(ledger, state=state, auto_promised=promised)
    monkeypatch.setattr("tools.delegate_tool_auto_resume.tick", lambda start, capacity: ["tick"])
    assert run_auto_resume.tick_profiles(SimpleNamespace()) == ["tick"]
    assert hydrated == [tmp_path]


def test_pending_hand_back_is_retried_even_without_candidates(scheduler, monkeypatch):
    from tools import delegate_tool_resumable as resumable

    pending = (None, "child", "resumable", True)
    retried = []
    monkeypatch.setattr(resumable, "_PENDING_HAND_BACKS", [pending])
    monkeypatch.setattr(resumable, "_hand_back_pending", lambda item: retried.append(item) is None)
    assert run_auto_resume.tick_profiles(SimpleNamespace()) == []
    assert retried == [pending]


def test_unavailable_probe_keeps_full_tick(scheduler, monkeypatch):
    monkeypatch.setattr("gateway.run_idle_gates._profile_session_db_probe", lambda home: None)
    monkeypatch.setattr("tools.delegate_tool_auto_resume.tick", lambda start, capacity: ["tick"])
    assert run_auto_resume.tick_profiles(SimpleNamespace()) == ["tick"]
