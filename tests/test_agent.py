import json

from blastradius.agent.investigate import FINISH, NEED_IMPACT, check_citations, files_to_change, loop
import httpx
import pytest

from blastradius.agent.llm import BadToolCall, CohereChat, ModelError, Reply, ToolCall
from blastradius.agent.tools import run_tool


class FakeModel:
    """Replays scripted replies: a list of tool calls, or a final text."""

    def __init__(self, script):
        self.script, self.calls, self.seen_tools = list(script), 0, []

    def chat(self, messages, tools):
        self.calls += 1
        self.seen_tools.append(bool(tools))
        step = self.script.pop(0)
        if isinstance(step, str):
            return Reply(step, [], {"role": "assistant", "content": step})
        calls = [ToolCall(f"c{self.calls}-{i}", n, json.dumps(a)) for i, (n, a) in enumerate(step)]
        return Reply("", calls, {"role": "assistant", "tool_calls": [c.id for c in calls]})

    def tool_result(self, call, content):
        return {"role": "tool", "tool_call_id": call.id, "content": content}


def test_loop_runs_tools_then_returns_report():
    model = FakeModel([[("impact", {"target": "x"})], "report"])
    messages = [{"role": "user", "content": "q"}]
    report, used, evidence = loop(model, messages, 5, None, lambda n, a: f"result of {n}")
    assert (report, evidence, len(used)) == ("report", "result of impact", 1)
    assert messages[-1] == {"role": "tool", "tool_call_id": "c1-0", "content": "result of impact"}


def test_loop_stops_at_max_steps_and_asks_for_report_without_tools():
    model = FakeModel([[("search", {"query": "a"})], [("search", {"query": "b"})], "final"])
    messages = []
    assert loop(model, messages, 2, None, lambda n, a: "r")[0] == "final"
    assert model.seen_tools == [True, True, False]
    assert messages[-1]["content"] == FINISH


def test_report_without_impact_is_sent_back_once():
    model = FakeModel(["too early", "still no impact"])
    messages = []
    assert loop(model, messages, 5, None, lambda n, a: "r")[0] == "still no impact"
    assert messages[-1]["content"] == NEED_IMPACT


def test_repeated_call_is_not_run_again():
    ran = []
    model = FakeModel([[("impact", {"target": "a"})], [("impact", {"target": "a"})], "final"])
    loop(model, [], 5, None, lambda n, a: ran.append(n) or "r")
    assert ran == ["impact"]


def test_bad_tool_calls_return_errors():
    for name, args in [("rm", "{}"), ("search", "{oops"), ("search", "[]"), ("search", "{}"),
                       ("get_pr", '{"repo": "a/b", "number": 1, "force": true}')]:
        assert "error" in json.loads(run_tool(name, args))


def test_check_citations():
    lines = {"src/a.py": 50, "src/b.py": 10}
    evidence = '{"path": "src/a.py"} PR 123'
    assert check_citations("See src/a.py:10-20 and PR #123.", evidence, lines) == []
    assert check_citations("a.py:L10-L20", evidence, lines) == []  # unambiguous short path
    bad = check_citations("src/a.py:99, src/b.py:3, src/zzz.py:1, issue #77", evidence, lines)
    assert len(bad) == 4


def test_files_to_change_section():
    report = "## Root cause\nsrc/x.py:3\n## Files to change\n1. `src/a.py` - why\n2. src/b.py:10\n## Tests to run\ntests/t.py\n"
    assert files_to_change(report) == ["src/a.py", "src/b.py"]
    assert files_to_change("## Summary\nsrc/a.py") == []


def _responses(monkeypatch, *responses):
    sent, queue = [], list(responses)

    def post(url, json, **kw):
        sent.append(json)
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)
    monkeypatch.setattr(httpx, "post", post)
    return sent


HALLUCINATED = (422, {"message": "all generated tool calls were hallucinated."})
OK = (200, {"message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}})


@pytest.mark.parametrize("bad", [HALLUCINATED, (422, {"message": "No valid response generated."})])
def test_invalid_tool_call_is_retried_with_strict_tools(monkeypatch, bad):
    sent = _responses(monkeypatch, bad, OK)
    model = CohereChat("k")
    assert model.chat([], [{"type": "function"}]).text == "hi"
    assert "strict_tools" not in sent[0] and sent[1]["strict_tools"] and model.calls == 2


def test_persistent_bad_tool_calls_and_quota_errors(monkeypatch):
    _responses(monkeypatch, HALLUCINATED, HALLUCINATED, HALLUCINATED)
    with pytest.raises(BadToolCall):
        CohereChat("k").chat([], [{"type": "function"}])
    sent = _responses(monkeypatch, (429, {"message": "limited to 1000 API calls / month"}))
    with pytest.raises(ModelError):
        CohereChat("k").chat([], [])
    assert len(sent) == 1  # waiting won't restore a monthly quota


def test_loop_concludes_after_bad_tool_calls():
    class Broken(FakeModel):
        def chat(self, messages, tools):
            if tools:
                raise BadToolCall("x")
            return super().chat(messages, tools)
    assert loop(Broken(["final"]), [], 5, None, lambda n, a: "r")[0] == "final"


def test_final_report_falls_back_to_plain_evidence():
    class StuckOnTools(FakeModel):
        def chat(self, messages, tools):
            if not tools and any(m["role"] == "tool" for m in messages):
                raise BadToolCall("x")
            self.last = messages
            return super().chat(messages, tools)
    model = StuckOnTools([[("impact", {"target": "a"})], "final"])
    start = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    assert loop(model, start, 1, None, lambda n, a: "RESULT")[0] == "final"
    assert [m["role"] for m in model.last] == ["system", "user", "user"]
    assert "RESULT" in model.last[-1]["content"]


def test_hallucinated_call_without_tools_is_not_retried(monkeypatch):
    sent = _responses(monkeypatch, HALLUCINATED)
    with pytest.raises(BadToolCall):
        CohereChat("k").chat([], [])
    assert len(sent) == 1
