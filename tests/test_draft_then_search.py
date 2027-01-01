"""L5 draft_then_search: the query taken from the draft, the ranking, and a run with a fake model."""
import json
from pathlib import Path

import pytest

from context_bench.levels import LEVELS
from context_bench.levels.l5_function_rag import QUERY_CHARS, draft_queries
from context_bench.llm import ChatResult
from context_bench.prompt import render
from context_bench.types import RunConfig
from context_bench.workspace import load_workspace
from test_summaries import _experiment

ROOT = Path(__file__).resolve().parents[1]
WS = load_workspace(ROOT / "fixtures" / "repo_S")
TARGET = "shopkit/catalog/models.py"
HELPER = "shopkit.utils.text.slug_for_title"
NEW = "    def url_slug(self):\n        return slug_for_title(self.title)\n"


def _reply(added=NEW):
    return f'<file path="{TARGET}">\n{WS.files[TARGET].rstrip()}\n\n{added}</file>'


def test_query_is_only_what_the_draft_adds():
    assert draft_queries(_reply(), WS.files, TARGET) == [NEW.rstrip()]          # not the unchanged target
    assert draft_queries('<file path="new.py">\nx = 1\n\ny = 2\n</file>', WS.files, TARGET) == ["x = 1\ny = 2"]
    assert draft_queries(_reply().replace("</file>", ""), WS.files, TARGET) == [NEW.rstrip()]   # tag missing
    assert draft_queries(_reply().replace(TARGET, "./" + TARGET), WS.files, TARGET) == [NEW.rstrip()]
    fenced = "Code:\n```python\na = 1\n```\nUsage:\n```python\nb = 2\n```\n```json\n{}\n```\n"
    assert draft_queries(fenced, WS.files, TARGET) == ["a = 1\nb = 2"]          # every code block, no JSON
    assert draft_queries(_reply(""), WS.files, TARGET) == []                    # nothing changed
    assert draft_queries("I would need to see more files.", WS.files, TARGET) == []


def test_long_draft_is_split_not_cut():
    lines = [f"value_{i} = {i}" for i in range(2000)]
    qs = draft_queries('<file path="new.py">\n' + "\n".join(lines) + "\n</file>", WS.files, TARGET)
    assert len(qs) > 1 and all(len(q) <= QUERY_CHARS for q in qs)
    assert "".join(qs).splitlines() == lines


def _tasks():
    from context_bench.tasks import load_tasks
    return load_tasks(ROOT / "tasks")


def test_level_searches_with_the_draft_and_falls_back():
    task, seen = _tasks()["reuse-002"], {}

    def drafter(t, l1):
        seen["l1"] = l1.text
        return _reply(), 100, 40, 2.0, "stop"
    ctx = LEVELS["L5"](task, WS, query_mode="draft_then_search", drafter=drafter)
    assert seen["l1"] == LEVELS["L1"](task, WS).text                            # the draft sees L1's context
    assert ctx.retrieved[0] == HELPER and ctx.queries == [NEW.rstrip()] and ctx.note is None
    assert (ctx.extra_tokens_in, ctx.extra_tokens_out, ctx.extra_latency_s) == (100, 40, 2.0)
    assert ctx.transcript[0]["step"] == "draft" and "def url_slug" not in ctx.text   # draft not shown again
    # another draft, another ranking: the query is the draft, not the task
    other = next(c for c in WS.chunks if c.path not in (TARGET, "shopkit/utils/text.py"))
    alt = LEVELS["L5"](task, WS, query_mode="draft_then_search",
                       drafter=lambda *a: (_reply(other.source + "\n"), 1, 1, 0.1, "stop"))
    assert alt.retrieved[0] == other.qualname
    bad = LEVELS["L5"](task, WS, query_mode="draft_then_search", drafter=lambda *a: ("No.", 1, 1, 0.1, "length"))
    assert bad.queries == [task.prompt] and "fell back" in bad.note and "output cap" in bad.note
    with pytest.raises(ValueError, match="drafter"):
        LEVELS["L5"](task, WS, query_mode="draft_then_search")


def test_run_drafts_like_l1_and_counts_both_calls(tmp_path):
    class Client:
        def __init__(self):
            self.calls = []
        def server_sampling(self):
            return {}
        def count_prompt_tokens(self, messages):
            return 500
        def chat(self, messages, **kw):
            self.calls.append((messages, kw))
            return ChatResult(content=_reply(), tokens_in=100 * len(self.calls), tokens_out=10, latency_s=1.0,
                              finish_reason="stop")
    client = Client()
    exp = _experiment(tmp_path, client)
    r = exp.run_one(RunConfig(task_id="reuse-002", level="L5", model=exp.default_model, seed=1, retriever="bm25",
                              query_mode="draft_then_search", thinking=False))
    (draft, kw1), (final, kw2) = client.calls
    task = exp.tasks["reuse-002"]
    assert draft == render(task, LEVELS["L1"](task, WS), "base", 1) and kw1 == kw2      # an L1 run's call
    assert draft[0] == final[0] and "Retrieved code from other files" in final[1]["content"]
    assert (r.tokens_in, r.tokens_out, r.latency_s) == (300, 20, 2.0) and r.retrieval_recall == 1.0
    step = json.loads((tmp_path / "runs" / r.run_id / "transcript.jsonl").read_text().splitlines()[0])
    assert step["step"] == "draft" and step["queries"] == [NEW.rstrip()]


