"""Ghost-skill defense tests (#32106, salvage of PR #44166).

When compaction reduces an old ``skill_view`` result to a metadata-only
summary, the model still believes the skill is loaded even though its
instructions are gone. The defense has three layers:

- P0/P1: the pruned tool-result summary carries a canonical
  ``[SKILL_PRUNED: ...]`` marker with the exact reload call, and the
  system prompt (SKILLS_GUIDANCE) tells the model how to react to it.
- Phase-1 protection: a skill loaded just before compaction (or actively
  referenced in the protected tail) keeps its full body through the
  ordinary prune passes.
- P2: markers entering the summarizer are extracted BEFORE the aux LLM
  call and deterministically re-injected if the model paraphrased them
  away — including on the static fallback path.

Test patterns for the marker emit checks adapted from PR #32375
(@LeonSGP43) with credit.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import (
    SKILL_PRUNED_MARKER_PREFIX,
    SUMMARY_PREFIX,
    ContextCompressor,
    _collect_ghosted_skill_names,
    _extract_pruned_skill_names,
    _reinject_pruned_skill_markers,
    _skill_pruned_marker,
    _summarize_tool_result,
)

def _make_compressor(**overrides):
    kwargs = dict(
        model="test/model",
        quiet_mode=True,
        protect_first_n=1,
        protect_last_n=2,
    )
    kwargs.update(overrides)
    with patch(
        "agent.context_compressor.get_model_context_length", return_value=100000
    ):
        return ContextCompressor(**kwargs)

def _skill_view_pair(call_id, skill_name, size=6000):
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "skill_view",
                    "arguments": f'{{"name":"{skill_name}"}}',
                },
            }],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": f"# {skill_name} instructions\n" + "x" * size,
        },
    ]


def _guide_reload(call_id, size=3072):
    pair = _skill_view_pair(call_id, "guide", size)
    pair[1]["content"] = json.dumps({
        "success": True, "name": "guide", "path": "guide/SKILL.md", "content": pair[1]["content"],
    })
    return pair


class TestSkillPrunedMarkerEmit:
    """Marker emit — patterns adapted from PR #32375 (@LeonSGP43)."""

    @pytest.mark.parametrize("path", [
        "references/api.md", "references/SKILL.md", "/srv/skills/guide/references/SKILL.md",
        "/srv/skills/guide/templates/chapter/SKILL.md",
    ])
    def test_attachment_stays_unmarked_across_repeated_compaction(self, path):
        pair = _skill_view_pair("ref", "guide")
        args = json.dumps({"name": "guide", "file_path": path})
        pair[0]["tool_calls"][0]["function"]["arguments"] = args
        body = json.dumps({"success": True, "file": path, "content": "x" * 3000})
        stub = _summarize_tool_result("skill_view", args, body)
        for text in (stub, "[Duplicate tool output — same content as a more recent call]", body[:100]):
            pair[1]["content"] = text
            assert not _collect_ghosted_skill_names(pair)
            assert _skill_pruned_marker("guide") not in _summarize_tool_result("skill_view", args, text)

    @pytest.mark.parametrize("path", [
        "SKILL.md", "./SKILL.md", "/srv/skills/guide/SKILL.md", "C:/skills/guide/SKILL.md",
        "/srv/skills/scripts/guide/SKILL.md", "/assets/skills/guide/SKILL.md",
        "/srv/skills/guide/guide-v2/SKILL.md", "legacy",
    ])
    def test_main_file_loss_still_marks_an_explicit_file_read(self, path):
        pair = _guide_reload("explicit")
        args = json.dumps({"name": "guide", "file_path": path})
        pair[0]["tool_calls"][0]["function"]["arguments"] = args
        result = json.loads(pair[1]["content"])
        if path == "legacy":  # flat skills ignore file_path
            result.update(path="guide.md", skill_dir=None)
        else:
            del result["path"]
            result["file"] = path
        pair[1]["content"] = json.dumps(result)
        assert _collect_ghosted_skill_names(pair) == ["guide"]
        pair[1]["content"] = _summarize_tool_result("skill_view", args, pair[1]["content"])
        assert _skill_pruned_marker("guide") in pair[1]["content"]
        assert _collect_ghosted_skill_names(pair) == ["guide"]
        assert _skill_pruned_marker("guide") in _summarize_tool_result("skill_view", args, pair[1]["content"])

    def test_support_file_loss_does_not_mark_the_main_instructions_as_missing(self):
        from agent.conversation_compression import _pruned_skill_reload_notice

        handoff = {"role": "user", "content": SUMMARY_PREFIX + "\n" + _skill_pruned_marker("guide")}
        extra = _skill_view_pair("ref", "guide")
        args = json.dumps({"name": "guide", "file_path": "references/api.md"})
        extra[0]["tool_calls"][0]["function"]["arguments"] = args
        extra[1]["content"] = json.dumps({"success": True, "file": "references/api.md", "content": "x" * 3000})
        c = _make_compressor(tail_mode="lean")
        c.tail_token_budget = 10000
        original = [handoff] + _guide_reload("main") + extra
        for i in range(7):
            original.extend([{"role": "assistant", "content": "checking"},
                             {"role": "tool", "tool_call_id": str(i), "content": "checked"}])
        rows, _ = c._commit_window(original, list(original), 0, 0, 1)
        assert rows[2]["content"] == original[2]["content"]
        assert rows[4]["content"] != original[4]["content"]
        assert not _pruned_skill_reload_notice(rows)
        assert _pruned_skill_reload_notice([handoff] + rows[3:])
        assert not _collect_ghosted_skill_names(extra)
        assert _skill_pruned_marker("guide") not in _summarize_tool_result("skill_view", args, extra[1]["content"])

    def test_skill_view_summary_marks_pruned_content(self):
        summary = _summarize_tool_result(
            "skill_view", '{"name":"docker-management"}', "x" * 6000
        )
        assert summary.startswith("[skill_view] name=docker-management (6,000 chars)")
        assert _skill_pruned_marker("docker-management") in summary
        assert "reload with skill_view(name='docker-management')" in summary

    def test_every_loaded_skill_view_is_marked_failed_views_are_not(self):
        """Small skills lose their body to the stub too, so they get the marker; a failed view loaded nothing."""
        summary = _summarize_tool_result(
            "skill_view", '{"name":"docker-management"}', "x" * 1234
        )
        assert summary == "[skill_view] name=docker-management (1,234 chars) " + _skill_pruned_marker("docker-management")
        failed = json.dumps({"success": False, "error": "Skill 'nope' not found. " + "Available: a, b. " * 30})
        failed_stub = _summarize_tool_result("skill_view", '{"name":"nope"}', failed)
        assert SKILL_PRUNED_MARKER_PREFIX not in failed_stub
        # Neither the raw failure nor its stub is listed for reload later, by the collector or the fallback summary.
        for content in (failed, failed_stub):
            turns = _skill_view_pair("call_nope", "nope")
            turns[1]["content"] = content
            assert _collect_ghosted_skill_names(turns) == []
            assert "skill_view(name='nope')" not in _make_compressor()._build_static_fallback_summary(turns)
        # Parallel loads on one assistant row are each listed under their own name.
        pair_one, pair_two = _skill_view_pair("call_1", "one", 300), _skill_view_pair("call_2", "two", 300)
        row = {**pair_one[0], "tool_calls": pair_one[0]["tool_calls"] + pair_two[0]["tool_calls"]}
        assert _collect_ghosted_skill_names([row, pair_one[1], pair_two[1]]) == ["one", "two"]

    def test_marker_extractor_round_trips_the_emitted_marker(self):
        """Emit and check sides share one canonical string.

        The original PR #44166 emitted ``[SKILL_PRUNED:`` but presence-
        checked ``[SKILL_PRUNED]`` — re-injection fired even when the
        marker had survived. Pin the round trip.
        """
        summary = _summarize_tool_result("skill_view", '{"name":"pdf"}', "x" * 6000)
        assert _extract_pruned_skill_names(summary) == ["pdf"]
        assert _skill_pruned_marker("pdf") in summary

