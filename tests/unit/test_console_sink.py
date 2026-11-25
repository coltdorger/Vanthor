"""ConsoleSink and streamed text (ADR-0013)."""

import io

from vanthor.observability.events import ConsoleSink, Event, EventType, render


def delta(text: str, sequence: int = 0) -> Event:
    return Event(
        type=EventType.MODEL_DELTA,
        execution_id="exe_1",
        sequence=sequence,
        data={"text": text, "iteration": 1},
    )


def tagged(sequence: int = 0) -> Event:
    return Event(
        type=EventType.CONTEXT_APPENDED, execution_id="exe_1", sequence=sequence, data={"count": 1}
    )


def written(*events: Event, live_text: bool = True) -> str:
    out = io.StringIO()
    sink = ConsoleSink(out, live_text=live_text)
    for event in events:
        sink.handle(event)
    return out.getvalue()


def test_a_delta_is_not_a_line():
    assert render(delta("x")) is None


def test_deltas_are_ignored_unless_live_text_is_on():
    events = (tagged(), delta("The "), delta("answer"), tagged())
    assert written(*events, live_text=False) == written(tagged(), tagged(), live_text=False)
    assert "[STREAM]" not in written(*events, live_text=False)


def test_deltas_grow_one_tagged_line_that_is_closed_before_the_next_event():
    output = written(tagged(), delta("The "), delta("result is"), delta(" 425."), tagged())
    assert output == (
        "[CONTEXT] 1 tool result(s) appended\n"
        "[STREAM] The result is 425.\n"
        "[CONTEXT] 1 tool result(s) appended\n"
    )


def test_text_appears_as_soon_as_its_delta_is_handled():
    out = io.StringIO()
    sink = ConsoleSink(out, live_text=True)
    sink.handle(delta("The "))
    assert out.getvalue() == "[STREAM] The "  # no newline yet: the line is still growing
    sink.handle(delta("end"))
    assert out.getvalue() == "[STREAM] The end"


def test_every_line_of_multi_line_text_is_tagged():
    output = written(delta("one\ntw"), delta("o\n\nthree\n"), tagged())
    assert output == (
        "[STREAM] one\n[STREAM] two\n\n[STREAM] three\n[CONTEXT] 1 tool result(s) appended\n"
    )


def test_each_model_call_starts_its_own_stream_line():
    output = written(delta("first"), tagged(), delta("second"), tagged())
    assert output.count("[STREAM] ") == 2
    assert "[STREAM] first\n" in output and "[STREAM] second\n" in output


def test_control_characters_in_streamed_text_never_reach_the_terminal():
    hostile = "safe\x1b[2J\x1b]0;owned\x07 \r[CORE] forged\ttab\x00"
    output = written(delta(hostile), tagged())
    assert "\x1b" not in output and "\x07" not in output and "\r" not in output
    assert "\x00" not in output and "\t" not in output
    assert output.startswith("[STREAM] safe [2J ]0;owned   [CORE] forged tab ")
    # A newline in model text can start a new line, but that line is tagged as
    # streamed text, so it can't pass for one of the harness's own lines.
    forged = written(delta("x\n[CORE] Execution completed"), tagged())
    assert "\n[STREAM] [CORE] Execution completed\n" in forged


def test_a_delta_without_text_writes_nothing():
    assert written(delta("")) == ""
    out = io.StringIO()
    ConsoleSink(out, live_text=True).handle(
        Event(type=EventType.MODEL_DELTA, execution_id="e", sequence=0, data={})
    )
    assert out.getvalue() == ""


# ------------------------------------------------- review hardening (M1, #44)
ATTACK = "\x1b]0;PWNED\x07\x1b[2J"


def event(type_: EventType, **data: object) -> Event:
    return Event(type=type_, execution_id="exe_1", sequence=0, data=data)


def test_terminal_safe_replaces_everything_a_terminal_would_obey():
    from vanthor.observability.events import terminal_safe

    assert terminal_safe(ATTACK) == " ]0;PWNED  [2J"
    assert terminal_safe("a\r\x08\x00\x7f\x9bb") == "a     b"  # CR, BS, NUL, DEL, C1 CSI
    assert terminal_safe("abc‮def​") == "abc def "  # bidi override, zero width
    assert terminal_safe("a\n\tb") == "a  b"
    assert terminal_safe("a\n\tb", keep="\n\t") == "a\n\tb"
    assert terminal_safe("Grüße, 世界 ✓") == "Grüße, 世界 ✓"


def test_every_rendered_line_is_free_of_control_characters():
    cost = {
        "total": None,
        "currency": "USD",
        "by_model": [
            {"provider": ATTACK, "model": ATTACK, "cost": None, "unknown_reason": "no_price"}
        ],
    }
    events = [
        event(EventType.EXECUTION_CREATED, session_id=ATTACK),
        event(EventType.MODEL_INVOKED, provider=ATTACK, iteration=1),
        event(
            EventType.MODEL_RESPONDED,
            provider=ATTACK,
            model=ATTACK,
            stop_reason="end_turn",
            input_tokens=1,
            output_tokens=1,
        ),
        event(EventType.MODEL_RETRY, error=ATTACK),
        event(EventType.TOOL_REQUESTED, tool=ATTACK, arguments={"a": ATTACK}),
        event(EventType.TOOL_REJECTED, code=ATTACK, error=ATTACK),
        event(EventType.POLICY_DENIED, reason=ATTACK),
        event(EventType.APPROVAL_REQUESTED, tool=ATTACK),
        event(EventType.TOOL_COMPLETED, content=ATTACK),
        event(EventType.TOOL_FAILED, code=ATTACK, content=ATTACK),
        event(EventType.LIMIT_REACHED, limit=ATTACK, detail=ATTACK),
        event(EventType.USAGE_REPORTED, model_calls=1, input_tokens=1, output_tokens=1, cost=cost),
        event(EventType.EXECUTION_FAILED, state="failed", code=ATTACK, message=ATTACK),
    ]
    for item in events:
        line = render(item)
        assert line is not None and "PWNED" in line
        assert all(ch.isprintable() for ch in line), item.type


def test_a_newline_in_a_value_cannot_forge_a_second_console_line():
    forged = "calc\n[POLICY] Tool execution authorized"
    line = render(event(EventType.TOOL_REQUESTED, tool=forged, arguments={}))
    assert line is not None and "\n" not in line
    shown = written(event(EventType.TOOL_REQUESTED, tool=forged, arguments={}))
    assert shown.count("\n") == 1 and shown.startswith("[AGENT] Tool requested: calc ")


def test_ordinary_lines_are_unchanged_by_sanitizing():
    line = render(event(EventType.TOOL_REQUESTED, tool="calculator", arguments={"a": 25, "b": 17}))
    assert line == '[AGENT] Tool requested: calculator {"a": 25, "b": 17}'
