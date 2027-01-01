"""cbench run --clean: serial, model server restarted before every run (fake command + client)."""
import subprocess

import numpy as np

from context_bench import results
from test_pieces5_8 import FakeClient, _experiment

REPLY = '<file path="shopkit/utils/units.py">\ndef parse_weight(text):\n    return 0\n</file>'


class ReadyClient(FakeClient):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.probes = 0

    def ready(self):
        self.probes += 1
        return self.probes > 1          # not ready on the first probe, ready after


def _clean_exp(tmp_path, monkeypatch, cmd):
    client = ReadyClient(REPLY)
    exp = _experiment(tmp_path, client)
    exp.config["models"][exp.default_model]["base_urls"] = ["http://a", "http://b"]
    urls = []
    def factory(m, url):
        urls.append(url)
        return client
    exp._client_factory = factory
    exp.build_indexes = lambda sizes: []        # the sweep's embedding pre-flight needs a real embedder
    monkeypatch.setenv("CBENCH_RESTART_CMD", cmd)
    monkeypatch.setenv("CBENCH_READY_TIMEOUT", "30")
    monkeypatch.setattr("context_bench.runner.time.sleep", lambda s: None)
    return exp, client, urls


def test_clean_restarts_before_every_run_serially(tmp_path, monkeypatch):
    marker = tmp_path / "restarts.log"
    exp, client, urls = _clean_exp(tmp_path, monkeypatch, f"echo restart >> {marker}")
    from test_sweep_report import _unimplemented_level
    _unimplemented_level(exp, monkeypatch)
    exp.sweep(["L0", "L9"], clean=True, task_ids=["control-001"])   # L9: no restart spent on it
    rows = results.load(exp.results_path)
    assert len(rows) == 1 and rows[0]["cold_start"] is True and rows[0]["concurrency"] == 1
    assert marker.read_text().count("restart") == 1
    assert set(urls) == {"http://a"}              # first server only
    warmup = [kw for m, kw in client.calls if m[0]["content"] == "Reply with OK."]
    assert len(warmup) == 1 and warmup[0]["max_tokens"] == 8


def test_clean_stops_when_restart_fails(tmp_path, monkeypatch, capsys):
    exp, _, _ = _clean_exp(tmp_path, monkeypatch, "exit 3")
    exp.sweep(["L1"], clean=True)
    assert results.load(exp.results_path) == []
    assert "restart failed, stopping" in capsys.readouterr().err


def test_normal_runs_are_not_cold(tmp_path, monkeypatch):
    exp, _, _ = _clean_exp(tmp_path, monkeypatch, "exit 3")   # never called without --clean
    exp.sweep(["L0"])
    assert results.load(exp.results_path)[0]["cold_start"] is False


def test_queries_bypass_the_embedding_cache(tmp_path):
    from context_bench.embedders import CachedEmbedder, EmbedStats
    from context_bench.retrieval.dense import EmbeddingRetriever
    class Inner:
        name, stats = "fake", EmbedStats()
        def embed(self, texts):
            self.stats.add(embed_texts=len(texts))
            return np.ones((len(texts), 2), dtype=np.float32) / np.sqrt(2)
    cached = CachedEmbedder(Inner(), tmp_path)
    r = EmbeddingRetriever(cached)
    r.index(["a"], ["doc"])
    cached.stats.reset()
    r.search("same query", 1); r.search("same query", 1)
    assert cached.stats.snapshot()["embed_texts"] == 2          # both queries went to the server
    assert len(list(cached.dir.glob("*.npy"))) == 1             # only the document is cached


class ResetClient(ReadyClient):
    def __init__(self, *a, works=True, **k):
        super().__init__(*a, **k)
        self.resets, self.works = 0, works

    def reset_prefix_cache(self):
        self.resets += 1
        return self.works


def _hybrid(tmp_path, monkeypatch, works=True, every="3", free_mb=50_000):
    marker = tmp_path / "restarts.log"
    exp, _, _ = _clean_exp(tmp_path, monkeypatch, f"echo restart >> {marker}")
    client = ResetClient(REPLY, works=works)
    exp._client_factory = lambda m, url: client
    monkeypatch.setenv("CBENCH_RESTART_EVERY", every)
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: free_mb)
    return exp, client, marker


def test_clean_resets_the_cache_between_restarts(tmp_path, monkeypatch):
    exp, client, marker = _hybrid(tmp_path, monkeypatch)
    exp.sweep(["L0", "L1"], clean=True, task_ids=["control-001", "control-002", "control-003"])
    rows = results.load(exp.results_path)
    methods = [r["cold_method"] for r in rows]
    assert all(r["cold_start"] for r in rows) and len(rows) >= 4
    assert methods == ["restart" if i % 3 == 0 else "reset" for i in range(len(rows))]
    restarts = methods.count("restart")
    assert marker.read_text().count("restart") == restarts and client.resets == len(rows) - restarts


