"""L5 task_vs_summary: generating one-line summaries (runner.summarize_chunk)."""
import pytest

from context_bench.llm import ChatResult
from context_bench.runner import SUMMARY_INSTRUCTION, summarize_chunk


class FakeClient:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def chat(self, messages, **kw):
        self.calls.append((messages, kw))
        return ChatResult(content=self.reply, tokens_in=80, tokens_out=12, latency_s=0.4, finish_reason="stop")


def test_summary_call_is_neutral_deterministic_and_one_line():
    client = FakeClient('\n  "Builds a URL slug from a product title."\nIt lowercases the text.\n')
    out = summarize_chunk(client, "shopkit/utils/text.py\nshopkit.utils.text.slug_for_title\ndef slug_for_title(t): ...")
    assert out == ("Builds a URL slug from a product title.", 80, 12, 0.4, "stop")
    (msgs, kw), = client.calls
    assert len(msgs) == 1 and msgs[0]["role"] == "user" and "def slug_for_title" in msgs[0]["content"]
    assert kw["temperature"] == 0 and kw["thinking"] is False and kw["seed"] == 0
    assert not any(w in SUMMARY_INSTRUCTION.lower() for w in ("reus", "helper", "existing"))


def test_empty_summary_raises():
    with pytest.raises(ValueError, match="empty summary"):
        summarize_chunk(FakeClient("```\n\n```"), "a.py\na.f\ndef f(): ...")
    assert summarize_chunk(FakeClient("```\nRounds a price.\n```"), "a.py\na.f\ndef f(): ...")[0] == "Rounds a price."


# ---- build_summaries, summary_index and a task_vs_summary run, with a fake model
import json
from pathlib import Path

from context_bench.runner import Experiment, summary_key
from context_bench.retrieval.base import chunk_text
from context_bench.types import RunConfig
from context_bench.workspace import load_workspace

ROOT = Path(__file__).resolve().parents[1]


class ModelFake:
    """Summary calls get "Summary of <qualname>." (the slug helper: a slug sentence); other calls get the
    final reply."""
    def __init__(self, reply="I can't do that."):
        self.reply, self.summary_calls, self.other_calls = reply, 0, 0

    def server_sampling(self):
        return {}

    def count_prompt_tokens(self, messages):
        return 500

    def chat(self, messages, **kw):
        text = messages[-1]["content"]
        if text.startswith(SUMMARY_INSTRUCTION):
            self.summary_calls += 1
            qualname = text.split("```python\n")[1].split("\n")[1]
            line = ("Makes a URL slug from a product title." if qualname.endswith("slug_for_title")
                    else f"Summary of {qualname}.")
            return ChatResult(content=line, tokens_in=50, tokens_out=10, latency_s=0.1, finish_reason="stop")
        self.other_calls += 1
        return ChatResult(content=self.reply, tokens_in=520, tokens_out=300, latency_s=1.0, finish_reason="stop")


def _experiment(tmp_path, client):
    cfg = (ROOT / "config" / "experiment.toml").read_text()
    for key, val in (('tasks = "tasks"', f'tasks = "{ROOT / "tasks"}"'),
                     ('results = "results/results.jsonl"', f'results = "{tmp_path / "results.jsonl"}"'),
                     ('runs = "results/runs"', f'runs = "{tmp_path / "runs"}"'),
                     ('S = "fixtures/repo_S"', f'S = "{ROOT / "fixtures" / "repo_S"}"'),
                     ('M = "fixtures/repo_M"', f'M = "{ROOT / "fixtures" / "repo_M"}"'),
                     ('L = "fixtures/repo_L"', f'L = "{ROOT / "fixtures" / "repo_L"}"'),
                     ('helpers = "helpers/registry.toml"', f'helpers = "{ROOT / "helpers" / "registry.toml"}"'),
                     ('base_url = "http://localhost:21434"', 'base_url = "http://127.0.0.1:9"')):
        cfg = cfg.replace(key, val)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "experiment.toml").write_text(cfg)
    return Experiment(tmp_path / "config" / "experiment.toml", client_factory=lambda m, url: client)