def test_windows_and_refused_queries_are_merged_through_the_level():
    """A long draft becomes several queries; one the retriever refuses as too long is halved, not lost."""
    import dataclasses
    from context_bench.retrieval.bm25 import BM25Retriever

    class Picky(BM25Retriever):
        def search(self, query, k):
            if len(query) > 6000:
                raise ValueError("too long")
            return super().search(query, k)
    ws = dataclasses.replace(WS, retrievers={"picky": Picky})
    code = "".join(f"    value_{i} = {i}\n" for i in range(800)) + NEW
    ctx = LEVELS["L5"](_tasks()["reuse-002"], ws, retriever="picky", query_mode="draft_then_search",
                       drafter=lambda *a: (_reply(code), 1, 1, 0.1, "stop"))
    assert len(ctx.queries) > 2 and max(map(len, ctx.queries)) <= 6000 and HELPER in ctx.retrieved
    assert set(ctx.transcript[0]["hits"]) == set(ctx.queries)


def test_clean_mode_makes_the_cache_cold_once_before_the_draft(tmp_path, monkeypatch):
    from test_pieces5_8 import FakeClient
    client = FakeClient(_reply())
    exp = _experiment(tmp_path, client)
    seen = []
    monkeypatch.setattr(exp, "make_cold", lambda *a: seen.append(len(client.calls)) or "reset")
    r = exp.run_one(RunConfig(task_id="reuse-002", level="L5", model=exp.default_model, seed=1, retriever="bm25",
                              query_mode="draft_then_search", thinking=False), cold_start=True)
    assert seen == [0] and len(client.calls) == 2 and r.cold_start is True


@pytest.mark.parametrize("mode, step", [("draft_then_search", "draft"), ("model_queries", "planning"),
                                        ("task_vs_code", None)])
def test_no_fit_keeps_the_side_call(tmp_path, monkeypatch, mode, step):
    """The final prompt doesn't fit: the draft or planning call made before it stays in the run's cost,
    transcript and note. A mode without one records what it did before."""
    class Client:
        def server_sampling(self):
            return {}
        def count_prompt_tokens(self, messages):
            return 10**6
        def chat(self, messages, **kw):
            return ChatResult(content="", tokens_in=100, tokens_out=10, latency_s=1.5, finish_reason="stop")
    exp = _experiment(tmp_path, Client())
    monkeypatch.setattr(exp, "make_cold", lambda *a: "reset")
    r = exp.run_one(RunConfig(task_id="reuse-002", level="L5", model=exp.default_model, seed=1, retriever="bm25",
                              query_mode=mode, thinking=False), cold_start=True)
    transcript = tmp_path / "runs" / r.run_id / "transcript.jsonl"
    assert r.label == "no_fit" and not r.ctx_fits and r.peak_ctx_tokens == 10**6 and "> window" in r.error
    if step is None:
        assert (r.tokens_in, r.tokens_out, r.latency_s, r.cold_start) == (10**6, 0, 0.0, False)
        assert not transcript.exists()
        return
    assert (r.tokens_in, r.tokens_out, r.latency_s) == (10**6 + 100, 10, 1.5)
    assert json.loads(transcript.read_text().splitlines()[0])["step"] == step
    assert "fell back to the task text" in r.error and (r.cold_start, r.cold_method) == (True, "reset")


@pytest.mark.parametrize("reply, query", [
    # prose between two blocks that aren't code is not code
    ('```json\n{"path": "a"}\n```\nI first need to see the files.\n```json\n{"path": "b"}\n```\n', []),
    ('No <file> block yet.\n```bash\nls\n```\nThen this.\n```bash\ncat a.py\n```\n', []),
    # thinking is not the draft, closed or cut off at the output cap
    ("<think>\n```python\nbad = 1\n```\n</think>\n```python\ngood = 2\n```\n", ["good = 2"]),
    ("<think>\n```python\nbad = 1\n```\nso", []),
    # every code block counts, labelled or not
    ("```\na = 1\n```\ntext\n```\nb = 2\n```\n", ["a = 1\nb = 2"]),
    ("```python\na = 1\n```\ntext\n```\nb = 2\n```\n```json\n{}\n```\n", ["a = 1\nb = 2"]),
    ("```file path=x.py\na = 1\n```\n```SQL\nselect 1\n```\n", ["a = 1\nselect 1"]),
    # indented blocks (in a list) and CRLF line ends
    ("1. x\n   ```python\n   a = 1\n   ```\n", ["   a = 1"]),
    ("```python\r\na = 1\r\n```\r\ntext\r\n```json\r\n{}\r\n```\r\n", ["a = 1"]),
])
def test_query_from_fenced_drafts(reply, query):
    assert draft_queries(reply, WS.files, "new.py") == query
    ctx = LEVELS["L5"](_tasks()["reuse-002"], WS, query_mode="draft_then_search",
                       drafter=lambda *a: (reply, 1, 1, 0.1, "stop"))
    assert ("fell back" in (ctx.note or "")) == (not query)             # the note says so exactly when it does