def test_clean_restarts_when_reset_is_missing_or_memory_is_low(tmp_path, monkeypatch):
    exp, client, marker = _hybrid(tmp_path, monkeypatch, works=False)
    exp.sweep(["L0"], clean=True)
    assert [r["cold_method"] for r in results.load(exp.results_path)] == ["restart", "restart"]
    (tmp_path / "low").mkdir()
    exp2, client2, marker2 = _hybrid(tmp_path / "low", monkeypatch, free_mb=100)
    exp2.sweep(["L0"], clean=True)
    assert [r["cold_method"] for r in results.load(exp2.results_path)] == ["restart", "restart"]
    assert client2.resets == 0


def test_l7_restarts_on_its_own_interval(tmp_path, monkeypatch):
    exp, client, marker = _hybrid(tmp_path, monkeypatch)
    monkeypatch.setenv("CBENCH_RESTART_EVERY", "100")
    monkeypatch.setenv("CBENCH_RESTART_EVERY_L7", "2")
    monkeypatch.setattr(exp, "restart_server", lambda *a: None)
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: 10**6)
    key = ("m", "u")
    exp._since_restart[key] = 0
    monkeypatch.setattr(exp, "_client", lambda *a: type("C", (), {"reset_prefix_cache": lambda self: True})())
    assert [exp.make_cold("m", "u", "L1") for _ in range(3)] == ["reset"] * 3     # 25-style interval (100)
    assert exp.make_cold("m", "u", "L7") == "restart"                              # 3 + 1 >= 2: restart
    assert [exp.make_cold("m", "u", "L7") for _ in range(2)] == ["reset", "restart"]


def test_concurrent_sweep_drains_and_restarts_once_when_memory_is_low(tmp_path, monkeypatch):
    marker = tmp_path / "restarts.log"
    exp, client, urls = _clean_exp(tmp_path, monkeypatch, f"echo restart >> {marker}")
    readings = iter([100] + [10**6] * 1000)              # low once, then plenty
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: next(readings))
    exp.sweep(["L0", "L1"], task_ids=["control-001", "control-002", "control-003"])
    rows = results.load(exp.results_path)
    assert len(rows) >= 4 and marker.read_text().count("restart") == 1
    assert not any(r.get("cold_start") for r in rows)      # still a normal (not clean) sweep


def test_concurrent_sweep_continues_when_the_restart_fails(tmp_path, monkeypatch):
    exp, client, urls = _clean_exp(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: 100)    # always low
    exp.sweep(["L0", "L1"], task_ids=["control-001", "control-002", "control-003"])
    assert len(results.load(exp.results_path)) >= 4


def test_concurrent_sweep_restarts_before_each_agentic_run(tmp_path, monkeypatch):
    marker = tmp_path / "restarts.log"
    exp, client, urls = _clean_exp(tmp_path, monkeypatch, f"echo restart >> {marker}")
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: 10**6)          # plenty: no memory restarts
    monkeypatch.setenv("CBENCH_RESTART_EVERY_L7", "1")
    seen = []
    real = exp.run_one
    def run_one(rc, url=None, **kw):
        seen.append(rc.level)
        return real(rc, url, **kw)
    monkeypatch.setattr(exp, "run_one", run_one)
    exp.sweep(["L1", "L7"], task_ids=["control-001", "control-002"])
    n_l7 = seen.count("L7")
    assert n_l7 >= 1 and marker.read_text().count("restart") == n_l7      # one restart per agentic run, none for L1 (EVERY_L7=1)


def test_restart_waits_for_a_new_server_not_the_old_one_still_answering(tmp_path, monkeypatch):
    """A restart command can return while the old server still answers (it is draining). The restart only
    counts once the server's start time has changed."""
    class OldThenNew(ReadyClient):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.start_probes = 0

        def ready(self):
            return True                    # the old server answers as ready the whole time

        def started_at(self):
            self.start_probes += 1
            return 100.0 if self.start_probes <= 4 else 200.0     # the first probes still reach the old process

    client = OldThenNew(REPLY)
    exp, _, _ = _clean_exp(tmp_path, monkeypatch, "true")
    exp._client_factory = lambda m, url: client
    exp.restart_server(exp.default_model, "http://a")
    assert client.start_probes >= 5               # waited until the start time changed


def _down_once(exp, monkeypatch, state):
    """run_one fails with a connection error while state["down"]; the first run takes the server down."""
    import httpx
    real = exp.run_one
    def run_one(rc, url=None, **kw):
        if not state["fired"]:
            state.update(fired=True, down=True)
        if state["down"]:
            raise httpx.ConnectError("[Errno 111] Connection refused")
        return real(rc, url, **kw)
    monkeypatch.setattr(exp, "run_one", run_one)


