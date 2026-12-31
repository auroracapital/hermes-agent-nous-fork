"""Retention parity at the compaction boundary (#84718).

Compaction re-injects the todo list verbatim (``TODO_INJECTION_HEADER`` +
``TodoStore.format_for_injection``) while skill instructions are pruned down
to ``[SKILL_PRUNED: ...]`` markers. The imperative crosses the boundary; the
policy that governed it does not. These tests pin the coupling fix: when the
compressed transcript carries prune markers AND a todo snapshot is being
re-injected, the snapshot block must also carry an explicit instruction to
reload those skills before acting on the preserved tasks.

Invariants covered:

* the notice names every pruned skill with its exact ``skill_view`` call;
* skill guidance recovery now survives at least as well as the todo snapshot
  (same message, same strip lifecycle);
* the notice rides AFTER ``TODO_INJECTION_HEADER`` so the stale-snapshot
  strip removes both together — repeated boundaries never accumulate;
* deterministic and bounded — same input, same bytes; marker cap shared with
  the summary re-injection path;
* absent when nothing was pruned (zero recurring cost for clean sessions).
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent.context_compressor import (
    _MAX_PRUNED_SKILL_MARKERS,
    _skill_pruned_marker,
)
from agent.conversation_compression import (
    _PRUNED_SKILL_RELOAD_NOTICE_HEADER,
    _pruned_skill_reload_notice,
    _strip_stale_todo_snapshot,
)
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tools.todo_tool import TODO_INJECTION_HEADER


def _build_agent_with_db(db, session_id: str, platform: str = "cli"):
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
        from run_agent import AIAgent

        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            model="test/model",
            platform=platform,
            quiet_mode=True,
            persistence=db,
            session_id=session_id,
            skip_context_files=True,
            skip_memory=True,
        )

    compressor = MagicMock()
    compressor.compression_count = 1
    compressor.last_prompt_tokens = 0
    compressor.last_completion_tokens = 0
    compressor._last_summary_error = None
    compressor._last_compress_aborted = False
    compressor._last_summary_auth_failure = False
    compressor._last_aux_model_failure_model = None
    compressor._last_aux_model_failure_error = None
    agent.context_compressor = compressor
    agent.compression_in_place = False
    return agent


def _msgs(n=20):
    # Large enough that the fake compressor's output is a genuine shrink —
    # the no-growth commit guard refuses compressions that grow the
    # transcript (see test_compression_rotation_state.py for the same shape).
    return [
        {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"m{i} " + "x" * 400,
        }
        for i in range(n)
    ]


class TestPrunedSkillReloadNotice:
    """Unit contract of the notice builder."""

    def test_names_every_pruned_skill_with_reload_call(self):
        summary = (
            "[CONTEXT COMPACTION] summary\n\n## Pruned Skills\n"
            + _skill_pruned_marker("hodle-design-system")
            + "\n"
            + _skill_pruned_marker("frontend-design")
        )
        notice = _pruned_skill_reload_notice(
            [{"role": "user", "content": summary}]
        )
        assert notice.startswith(_PRUNED_SKILL_RELOAD_NOTICE_HEADER)
        assert "skill_view(name='hodle-design-system')" in notice
        assert "skill_view(name='frontend-design')" in notice

    def test_only_a_matching_full_reload_clears_the_earlier_marker(self):
        import json

        payload = {"success": True, "name": "alpha", "content": "Instructions", "path": "alpha/SKILL.md"}
        call = {"name": "skill_view", "arguments": json.dumps({"name": "alpha"})}
        rows = [
            {"role": "user", "content": _skill_pruned_marker("alpha")},
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": call}]},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps(payload)},
        ]
        assert _pruned_skill_reload_notice(rows) == ""
        rows[-1]["content"] += "\n\n[Tool loop warning: repeated read]"
        rows.append({"role": "user", "content": _skill_pruned_marker("beta")})
        notice = _pruned_skill_reload_notice(rows)
        assert "skill_view(name='alpha')" not in notice
        assert "skill_view(name='beta')" in notice
        for change in ({"file": "references/a.md"}, {"success": False}, {"content": ""}, {"name": "other"}):
            rows[2]["content"] = json.dumps({**payload, **change})
            assert "skill_view(name='alpha')" in _pruned_skill_reload_notice(rows)
        rows[2]["content"] = json.dumps(payload)
        rows[2]["tool_call_id"] = "other"
        assert "skill_view(name='alpha')" in _pruned_skill_reload_notice(rows)
        rows[2]["tool_call_id"] = "c1"
        rows.append({"role": "user", "content": _skill_pruned_marker("alpha")})
        assert "skill_view(name='alpha')" in _pruned_skill_reload_notice(rows)

    def test_category_and_plugin_reloads_use_their_own_result_shapes(self):
        import json

        for requested, result in (
            ("cat/alpha", {"name": "alpha", "path": "cat/alpha/SKILL.md"}),
            ("bundle:alpha", {"name": "bundle:alpha", "skill_dir": "/bundle/alpha"}),
        ):
            call = {"name": "skill_view", "arguments": json.dumps({"name": requested})}
            payload = {"success": True, "content": "Instructions", **result}
            rows = [
                {"role": "user", "content": _skill_pruned_marker(requested)},
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": call}]},
                {"role": "tool", "tool_call_id": "c1", "content": json.dumps(payload)},
            ]
            assert not _pruned_skill_reload_notice(rows), requested
            rows[2]["content"] += "\n\n[Tool loop hard stop: repeated read]"
            assert not _pruned_skill_reload_notice(rows), requested
            for change in ({"file": "references/a.md"}, {"name": "other"}):
                rows[2]["content"] = json.dumps({**payload, **change})
                assert _pruned_skill_reload_notice(rows), requested
            if requested == "cat/alpha":
                rows[2]["content"] = json.dumps({**payload, "path": "other/alpha/SKILL.md"})
                assert _pruned_skill_reload_notice(rows)

    def test_resolved_directories_identify_real_reloads(self, tmp_path, monkeypatch):
        import json

        from agent import skill_utils
        from tools import skills_tool

        local, external = tmp_path / "skills", tmp_path / "extra"
        monkeypatch.setattr(skills_tool, "SKILLS_DIR", local)
        monkeypatch.setattr(skill_utils, "get_external_skills_dirs", lambda: [external])
        for folder in (local / "ns" / "beta", external / "cat" / "alpha", local / "alias"):
            folder.mkdir(parents=True)
            label = "renamed" if folder.name == "alias" else folder.name
            (folder / "SKILL.md").write_text(f"---\nname: {label}\ndescription: Test\n---\nRead me.", encoding="utf-8")
        unresolved = []
        for requested in ("cat/alpha", "ns:beta", "alias", "ns/beta"):
            raw = skills_tool.skill_view(requested, preprocess=False)
            assert json.loads(raw)["success"], raw
            if requested == "ns/beta":
                raw += "\n\n[SYSTEM NOTICE — iteration budget checkpoint] You have used 8 of 10 iterations."
            call = {"name": "skill_view", "arguments": json.dumps({"name": requested})}
            rows = [
                {"role": "user", "content": _skill_pruned_marker(requested)},
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": call}]},
                {"role": "tool", "tool_call_id": "c1", "content": raw},
            ]
            if _pruned_skill_reload_notice(rows):
                unresolved.append(requested)
        assert not unresolved

    def test_blank_line_suffixes_keep_a_complete_reload_but_not_broken_data(self):
        import json

        from agent.conversation_loop import RUN_BUDGET_WRAPUP_NOTICE
        from agent.prompt_builder import format_steer_marker

        payload = {"success": True, "name": "alpha", "content": "Instructions", "path": "alpha/SKILL.md"}
        good = json.dumps(payload)
        call = {"name": "skill_view", "arguments": json.dumps({"name": "alpha"})}
        rows = [
            {"role": "user", "content": _skill_pruned_marker("alpha")},
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": call}]},
            {"role": "tool", "tool_call_id": "c1", "content": good},
        ]
        suffixes = (
            f"\n\n{RUN_BUDGET_WRAPUP_NOTICE}",
            "\n\nLSP diagnostics introduced by this edit:\nERROR [1:1] {broken",
            format_steer_marker("keep going"),
        )
        for suffix in suffixes:
            rows[2]["content"] = good + suffix
            assert not _pruned_skill_reload_notice(rows), suffix
        for broken in (
            good[:-1] + suffixes[0],
            good + "trailing",
            good + "\ntrailing",
            good + good,
            "note\n\n" + good,
            json.dumps([payload]) + suffixes[0],
            json.dumps({**payload, "success": False}) + suffixes[0],
            json.dumps({**payload, "name": "other"}) + suffixes[0],
        ):
            rows[2]["content"] = broken
            assert "skill_view(name='alpha')" in _pruned_skill_reload_notice(rows), broken

    def test_legacy_flat_category_skill_reload_clears_its_marker(self, tmp_path, monkeypatch):
        import json

        from agent import skill_utils
        from tools import skills_tool

        local = tmp_path / "skills"
        monkeypatch.setattr(skills_tool, "SKILLS_DIR", local)
        monkeypatch.setattr(skill_utils, "get_external_skills_dirs", list)
        (local / "cat").mkdir(parents=True)
        (local / "cat" / "flat.md").write_text("---\nname: flat\ndescription: Test\n---\nRead me.", encoding="utf-8")
        for requested in ("cat/flat", "cat:flat", "flat"):
            raw = skills_tool.skill_view(requested, preprocess=False)
            payload = json.loads(raw)
            assert payload["success"] and payload["skill_dir"] is None, raw
            call = {"name": "skill_view", "arguments": json.dumps({"name": requested})}
            rows = [
                {"role": "user", "content": _skill_pruned_marker(requested)},
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": call}]},
                {"role": "tool", "tool_call_id": "c1", "content": raw},
            ]
            assert not _pruned_skill_reload_notice(rows), requested
            if requested == "flat":
                continue
            for change in (
                {"path": "other/flat.md"}, {"path": "xcat/flat.md"}, {"name": "other"},
                {"skill_dir": "/elsewhere"}, {"file": "references/a.md"},
            ):
                rows[2]["content"] = json.dumps({**payload, **change})
                assert _pruned_skill_reload_notice(rows), (requested, change)

    def test_partial_support_file_and_file_path_results_keep_the_reminder(self):
        import json

        def notice(requested, result, **arguments):
            call = {"name": "skill_view", "arguments": json.dumps({"name": requested, **arguments})}
            payload = {"success": True, "content": "Instructions", **result}
            return _pruned_skill_reload_notice([
                {"role": "user", "content": _skill_pruned_marker(requested)},
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": call}]},
                {"role": "tool", "tool_call_id": "c1", "content": json.dumps(payload)},
            ])

        mains = (
            ("alpha", {"name": "alpha", "path": "alpha/SKILL.md"}),
            ("alpha", {"name": "alpha", "path": "scripts/alpha/SKILL.md"}),
            ("alpha", {"name": "alpha", "path": "cat/alpha.md", "skill_dir": None}),
            ("cat/alpha", {"name": "alpha", "path": "cat/alpha.md", "skill_dir": None}),
            ("bundle:alpha", {"name": "bundle:alpha", "skill_dir": "/bundle/alpha"}),
        )
        for requested, result in mains:
            assert not notice(requested, result), result
            assert not notice(requested, {**result, "truncated": False}), result
            assert not notice(requested, result, file_path=None), result
            assert notice(requested, {**result, "truncated": True}), result
            assert notice(requested, result, file_path="references/a.md"), result
        for path, skill_dir in (
            ("alpha/references/a.md", "/skills/alpha"),
            ("alpha/references/alpha.md", None),
            ("references/alpha.md", None),
            ("alpha/templates/alpha.md", None),
            ("alpha/references/alpha/SKILL.md", None),
            ("alpha/notes.md", None),
            ("alpha.md", "/skills/alpha"),
            ("alpha", None),
        ):
            assert notice("alpha", {"name": "alpha", "path": path, "skill_dir": skill_dir}), path

    def test_tool_quotes_do_not_create_reload_tasks_or_enter_the_next_summary(self):
        from agent.context_compressor import _collect_ghosted_skill_names
        from agent.context_compressor_tail import _lean_recovery_stub

        marker = _skill_pruned_marker("cat/alpha")
        rows = [{"role": "tool", "content": f"E   AssertionError: expected no notice in {marker}"}]
        assert not _pruned_skill_reload_notice(rows)
        assert not _collect_ghosted_skill_names(rows)
        for prefix in ("", "[skill_view] name=cat/alpha (120 chars) ", _lean_recovery_stub("skill_view", 120, "") + " "):
            rows[0]["content"] = prefix + marker
            assert _collect_ghosted_skill_names(rows) == ["cat/alpha"]
            assert "cat/alpha" in _pruned_skill_reload_notice(rows)

    def test_collects_markers_from_pruned_tool_rows_in_tail(self):
        # A pruned skill_view row that survived inside the protected tail
        # carries the marker in tool-role content.
        rows = [
            {"role": "user", "content": "[CONTEXT COMPACTION] summary"},
            {"role": "assistant", "content": "ok"},
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "[skill_view] name=big-skill (18000 chars) "
                + _skill_pruned_marker("big-skill"),
            },
        ]
        notice = _pruned_skill_reload_notice(rows)
        assert "skill_view(name='big-skill')" in notice

    def test_deduplicates_and_preserves_first_seen_order(self):
        marker_a = _skill_pruned_marker("alpha")
        marker_b = _skill_pruned_marker("beta")
        rows = [
            {"role": "user", "content": f"{marker_a}\n{marker_b}\n{marker_a}"},
            {"role": "tool", "content": marker_a},
        ]
        notice = _pruned_skill_reload_notice(rows)
        assert notice.count("skill_view(name='alpha')") == 1
        assert notice.index("alpha") < notice.index("beta")

    def test_empty_when_nothing_pruned(self):
        rows = [
            {"role": "user", "content": "[CONTEXT COMPACTION] summary"},
            {"role": "user", "content": "tail"},
        ]
        assert _pruned_skill_reload_notice(rows) == ""

    def test_bounded_by_shared_marker_cap(self):
        text = "\n".join(
            _skill_pruned_marker(f"skill-{i}")
            for i in range(_MAX_PRUNED_SKILL_MARKERS + 15)
        )
        notice = _pruned_skill_reload_notice([{"role": "user", "content": text}])
        assert notice.count("skill_view(name=") == _MAX_PRUNED_SKILL_MARKERS


    def test_notice_does_not_feed_the_marker_extractor(self):
        """The notice must never re-trigger marker extraction on the next
        boundary — it references skills WITHOUT the canonical prefix."""
        from agent.context_compressor import _extract_pruned_skill_names

        notice = _pruned_skill_reload_notice(
            [{"role": "user", "content": _skill_pruned_marker("once")}]
        )
        assert _extract_pruned_skill_names(notice) == []


class TestSkillGuidanceSurvivesWithTodos:
    """Behavioral: skill reload guidance rides the same boundary artifact as
    the preserved todo list — retention parity, not asymmetry."""

    def _run_compaction(self, tmp_path: Path, summary_content: str):
        db = open_persistence(profile_scope(home=tmp_path))
        parent = "PARENT_SKILL_TODO_PARITY"
        seed_session(db, parent, "cli")
        agent = _build_agent_with_db(db, parent)
        agent.context_compressor.compress.return_value = [
            {"role": "user", "content": summary_content},
            {"role": "assistant", "content": "acknowledged"},
            {"role": "user", "content": "tail"},
        ]
        agent._todo_store._items = [
            {
                "id": "remove",
                "content": "Remove the Lightning screen",
                "status": "pending",
            }
        ]
        compressed, _ = agent._compress_context(
            _msgs(), "sys", approx_tokens=120_000
        )
        db.close()
        return compressed

    def test_reload_instruction_travels_with_todo_snapshot(self, tmp_path):
        summary = (
            "[CONTEXT COMPACTION] summary\n\n## Pruned Skills\n"
            + _skill_pruned_marker("hodle-design-system")
        )
        compressed = self._run_compaction(tmp_path, summary)
        tail_text = str(compressed[-1]["content"])
        assert TODO_INJECTION_HEADER in tail_text
        assert "Remove the Lightning screen" in tail_text
        # Parity: the same message that preserved the imperative carries the
        # policy-recovery instruction.
        assert _PRUNED_SKILL_RELOAD_NOTICE_HEADER in tail_text
        assert "skill_view(name='hodle-design-system')" in tail_text
        # Ordering: header first (the synthetic-row classifier keys on it),
        # notice after, inside the same strip window.
        assert tail_text.index(TODO_INJECTION_HEADER) < tail_text.index(
            _PRUNED_SKILL_RELOAD_NOTICE_HEADER
        )


    def test_synthetic_row_classification_unbroken(self, tmp_path):
        """A snapshot+notice appended as its own row must still classify as
        compression scaffolding, never as a real user turn."""
        from agent.context_compressor import ContextCompressor
        from agent.conversation_compression import _is_real_user_message

        summary = (
            "[CONTEXT COMPACTION] summary\n\n## Pruned Skills\n"
            + _skill_pruned_marker("frontend-design")
        )
        db = open_persistence(profile_scope(home=tmp_path))
        parent = "PARENT_SKILL_TODO_SYNTH"
        seed_session(db, parent, "cli")
        agent = _build_agent_with_db(db, parent)
        # Assistant tail → snapshot cannot merge; standalone flagged row.
        agent.context_compressor.compress.return_value = [
            {"role": "user", "content": summary},
            {"role": "assistant", "content": "acknowledged"},
        ]
        agent._todo_store._items = [
            {"id": "t1", "content": "task A", "status": "pending"}
        ]
        compressed, _ = agent._compress_context(
            _msgs(), "sys", approx_tokens=120_000
        )
        db.close()
        snapshot_rows = [
            m
            for m in compressed
            if isinstance(m, dict)
            and TODO_INJECTION_HEADER in str(m.get("content") or "")
        ]
        assert len(snapshot_rows) == 1
        row = snapshot_rows[0]
        assert _PRUNED_SKILL_RELOAD_NOTICE_HEADER in str(row["content"])
        assert row.get("_todo_snapshot_synthetic") is True
        assert not _is_real_user_message(row)
        assert ContextCompressor._is_synthetic_compression_user_turn(row)


class TestNoticeStripLifecycle:
    """The notice is stripped with the stale snapshot — never accumulates."""

    def test_strip_removes_snapshot_and_notice_together(self):
        content = (
            "real user words\n\n"
            + TODO_INJECTION_HEADER
            + "\n- [ ] t1. old task (pending)\n\n"
            + _PRUNED_SKILL_RELOAD_NOTICE_HEADER
            + "\nreload skill_view(name='old-skill') first."
        )
        stripped = _strip_stale_todo_snapshot(content)
        assert stripped == "real user words"
        assert _PRUNED_SKILL_RELOAD_NOTICE_HEADER not in stripped

    def test_strip_removes_snapshot_from_list_content(self):
        content = [
            {
                "type": "text",
                "text": (
                    "real user words\n\n"
                    + TODO_INJECTION_HEADER
                    + "\n- [ ] t1. old task (pending)\n\n"
                    + _PRUNED_SKILL_RELOAD_NOTICE_HEADER
                    + "\nreload skill_view(name='old-skill') first."
                ),
            },
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
        ]
        stripped = _strip_stale_todo_snapshot(content)
        assert len(stripped) == 2
        assert stripped[0] == {"type": "text", "text": "real user words"}
        assert stripped[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}

    def test_repeated_boundaries_keep_single_notice(self, tmp_path):
        """Second compaction with a tail already carrying snapshot+notice
        refreshes in place instead of stacking duplicates (#26981 parity)."""
        summary = (
            "[CONTEXT COMPACTION] summary\n\n## Pruned Skills\n"
            + _skill_pruned_marker("hodle-design-system")
        )
        stale_tail = (
            "keep this human text\n\n"
            + TODO_INJECTION_HEADER
            + "\n- [ ] t0. stale task (pending)\n\n"
            + _PRUNED_SKILL_RELOAD_NOTICE_HEADER
            + "\nstale notice body skill_view(name='stale-skill')."
        )
        db = open_persistence(profile_scope(home=tmp_path))
        parent = "PARENT_SKILL_TODO_RESTRIP"
        seed_session(db, parent, "cli")
        agent = _build_agent_with_db(db, parent)
        original = _msgs()
        agent.context_compressor.compress.return_value = [
            {"role": "user", "content": summary},
            # Conforming-engine shape (#118900): the kept assistant row is the
            # transcript's own last reply, so the commit guard sees it present
            # and the snapshot still merges into the trailing human row.
            {"role": "assistant", "content": original[-1]["content"]},
            {"role": "user", "content": stale_tail},
        ]
        agent._todo_store._items = [
            {"id": "t1", "content": "fresh task", "status": "pending"}
        ]
        compressed, _ = agent._compress_context(
            original, "sys", approx_tokens=120_000
        )
        db.close()
        tail_text = str(compressed[-1]["content"])
        assert tail_text.count(TODO_INJECTION_HEADER) == 1
        assert tail_text.count(_PRUNED_SKILL_RELOAD_NOTICE_HEADER) == 1
        assert "stale task" not in tail_text
        assert "stale-skill" not in tail_text
        assert "fresh task" in tail_text
        assert "skill_view(name='hodle-design-system')" in tail_text
        assert "keep this human text" in tail_text
