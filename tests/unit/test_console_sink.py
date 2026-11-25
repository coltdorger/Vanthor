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