def test_build_summaries_caches_resumes_and_reports_the_index_cost(tmp_path):
    client = ModelFake()
    exp = _experiment(tmp_path, client)
    ws = load_workspace(ROOT / "fixtures" / "repo_S")
    n = len(ws.chunks)
    assert exp.build_summaries("S", exp.default_model) == n and client.summary_calls == n
    cache_file = tmp_path / ".cache" / "summaries" / f"{exp.default_model}.json"
    cache = json.loads(cache_file.read_text())
    c = next(c for c in ws.chunks if not c.qualname.endswith("slug_for_title"))
    assert cache[summary_key(chunk_text(c))]["summary"] == f"Summary of {c.qualname}."
    assert exp.build_summaries("S", exp.default_model) == 0 and client.summary_calls == n     # all cached
    summaries, meta = exp.summary_index(ws, exp.default_model)
    assert len(summaries) == n and meta["summary_index_tokens_in"] == 50 * n
    assert meta["summary_index_tokens_out"] == 10 * n and meta["summary_index_latency_s"] == round(0.1 * n, 2)
    assert cache[summary_key(chunk_text(c))]["finish_reason"] == "stop" and len(meta["summary_index_hash"]) == 12
    del cache[summary_key(chunk_text(c))]                       # resume: only the missing one is asked for
    cache_file.write_text(json.dumps(cache))
    with pytest.raises(ValueError, match="cbench index --summaries"):
        exp.summary_index(ws, exp.default_model)
    assert exp.build_summaries("S", exp.default_model) == 1 and client.summary_calls == n + 1
    assert exp.summary_index(ws, exp.default_model)[1] == meta          # same summaries: same hash
    assert not list(cache_file.parent.glob("*.tmp"))


def test_task_vs_summary_run_keeps_the_index_cost_out_of_the_run(tmp_path):
    client = ModelFake()
    exp = _experiment(tmp_path, client)
    rc = RunConfig(task_id="reuse-002", level="L5", model=exp.default_model, seed=1, retriever="bm25",
                   query_mode="task_vs_summary", thinking=False)
    with pytest.raises(ValueError, match="no summary"):        # not built: the run doesn't build it
        exp.run_one(rc)
    assert client.summary_calls == 0
    exp.build_summaries("S", exp.default_model)
    r = exp.run_one(rc)
    assert r.error is None or "no <file> blocks" in r.error
    assert (r.tokens_in, r.tokens_out) == (520, 300) and client.other_calls == 1
    assert r.retrieval_recall == 1.0 and r.summary_model == exp.default_model
    n = len(load_workspace(ROOT / "fixtures" / "repo_S").chunks)
    assert (r.summary_index_tokens_in, r.summary_index_tokens_out) == (50 * n, 10 * n)
    assert r.summary_index_hash == exp.summary_index(load_workspace(ROOT / "fixtures" / "repo_S"), exp.default_model)[1]["summary_index_hash"]
    row = json.loads((tmp_path / "runs" / r.run_id / "run.json").read_text())
    assert row["summary_index_tokens_in"] == 50 * n


def test_sweep_preflight_builds_summaries_before_the_runs(tmp_path):
    client = ModelFake()
    exp = _experiment(tmp_path, client)
    exp.config["config"] = [{"level": "L5", "retriever": "bm25", "query_mode": "task_vs_summary"}]
    exp.sweep(repo_sizes=["S"], task_ids=["reuse-002"], thinking=False)
    rows = [json.loads(x) for x in (tmp_path / "results.jsonl").read_text().splitlines()]
    n = len(load_workspace(ROOT / "fixtures" / "repo_S").chunks)
    assert len(rows) == 1 and rows[0]["query_mode"] == "task_vs_summary" and rows[0]["retrieval_recall"] == 1.0
    assert rows[0]["summary_index_tokens_out"] == 10 * n and rows[0]["tokens_in"] == 520
    assert client.summary_calls == n and client.other_calls == 1