class TestReinjectPrunedSkillMarkers:

    def test_reinjects_when_marker_paraphrased_away(self):
        out = _reinject_pruned_skill_markers(
            "The pdf skill was loaded earlier but its content was summarized.",
            ["pdf"],
        )
        assert _skill_pruned_marker("pdf") in out
        assert "## Pruned Skills" in out

    def test_partial_survival_reinjects_only_missing(self):
        marker_a = _skill_pruned_marker("alpha")
        out = _reinject_pruned_skill_markers("body\n" + marker_a, ["alpha", "beta"])
        assert out.count(_skill_pruned_marker("alpha")) == 1
        assert out.count(_skill_pruned_marker("beta")) == 1

    def test_reinjected_summary_still_classifies_standalone(self):
        body = _reinject_pruned_skill_markers("## Goal\nwork\n", ["pdf"])
        full = SUMMARY_PREFIX + "\n\n" + body
        assert ContextCompressor.classify_summary_content(full) == "standalone"

class TestProtectedSkillPrune:
    """Phase-1 prune must not demote a just-loaded skill (#32106)."""

    def _filler(self, n, start=0):
        out = []
        for i in range(n):
            role = "user" if (start + i) % 2 == 0 else "assistant"
            out.append({"role": role, "content": f"filler {start + i} " + "y" * 400})
        return out

    def test_recently_loaded_skill_survives_prune(self):
        c = _make_compressor()
        # skill loaded within the last 10 messages, but OUTSIDE the
        # protected tail count — without the guard it would be demoted.
        msgs = (
            self._filler(10)
            + _skill_view_pair("call_s", "fresh-skill")
            + self._filler(6, start=10)
        )
        result, _ = c._prune_old_tool_results(msgs, protect_tail_count=4)
        skill_row = result[11]
        assert skill_row["content"].startswith("# fresh-skill instructions")
        assert SKILL_PRUNED_MARKER_PREFIX not in skill_row["content"]

    @pytest.mark.parametrize("role", ["user", "assistant", "tool"])
    def test_reloaded_skill_survives_the_next_compaction_only_when_it_fits(self, role):
        c = _make_compressor(tail_mode="lean")
        handoff = {"role": role, "content": SUMMARY_PREFIX + "\n" + _skill_pruned_marker("guide")}
        original = [handoff] + _guide_reload("reload")
        # Older than the six recent tool rounds. The call still belongs to the retained tail.
        for i in range(7):
            original.extend([{"role": "assistant", "content": "checking"},
                             {"role": "tool", "tool_call_id": str(i), "content": "checked"}])
        for budget, fits in [(10000, True), (100, False)]:
            c.tail_token_budget = budget
            plan = list(original)
            plan[2] = {**original[2], "content": _summarize_tool_result(
                "skill_view", '{"name":"guide"}', original[2]["content"])}
            rows, _ = c._commit_window(original, plan, 1, 0, 1)
            if fits and role != "tool":
                assert rows[2]["content"] == original[2]["content"]
            else:
                assert _skill_pruned_marker("guide") in rows[2]["content"]

    @pytest.mark.parametrize("later", ["file_path", "truncated", "wrong_name"])
    def test_later_partial_read_does_not_displace_a_complete_reload(self, later):
        c = _make_compressor(tail_mode="lean")
        c.tail_token_budget = 10000
        handoff = {"role": "user", "content": SUMMARY_PREFIX + "\n" + _skill_pruned_marker("guide")}
        extra = _guide_reload("later", 2000)
        result = json.loads(extra[1]["content"])
        if later == "file_path":
            extra[0]["tool_calls"][0]["function"]["arguments"] = json.dumps({
                "name": "guide", "file_path": "references/api.md",
            })
        elif later == "truncated":
            result["truncated"] = True
        else:
            result["name"] = "other"
        extra[1]["content"] = json.dumps(result)
        original = [handoff] + _guide_reload("main") + extra
        for i in range(7):
            original.extend([{"role": "assistant", "content": "checking"},
                             {"role": "tool", "tool_call_id": str(i), "content": "checked"}])
        rows, _ = c._commit_window(original, list(original), 0, 0, 1)
        assert rows[2]["content"] == original[2]["content"]
        assert rows[4]["content"] != original[4]["content"]

    def test_reload_budget_includes_a_handoff_inside_the_retained_tail(self):
        c = _make_compressor(tail_mode="lean")
        handoff = {"role": "user", "content": SUMMARY_PREFIX + "\n" + _skill_pruned_marker("guide")}
        original = [{"role": "user", "content": "before"}, handoff] + _guide_reload("reload")
        price = c._tail_row_pricer(original)
        c.tail_token_budget = price(2) + price(3)  # Only the tool pair fits by itself.
        plan = list(original)
        plan[3] = {**original[3], "content": _summarize_tool_result(
            "skill_view", '{"name":"guide"}', original[3]["content"])}
        rows, _ = c._commit_window(original, plan, 1, 0, 1)
        assert _skill_pruned_marker("guide") in rows[3]["content"]

    def test_lean_tail_keeps_only_the_latest_successful_reload(self):
        c = _make_compressor(tail_mode="lean")
        c.tail_token_budget = 10000
        handoff = {"role": "user", "content": SUMMARY_PREFIX + "\n" + _skill_pruned_marker("guide")}
        original = [handoff] + _guide_reload("first", 2000) + _guide_reload("last", 3000)
        original.extend(_skill_view_pair("unmarked", "other"))
        original.extend(_skill_view_pair("failed", "guide"))
        original[-1]["content"] = json.dumps({"success": False, "error": "unavailable"})
        for i in range(7):
            original.extend([{"role": "assistant", "content": "checking"},
                             {"role": "tool", "tool_call_id": str(i), "content": "checked"}])
        rows, _ = c._commit_window(original, list(original), 0, 0, 1)
        assert _skill_pruned_marker("guide") in rows[2]["content"]
        assert rows[4]["content"] == original[4]["content"]
        assert _skill_pruned_marker("other") in rows[6]["content"]
        assert rows[8] == original[8]

    def test_pressure_demotion_overrides_skill_protection(self):
        """Pass-4 must still demote protected skill bodies (#61932 guard)."""
        c = _make_compressor()
        msgs = (
            self._filler(2)
            + _skill_view_pair("call_s", "fresh-skill", size=60000)
            + [{"role": "user", "content": "active ask"}]
        )
        # Tiny token budget → protected region exceeds the soft ceiling and
        # the pressure pass must reclaim the skill body despite protection.
        result, pruned = c._prune_old_tool_results(
            msgs, protect_tail_count=4, protect_tail_tokens=100
        )
        skill_row = result[3]
        assert pruned >= 1
        assert _skill_pruned_marker("fresh-skill") in skill_row["content"]

