"""登记写入、保留、重启与清理。"""
import json

import pytest
import test_conversations_runner as fake

from app.infrastructure.evaluation.store import SQLiteEvaluationStore

cr = fake.cr


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [True, False])
async def test_registration_lifecycle(tmp_path, batch):
    path = tmp_path / "evaluations.db"
    store = SQLiteEvaluationStore(str(path))
    register = cr.SessionRegistry({}, tmp_path)
    register("sid", "run", "case", "cli")
    register("sid", "run", "case", "cli")
    for fields in [("other", "case", "cli"), ("run", "other", "cli"),
                   ("run", "case", "acp")]:
        with pytest.raises(cr.ReplayError):
            register("sid", *fields)
    store = SQLiteEvaluationStore(str(path))
    assert await store.e2e_session_source("n-agent", "sid") == "cli"
    assert await store.e2e_session_source("other", "sid") is None
    tombstone = {"subject_kind": "session", "subject_id": "sid"}
    if batch:
        await store.record_deletion_tombstones_batch([tombstone])
    else:
        await store.record_deletion_tombstone(tombstone)
    assert await store.e2e_session_source("n-agent", "sid") is None
    with pytest.raises(cr.ReplayError):
        register("sid", "run", "case", "cli")


def test_reject_missing_or_external_ledger(tmp_path):
    for env in [{}, {"N_AGENT_EVALUATION_LEDGER_PATH": "../other.db"}]:
        with pytest.raises(cr.ReplayError):
            cr.SessionRegistry(env, tmp_path)("sid", "run", "case", "cli")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("channel,sid", [
    ("cli", "cli-real-1"), ("acp", "acp-real-1"), ("dashboard", "e2e-testrun1-c1")
])
def test_registration_failure_preserves_manifest(tmp_path, channel, sid):
    ds = tmp_path / "ds"
    ds.mkdir()
    fake._write_case(ds, channel=channel,
                     source_session_id=channel + "-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    cli, acp = fake._FakeCli(), fake._FakeAcp()
    deps = fake._orch_deps(tmp_path, driver=fake._FakeOrchDriver(), cli=cli, acp=acp)
    calls = []

    def fail(*args):
        manifest = json.loads((tmp_path / "testrun1/manifest.json").read_text())
        assert any(r.get("id") == sid for r in manifest["resources"])
        calls.append(args)
        raise cr.ReplayError("registration failed")

    deps.register_session = fail
    assert cr.main(["--dataset-dir", str(ds), "--report-dir", str(tmp_path)], deps=deps)
    assert calls == [(sid, "testrun1", "c1", channel)]
    assert all(call[0] != "send" for call in cli.calls + acp.calls)
    assert acp.close_count == int(channel == "acp")


def test_docker_relative_path_and_symlink_escape(tmp_path):
    root = tmp_path / "locals"
    root.mkdir()
    path = root / "evaluations.db"
    SQLiteEvaluationStore(str(path))
    register = cr.SessionRegistry({"N_AGENT_EVALUATION_LEDGER_PATH": "locals/evaluations.db"}, root)
    register("sid", "run", "case", "cli")
    external = path.rename(tmp_path / "outside.db")
    path.symlink_to(external)
    with pytest.raises(cr.ReplayError):
        register("sid", "run", "case", "cli")


def test_task_only_replay_uses_worker_source_and_unique_outputs():
    from pathlib import Path

    case, = cr.load_dataset(Path(cr.__file__).parent / "conversations", ["task-artifact-cmd"])
    assert cr._evaluation_source(case) == "task"
    paths = set()
    for run in ("run", "run-r2"):
        bound = cr._bind_task_outputs(case, run)
        files = [se["path"] for se in bound.side_effects if se["type"] == "workspace_file"]
        assert len(files) == 2 and paths.isdisjoint(files)
        assert all(path in bound.messages[0].action_params["body"] for path in files)
        paths.update(files)


def test_keep_preserves_failed_attempts(tmp_path):
    ds = tmp_path / "ds"
    ds.mkdir()
    fake._write_case(ds)
    cleaner = fake._FakeCleaner()
    deps = fake._orch_deps(tmp_path, driver=fake._FakeOrchDriver(), cleaner=cleaner)
    deps.trace_collector_fn = lambda result, *_: result.update(verdict="FAIL", reason="missing")
    assert cr.main(["--dataset-dir", str(ds), "--report-dir", str(tmp_path),
                    "--keep", "--max-retries", "1"], deps=deps) == 1
    assert cleaner.calls == []