def test_report_shows_the_summary_index_cost_apart(tmp_path):
    client = ModelFake()
    exp = _experiment(tmp_path, client)
    exp.config["config"] = [{"level": "L5", "retriever": "bm25", "query_mode": "task_vs_summary"}]
    exp.sweep(repo_sizes=["S"], task_ids=["reuse-002"], thinking=False)
    from context_bench import results
    text = results.report(tmp_path / "results.jsonl")
    n = len(load_workspace(ROOT / "fixtures" / "repo_S").chunks)
    assert "## Summary indexes (L5 task_vs_summary)" in text
    assert f"| {exp.default_model} | S | 1 | {50 * n} | {10 * n} | " in text


def test_embed_preflight_leaves_only_the_query_to_the_run(tmp_path):
    """embed_summaries puts the summary vectors in the cache, so a task_vs_summary run with the embed
    retriever embeds only its query: the index's embedding cost stays out of the run's embed_* fields."""
    import numpy as np
    from context_bench.embedders import CachedEmbedder

    class Letters:
        name = "letters"
        def __init__(self):
            self.texts = 0
        def embed(self, texts):
            self.texts += len(texts)
            v = np.array([[t.lower().count(ch) for ch in "abcdefghijklmnopqrstuvwxyz"] for t in texts],
                         dtype=np.float32) + 1e-3
            return v / np.linalg.norm(v, axis=1, keepdims=True)

    client, inner = ModelFake(), Letters()
    exp = _experiment(tmp_path, client)
    exp._embedder = CachedEmbedder(inner, tmp_path / "emb")
    exp.build_summaries("S", exp.default_model)
    exp.embed_summaries("S", exp.default_model)
    ws = load_workspace(ROOT / "fixtures" / "repo_S")
    assert inner.texts == len(ws.chunks)
    rc = RunConfig(task_id="reuse-002", level="L5", model=exp.default_model, seed=1, retriever="embed",
                   query_mode="task_vs_summary", thinking=False)
    r = exp.run_one(rc)
    target = sum(c.path == "shopkit/catalog/models.py" for c in ws.chunks)
    assert inner.texts == len(ws.chunks) + 1 and r.embed_cache_hits == len(ws.chunks) - target


def test_hosted_model_gets_no_client_and_no_request(tmp_path, monkeypatch, capsys):
    """A hosted model (api other than "openai") is L-AG only: neither the sweep's pre-flight nor
    build_summaries may contact it, since the client would send it CBENCH_API_KEY."""
    import httpx
    from context_bench.llm import OpenAICompatClient
    monkeypatch.setenv("CBENCH_API_KEY", "dummy-key")
    made, requests = [], []

    def handler(req):
        requests.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Does x."}, "finish_reason": "stop"}],
                                         "usage": {}})

    def factory(m, url):
        made.append(url)
        return OpenAICompatClient(url, m["model"], transport=httpx.MockTransport(handler))
    exp = _experiment(tmp_path, None)
    exp._client_factory = factory
    exp.config["config"] = [{"level": "L5", "retriever": "bm25", "query_mode": "task_vs_summary"}]
    hosted = "gemini-3.5-flash-lite"
    exp.sweep(models=[hosted], repo_sizes=["S"], task_ids=["reuse-002"], thinking=True)
    assert (made, requests) == ([], []) and not (tmp_path / "results.jsonl").exists()
    assert "wired up for L-AG only" in capsys.readouterr().err          # rejected by run_one, as before
    with pytest.raises(NotImplementedError, match="hosted model API"):
        exp.build_summaries("S", hosted)
    assert (made, requests) == ([], [])


L1 = {"level": "L1"}
BM25_SUMMARY = {"level": "L5", "retriever": "bm25", "query_mode": "task_vs_summary"}


def _rows(tmp_path):
    path = tmp_path / "results.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []


@pytest.mark.parametrize("failure", ["empty reply", "model error"])
def test_failed_summary_index_drops_only_its_runs_and_is_retried(tmp_path, capsys, failure):
    import httpx

    class Flaky(ModelFake):
        broken = True

        def chat(self, messages, **kw):
            r = super().chat(messages, **kw)
            if self.broken and messages[-1]["content"].startswith(SUMMARY_INSTRUCTION) and self.summary_calls == 5:
                if failure == "model error":
                    raise httpx.ReadTimeout("timed out")
                r.content = ""
            return r
    client = Flaky()
    exp = _experiment(tmp_path, client)
    exp.config["config"] = [BM25_SUMMARY, L1]
    exp.sweep(repo_sizes=["S"], task_ids=["reuse-002"], thinking=False)
    assert [r["level"] for r in _rows(tmp_path)] == ["L1"]              # the unrelated run was done
    err = capsys.readouterr().err
    assert "no summary index for S" in err and "dropping its 1 task_vs_summary runs" in err
    assert "1 runs failed" in err and "(summary index)" in err          # and again in the closing line
    client.broken = False
    exp.sweep(repo_sizes=["S"], task_ids=["reuse-002"], thinking=False)
    assert [r["query_mode"] for r in _rows(tmp_path)] == ["none", "task_vs_summary"]


def test_failed_summary_embedding_keeps_the_bm25_runs(tmp_path, monkeypatch):
    exp = _experiment(tmp_path, ModelFake())
    exp.config["config"] = [BM25_SUMMARY, {**BM25_SUMMARY, "retriever": "embed"}]
    monkeypatch.setattr(exp, "build_indexes", lambda sizes: [])

    def refuse(size, model):
        raise ValueError("embedder refused")
    monkeypatch.setattr(exp, "embed_summaries", refuse)
    exp.sweep(repo_sizes=["S"], task_ids=["reuse-002"], thinking=False)
    assert [r["retriever"] for r in _rows(tmp_path)] == ["bm25"]


def test_concurrent_builds_keep_each_others_summaries(tmp_path):
    """Another builder finishes repo M while this one is halfway through S: both indexes stay complete."""
    other = _experiment(tmp_path, ModelFake())

    class Interrupted(ModelFake):
        def chat(self, messages, **kw):
            if self.summary_calls == 5:
                other.build_summaries("M", other.default_model)
            return super().chat(messages, **kw)
    exp = _experiment(tmp_path, Interrupted())
    exp.build_summaries("S", exp.default_model)
    for size in "SM":
        ws = load_workspace(ROOT / "fixtures" / f"repo_{size}")
        assert len(exp.summary_index(ws, exp.default_model)[0]) == len(ws.chunks)


@pytest.mark.parametrize("pool", ["threads", "processes"])
def test_saving_summaries_merges_under_a_lock(tmp_path, pool):
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
    from context_bench.runner import _load_summaries, _save_summaries
    path = tmp_path / "summaries" / "a-model-1.5.json"
    make = (ThreadPoolExecutor(8) if pool == "threads" else
            ProcessPoolExecutor(4, mp_context=multiprocessing.get_context("spawn")))
    with make as ex:
        list(ex.map(_save_summaries, [path] * 100, [{f"k{i}": {"summary": str(i)}} for i in range(100)]))
    assert _load_summaries(path) == {f"k{i}": {"summary": str(i)} for i in range(100)}
    _save_summaries(path, {"k1": {"summary": "later"}})
    assert _load_summaries(path)["k1"] == {"summary": "1"}              # the first one saved stays


@pytest.mark.parametrize("clean", [False, True])
def test_run_with_a_missing_summary_fails_alone(tmp_path, monkeypatch, capsys, clean):
    exp = _experiment(tmp_path, ModelFake())
    exp.config["config"] = [BM25_SUMMARY, L1]
    monkeypatch.setattr(exp, "make_cold", lambda *a: "reset")
    build = exp.build_summaries

    def build_then_lose_one(size, model):
        build(size, model)
        path = exp._summary_cache(model)
        cache = json.loads(path.read_text())
        cache.popitem()
        path.write_text(json.dumps(cache))
    monkeypatch.setattr(exp, "build_summaries", build_then_lose_one)
    exp.sweep(repo_sizes=["S"], task_ids=["reuse-002"], thinking=False, clean=clean)
    assert [r["level"] for r in _rows(tmp_path)] == ["L1"]
    assert "1 runs failed" in capsys.readouterr().err
