"""A tool id over 64 characters must not reach a chat-completions wire.

Measured: a backend in one model group minted a 66-character id (``dv_`` + base64); the next turn of
the same session was served by a Responses-backed backend that answered HTTP 400
(``input[1].call_id`` length must be <= 64) and the turn fell onto the fallback chain. Another backend
mints 107-character ids. The wire copy must cap both halves of the pair to the same id and leave
stored history alone.
"""

from __future__ import annotations

import copy

from agent.message_sanitization import uniquify_tool_call_ids
from agent.transports.chat_completions import ChatCompletionsTransport, _capped_tool_id

_LONG_66 = "dv_" + "Z" * 63
_LONG_107 = "call-" + "a" * 36 + "-composer_call_" + "b" * 8 + "__fc_" + "c" * 36 + "_0"
_SHORT = "call_04c3699a572b"


def _call(tool_id, **extra):
    return {"id": tool_id, "type": "function", "function": {"name": "execute_code", "arguments": "{}"}, **extra}


def _wire(messages, **kwargs):
    return ChatCompletionsTransport().convert_messages(messages, model="group/any", **kwargs)


def test_fixture_ids_have_the_measured_lengths():
    assert (len(_LONG_66), len(_LONG_107)) == (66, 107)


def test_long_ids_are_capped_on_both_halves_and_history_is_untouched():
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [_call(_LONG_66), _call(_LONG_107), _call(_SHORT)]},
        {"role": "tool", "tool_call_id": _LONG_66, "content": "a"},
        {"role": "tool", "tool_call_id": _LONG_107, "content": "b"},
        {"role": "tool", "tool_call_id": _SHORT, "content": "c"},
    ]
    stored = copy.deepcopy(messages)

    wire = _wire(messages)

    call_ids = [tc["id"] for tc in wire[1]["tool_calls"]]
    result_ids = [m["tool_call_id"] for m in wire[2:]]
    assert call_ids == result_ids
    assert all(len(tool_id) <= 64 for tool_id in call_ids)
    assert len(set(call_ids)) == 3
    assert call_ids[2] == _SHORT
    assert messages == stored


def test_ids_within_the_cap_leave_the_list_unchanged():
    exactly_64 = "c" * 64
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [_call(exactly_64), _call(_SHORT)]},
        {"role": "tool", "tool_call_id": exactly_64, "content": "a"},
        {"role": "tool", "tool_call_id": _SHORT, "content": "b"},
    ]

    assert _wire(messages) is messages


def test_cap_is_stable_across_requests():
    assert _capped_tool_id(_LONG_66) == _capped_tool_id(_LONG_66)
    assert _capped_tool_id(_LONG_66) != _capped_tool_id(_LONG_66 + "x")
    assert _capped_tool_id(_SHORT) == _SHORT


def test_composite_id_pairs_on_the_call_half():
    # Stored bridge ids are ``call|item``; the result carries only the call half.
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            _call(f"{_LONG_66}|fc_{'d' * 40}", call_id=_LONG_66),
            _call(f"call_abc|fc_{'e' * 70}", call_id="call_abc"),
        ]},
        {"role": "tool", "tool_call_id": _LONG_66, "content": "a"},
        {"role": "tool", "tool_call_id": "call_abc", "content": "b"},
    ]

    wire = _wire(messages)

    assert [tc["id"] for tc in wire[0]["tool_calls"]] == [m["tool_call_id"] for m in wire[1:]]
    assert wire[0]["tool_calls"][1]["id"] == "call_abc"
    assert len(wire[0]["tool_calls"][0]["id"]) <= 64


def test_mistral_route_keeps_its_own_nine_character_ids():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [_call(_LONG_66)]},
        {"role": "tool", "tool_call_id": _LONG_66, "content": "a"},
    ]

    wire = _wire(messages, provider="mistral")

    assert len(wire[0]["tool_calls"][0]["id"]) == 9
    assert wire[0]["tool_calls"][0]["id"] == wire[1]["tool_call_id"]


def test_uniquify_never_pushes_a_fitting_id_over_the_cap():
    reused = "c" * 63
    calls = [_call(reused), _call(reused), _call(reused)]

    uniquify_tool_call_ids(calls)

    ids = [tc["id"] for tc in calls]
    assert ids[0] == reused
    assert len(set(ids)) == 3
    assert all(len(tool_id) <= 64 for tool_id in ids)


def test_uniquify_keeps_the_readable_suffix_when_it_fits():
    calls = [_call("call_0"), _call("call_0")]

    uniquify_tool_call_ids(calls)

    assert [tc["id"] for tc in calls] == ["call_0", "call_0_d2"]