class TestMarkerSurvivesRealCompress:
    """P2 layer: markers survive a real compress() with a mocked aux LLM."""

    def _mock_response(self, text):
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = text
        return response

    def _messages_with_pruned_skill_in_middle(self):
        """Transcript whose compressed middle carries a prune marker row."""
        pruned_row_content = (
            "[skill_view] name=pdf (48,201 chars) " + _skill_pruned_marker("pdf")
        )
        msgs = [
            {"role": "system", "content": "System prompt"},
            {"role": "user", "content": "Build the PDF report"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_pdf",
                    "type": "function",
                    "function": {
                        "name": "skill_view",
                        "arguments": '{"name":"pdf"}',
                    },
                }],
            },
            {"role": "tool", "tool_call_id": "call_pdf", "content": pruned_row_content},
            {"role": "assistant", "content": "Loaded the skill, working."},
            {"role": "user", "content": "continue"},
            {"role": "assistant", "content": "more work " + "z" * 500},
            {"role": "user", "content": "latest ask"},
            {"role": "assistant", "content": "ack"},
        ]
        return msgs

    def _summary_text_of(self, result):
        for msg in result:
            if ContextCompressor.classify_summary_content(msg.get("content")):
                return msg["content"]
        raise AssertionError(f"no summary message found in {result!r}")

    def test_marker_reinjected_when_summarizer_drops_it(self):
        c = _make_compressor(protect_first_n=1, protect_last_n=2)
        msgs = self._messages_with_pruned_skill_in_middle()
        drop_response = self._mock_response(
            "## Goal\nBuild the PDF report.\n\n## Completed Actions\n"
            "1. Loaded some skills and worked on the report."
        )
        with (
            patch.object(c, "_find_tail_cut_by_tokens", return_value=9),
            patch(
                "agent.context_compressor.call_llm", return_value=drop_response
            ) as mock_call,
        ):
            result = c.compress(msgs, force=True)
        assert mock_call.called
        summary_text = self._summary_text_of(result)
        assert _skill_pruned_marker("pdf") in summary_text
        # Stored iterative-update state carries the marker too.
        assert _skill_pruned_marker("pdf") in c._previous_summary

    def test_marker_survives_iterative_recompression(self):
        """Markers in a rehydrated handoff summary survive iterative rewrites.

        On re-compression the previous handoff (carrying the marker) is
        rehydrated into ``_previous_summary``; even when the summarizer's
        iterative update drops the marker, re-injection restores it.
        """
        c = _make_compressor(protect_first_n=1, protect_last_n=2)
        prior_handoff = (
            SUMMARY_PREFIX
            + "\n\n## Goal\nOld work.\n\n## Pruned Skills\n"
            + _skill_pruned_marker("pdf")
        )
        msgs = [
            {"role": "system", "content": "System prompt"},
            {"role": "user", "content": prior_handoff},
        ] + [
            {"role": "assistant" if i % 2 == 0 else "user", "content": f"turn {i} " + "q" * 300}
            for i in range(8)
        ]
        drop_response = self._mock_response("## Goal\nNext task in flight.")
        with (
            patch.object(c, "_find_tail_cut_by_tokens", return_value=8),
            patch("agent.context_compressor.call_llm", return_value=drop_response),
        ):
            result = c.compress(msgs, force=True)
        summary_text = self._summary_text_of(result)
        assert _skill_pruned_marker("pdf") in summary_text

    def test_slash_invoked_skill_is_marked_and_quoted_as_typed(self):
        """A /skill turn carries its body inline: compaction lists the skill for reload and quotes only what
        the user typed, never the skill body as "the user's actual words"."""
        from agent.skill_commands import _build_skill_message
        note = ('[IMPORTANT: The user has invoked the "probe-inv" skill, indicating they want '
                "you to follow its instructions. The full skill content is loaded below.]")
        body = "RULE: include INV-HERON.\n" + "skill body prose. " * 600
        invocation = _build_skill_message({"name": "probe-inv", "content": body}, Path("/skills/probe-inv"), note,
                                          user_instruction="remember PLUM-77")
        # A gateway auto-load turn whose skill lists supporting files: the request follows those blocks.
        auto = _build_skill_message(
            {"name": "gw-skill", "content": "gateway skill body", "linked_files": {"references": ["references/gw.md"]},
             "setup_needed": True, "setup_note": "First setup step.\nSecond setup step."},
            Path("/skills/gw-skill"),
            '[IMPORTANT: The "gw-skill" skill is auto-loaded. Follow its instructions for this session.]',
        ) + "\n\nhello from the gateway"
        c = _make_compressor(protect_first_n=1, protect_last_n=2, tail_mode="lean")
        msgs = [
            {"role": "system", "content": "System prompt"},
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": auto},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": invocation},
            {"role": "assistant", "content": "INV-HERON noted. " + "w" * 400},
            {"role": "user", "content": "continue " + "c" * 400},
            {"role": "assistant", "content": "more work " + "z" * 500},
            {"role": "user", "content": "latest ask"},
            {"role": "assistant", "content": "ack"},
        ]
        with (
            patch.object(c, "_find_tail_cut_by_tokens", return_value=9),
            patch("agent.context_compressor.call_llm", return_value=self._mock_response("## Goal\nWork.")),
        ):
            result = c.compress(msgs, force=True)
        summary_text = self._summary_text_of(result)
        assert _skill_pruned_marker("probe-inv") in summary_text
        assert "/probe-inv remember PLUM-77" in summary_text
        assert "skill body prose" not in summary_text
        assert "scripts/foo.js" not in summary_text  # the scaffold footer's example path is not session work
        assert _skill_pruned_marker("gw-skill") in summary_text
        assert "> hello from the gateway" in summary_text and "references/gw.md" not in summary_text


class TestReinjectionBoundsAndRedaction:
        # The cap is applied at the collection sites in _generate_summary /
        # _build_static_fallback_summary; the helper itself is mechanical.

    def test_reinjection_block_is_redacted(self, monkeypatch):
        import agent.redact as redact_mod

        # force=True redaction must win even when redaction is disabled.
        monkeypatch.setattr(redact_mod, "_REDACT_ENABLED", False, raising=False)
        secret = "ghp_" + "a1B2" * 6
        out = _reinject_pruned_skill_markers("body", [f"x {secret}"])
        assert secret not in out