def test_concurrent_sweep_restarts_a_server_that_went_down_and_retries_the_run(tmp_path, monkeypatch):
    exp, client, urls = _clean_exp(tmp_path, monkeypatch, "true")
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: 10**6)
    state = {"fired": False, "down": False, "restarts": 0}
    client.ready = lambda: not state["down"]
    def restart(model, url):
        state["restarts"] += 1
        state["down"] = False
    monkeypatch.setattr(exp, "restart_server", restart)
    _down_once(exp, monkeypatch, state)
    exp.sweep(["L0", "L1"], task_ids=["control-001", "control-002", "control-003"])
    assert state["restarts"] == 1
    assert len(results.load(exp.results_path)) == len(exp.configs(["L0", "L1"], task_ids=["control-001", "control-002", "control-003"]))


def test_sweep_without_restarts_ends_the_pass_while_the_server_stays_down(tmp_path, monkeypatch, capsys):
    exp, client, urls = _clean_exp(tmp_path, monkeypatch, "true")
    monkeypatch.delenv("CBENCH_RESTART_CMD")
    monkeypatch.setenv("CBENCH_READY_TIMEOUT", "0")
    state = {"fired": False, "down": False}
    client.ready = lambda: not state["down"]
    _down_once(exp, monkeypatch, state)
    exp.sweep(["L0", "L1"], task_ids=["control-001", "control-002", "control-003"])
    err = capsys.readouterr().err
    assert "ending this pass" in err and err.count("server error, will retry") <= 2


def test_a_run_queued_again_stays_in_the_sweep_status(tmp_path, monkeypatch):
    """A run put back in the queue because the server went down is listed as queued, then running again when
    it is retried (it used to vanish from sweep_status.json, so the in-progress page lost it)."""
    import json as _json
    exp, client, urls = _clean_exp(tmp_path, monkeypatch, "true")
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: 10**6)
    state = {"fired": False, "down": False, "seen": []}
    client.ready = lambda: not state["down"]
    monkeypatch.setattr(exp, "restart_server", lambda model, url: state.update(down=False))
    status_path = exp.results_path.parent / "sweep_status.json"
    first = {}
    real = exp.run_one
    import httpx
    def run_one(rc, url=None, **kw):
        runs = _json.loads(status_path.read_text())["runs"]
        if not state["fired"]:
            first["id"] = rc.run_id
            state.update(fired=True, down=True)
            raise httpx.ConnectError("[Errno 111] Connection refused")
        if rc.run_id == first["id"]:
            state["seen"].append(runs.get(rc.run_id, {}).get("state"))
        return real(rc, url, **kw)
    monkeypatch.setattr(exp, "run_one", run_one)
    exp.sweep(["L0", "L1"], task_ids=["control-001", "control-002"])
    assert state["seen"] == ["running"]
    assert any(r["run_id"] == first["id"] for r in results.load(exp.results_path))


def _summary_sweep(tmp_path, monkeypatch, up):
    """A clean sweep of task_vs_summary and L1 on a fake server that starts out up or down; returns
    (rows, events), events being the order of restarts, cache resets, summary builds and run calls."""
    import httpx
    from test_summaries import BM25_SUMMARY, L1, ModelFake, SUMMARY_INSTRUCTION, _experiment as summary_experiment
    events, state = [], {"up": up}

    class Server(ModelFake):
        def ready(self):
            return state["up"]

        def reset_prefix_cache(self):
            events.append("reset")
            return True

        def chat(self, messages, **kw):
            if not state["up"]:
                raise httpx.ConnectError("[Errno 111] Connection refused")
            kind = ("summary" if messages[-1]["content"].startswith(SUMMARY_INSTRUCTION) else
                    "warm-up" if messages[-1]["content"] == "Reply with OK." else "run")
            if events[-1:] != [kind]:
                events.append(kind)
            return super().chat(messages, **kw)
    exp = summary_experiment(tmp_path, Server())
    exp.config["config"] = [BM25_SUMMARY, L1]
    real = subprocess.run

    def run(cmd, *a, **kw):
        if cmd != "start-the-server":
            return real(cmd, *a, **kw)
        events.append("restart")
        state["up"] = True
    monkeypatch.setattr("context_bench.runner.subprocess.run", run)
    monkeypatch.setattr("context_bench.runner._free_mb", lambda: 10**6)
    monkeypatch.setenv("CBENCH_RESTART_CMD", "start-the-server")
    exp.sweep(repo_sizes=["S"], task_ids=["reuse-002"], thinking=False, clean=True)
    return results.load(exp.results_path), events


def test_clean_sweep_starts_a_server_that_is_down_for_the_summaries(tmp_path, monkeypatch):
    rows, events = _summary_sweep(tmp_path, monkeypatch, up=False)
    assert events == ["restart", "warm-up", "summary", "restart", "warm-up", "run", "reset", "run"]
    assert [r["cold_method"] for r in rows] == ["restart", "reset"]     # both runs still start cold


def test_summaries_cost_no_restart_when_the_server_answers(tmp_path, monkeypatch):
    rows, events = _summary_sweep(tmp_path, monkeypatch, up=True)
    assert events == ["summary", "restart", "warm-up", "run", "reset", "run"]
    assert [r["cold_method"] for r in rows] == ["restart", "reset"]
