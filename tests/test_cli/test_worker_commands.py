from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from whatwasthat.config import WwtConfig
from whatwasthat.ingest_queue import IngestQueue
from whatwasthat.worker import WorkerRunResult


def _config(tmp_data_dir: Path) -> WwtConfig:
    return WwtConfig(
        home_dir=tmp_data_dir.parent,
        data_dir=tmp_data_dir,
        chroma_path=tmp_data_dir / "vector",
        raw_spans_path=tmp_data_dir / "raw" / "spans.db",
        bm25_index_path=tmp_data_dir / "bm25" / "index.pkl",
        bm25_version_path=tmp_data_dir / "bm25" / "version.txt",
        ingest_queue_path=tmp_data_dir / "queue" / "jobs.db",
        worker_lock_path=tmp_data_dir / "worker.lock",
    )


def test_enqueue_command_persists_job_and_requests_worker(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module
    import whatwasthat.worker as worker_module

    config = _config(tmp_data_dir)
    transcript = tmp_data_dir / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user"}) + "\n")
    started: list[Path] = []
    monkeypatch.setattr(app_module, "_get_config", lambda: config)
    monkeypatch.setattr(
        worker_module,
        "spawn_worker",
        lambda received: started.append(received.worker_lock_path) or True,
    )

    result = CliRunner().invoke(
        app_module.app,
        ["enqueue", str(transcript), "--source", "codex-cli"],
    )

    assert result.exit_code == 0, result.output
    jobs = IngestQueue(config.ingest_queue_path).list_jobs()
    assert len(jobs) == 1
    assert jobs[0].transcript_path == transcript
    assert jobs[0].source == "codex-cli"
    assert started == [config.worker_lock_path]
    assert "worker=started" in result.output


def test_queue_status_reports_failed_job(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module

    config = _config(tmp_data_dir)
    queue = IngestQueue(config.ingest_queue_path)
    job = queue.enqueue(tmp_data_dir / "missing.jsonl", source="agy")
    queue.mark_permanent_failure(job, "transcript does not exist")
    monkeypatch.setattr(app_module, "_get_config", lambda: config)

    result = CliRunner().invoke(app_module.app, ["queue-status"])

    assert result.exit_code == 0
    assert "pending=0 failed=1" in result.output
    assert "attempts=1" in result.output
    assert "transcript does not exist" in result.output


def test_queue_status_reports_pending_retry_details(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module

    config = _config(tmp_data_dir)
    queue = IngestQueue(config.ingest_queue_path)
    job = queue.enqueue(tmp_data_dir / "retry.jsonl", source="claude-code")
    queue.mark_transient_failure(job, "database busy")
    monkeypatch.setattr(app_module, "_get_config", lambda: config)

    result = CliRunner().invoke(app_module.app, ["queue-status"])

    assert result.exit_code == 0
    assert "pending=1 failed=0" in result.output
    assert "pending path=" in result.output
    assert "attempts=1" in result.output
    assert "error=database busy" in result.output


def test_worker_once_forwards_runtime_options(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module
    import whatwasthat.worker as worker_module

    config = _config(tmp_data_dir)
    received: dict = {}
    monkeypatch.setattr(app_module, "_get_config", lambda: config)

    def fake_run_worker(**kwargs):
        received.update(kwargs)
        return WorkerRunResult(cycles=2)

    monkeypatch.setattr(worker_module, "run_worker", fake_run_worker)
    result = CliRunner().invoke(
        app_module.app,
        [
            "worker",
            "--once",
            "--debounce", "3",
            "--poll", "0.2",
            "--idle-timeout", "9",
            "--max-jobs", "4",
        ],
    )

    assert result.exit_code == 0, result.output
    assert received["once"] is True
    assert received["debounce_seconds"] == 3.0
    assert received["poll_seconds"] == 0.2
    assert received["idle_timeout_seconds"] == 9.0
    assert received["max_jobs"] == 4
    assert "2 cycle(s)" in result.output


def test_reset_refuses_while_worker_is_running(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module
    from whatwasthat.storage.locking import InterProcessLock

    config = _config(tmp_data_dir)
    config.chroma_path.mkdir(parents=True)
    marker = config.chroma_path / "keep"
    marker.write_text("data")
    monkeypatch.setattr(app_module, "_get_config", lambda: config)
    held_lock = InterProcessLock(config.worker_lock_path)
    assert held_lock.acquire(blocking=False)

    try:
        result = CliRunner().invoke(app_module.app, ["reset", "--force"])
    finally:
        held_lock.release()

    assert result.exit_code == 1
    assert "Worker is running" in result.output
    assert marker.exists()


def test_reset_removes_queue_together_with_search_data(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module

    config = _config(tmp_data_dir)
    config.chroma_path.mkdir(parents=True)
    (config.chroma_path / "vector-data").write_text("data")
    queue = IngestQueue(config.ingest_queue_path)
    queue.enqueue(tmp_data_dir / "session.jsonl", source="codex-cli")
    monkeypatch.setattr(app_module, "_get_config", lambda: config)

    result = CliRunner().invoke(app_module.app, ["reset", "--force"])

    assert result.exit_code == 0, result.output
    assert not config.chroma_path.exists()
    assert not config.ingest_queue_path.parent.exists()
    assert "vector + raw + bm25 + queue" in result.output


def test_enqueue_accepts_agy_and_rejects_removed_gemini_cli(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module
    import whatwasthat.worker as worker_module

    config = _config(tmp_data_dir)
    transcript = tmp_data_dir / "transcript.jsonl"
    transcript.write_text(json.dumps({"step_index": 0, "type": "USER_INPUT"}) + "\n")
    monkeypatch.setattr(app_module, "_get_config", lambda: config)
    monkeypatch.setattr(worker_module, "spawn_worker", lambda received: True)

    ok_result = CliRunner().invoke(
        app_module.app,
        ["enqueue", str(transcript), "--source", "agy"],
    )
    assert ok_result.exit_code == 0, ok_result.output

    bad_result = CliRunner().invoke(
        app_module.app,
        ["enqueue", str(transcript), "--source", "gemini-cli"],
    )
    assert bad_result.exit_code != 0


def test_reset_source_deletes_only_target_vendor_data(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module
    import whatwasthat.config as config_module
    from whatwasthat.models import Chunk, RawSpan
    from whatwasthat.storage.checkpoints import RemoteIngestCheckpointStore
    from whatwasthat.storage.raw_store import RawSpanStore
    from whatwasthat.storage.vector import VectorStore

    config = _config(tmp_data_dir)
    monkeypatch.setattr(app_module, "_get_config", lambda: config)
    monkeypatch.setattr(config_module, "BM25_INDEX_PATH", config.bm25_index_path)
    monkeypatch.setattr(config_module, "BM25_VERSION_PATH", config.bm25_version_path)

    vector = VectorStore(config.chroma_path)
    vector.initialize()
    vector.upsert_chunks([
        Chunk(
            id="c_claude",
            session_id="s_claude",
            span_id="s_claude:s0e1",
            turns=[],
            raw_text="Claude 세션에서 PostgreSQL 스키마를 설계했습니다. " * 5,
            source="claude-code",
        ),
        Chunk(
            id="c_legacy",
            session_id="s_legacy",
            span_id="s_legacy:s0e1",
            turns=[],
            raw_text="Gemini CLI 세션에서 Redis 캐시를 설정했습니다. " * 5,
            source="gemini-cli",
        ),
    ])

    raw_store = RawSpanStore(config.raw_spans_path)
    raw_store.initialize()
    raw_store.upsert_spans([
        RawSpan(
            id="s_claude:s0e1",
            session_id="s_claude",
            start_turn_index=0,
            end_turn_index=1,
            raw_text="claude raw text",
        ),
        RawSpan(
            id="s_legacy:s0e1",
            session_id="s_legacy",
            start_turn_index=0,
            end_turn_index=1,
            raw_text="legacy raw text",
        ),
    ])

    queue = IngestQueue(config.ingest_queue_path)
    queue.enqueue(tmp_data_dir / "claude.jsonl", source="claude-code")
    queue.enqueue(tmp_data_dir / "legacy.jsonl", source="gemini-cli")

    checkpoints = RemoteIngestCheckpointStore(config.data_dir / "remote" / "checkpoints.db")
    checkpoints.record(
        env="home",
        source="claude-code",
        original_session_id="s_claude",
        transcript_hash="h1",
        pipeline_version="v1",
    )
    checkpoints.record(
        env="home",
        source="gemini-cli",
        original_session_id="s_legacy",
        transcript_hash="h2",
        pipeline_version="v1",
    )

    result = CliRunner().invoke(
        app_module.app,
        ["reset", "--source", "gemini-cli", "--force"],
    )

    assert result.exit_code == 0, result.output
    assert "[gemini-cli] 초기화 완료" in result.output

    # Reload vector store to confirm only gemini-cli was removed
    vector_after = VectorStore(config.chroma_path)
    vector_after.initialize()
    remaining_ids = vector_after._get_collection().get(include=[])["ids"]
    assert remaining_ids == ["c_claude"]

    assert raw_store.get_span("s_claude:s0e1") is not None
    assert raw_store.get_span("s_legacy:s0e1") is None

    remaining_jobs = queue.list_jobs()
    assert len(remaining_jobs) == 1
    assert remaining_jobs[0].source == "claude-code"

    assert checkpoints.should_skip(
        env="home",
        source="claude-code",
        original_session_id="s_claude",
        transcript_hash="h1",
        pipeline_version="v1",
    ) is True
    assert checkpoints.should_skip(
        env="home",
        source="gemini-cli",
        original_session_id="s_legacy",
        transcript_hash="h2",
        pipeline_version="v1",
    ) is False


def test_reset_source_handles_absent_source_gracefully(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module

    config = _config(tmp_data_dir)
    monkeypatch.setattr(app_module, "_get_config", lambda: config)

    result = CliRunner().invoke(
        app_module.app,
        ["reset", "--source", "nonexistent-vendor", "--force"],
    )

    assert result.exit_code == 0, result.output
    assert "삭제할 적재 데이터가 없습니다" in result.output


def test_setup_source_filters_to_single_vendor(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module

    fake_home = tmp_data_dir / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    config = _config(tmp_data_dir)
    monkeypatch.setattr(app_module, "_get_config", lambda: config)

    class _FakeVectorStore:
        def __init__(self, db_path, model_name=None):
            self.db_path = db_path

        def initialize(self):
            return None

    monkeypatch.setattr("whatwasthat.storage.vector.VectorStore", _FakeVectorStore)

    called_bulk: list[tuple[str, bool]] = []

    def _fake_bulk(vector, directory, patterns, label, *, raw_store=None, rebuild_at_end=True):
        called_bulk.append((label, rebuild_at_end))
        return {"sessions": 0, "chunks": 0, "embedded": 0, "elapsed_ms": 0}

    monkeypatch.setattr(app_module, "_bulk_ingest_directory", _fake_bulk)

    agy_hook_calls: list[Path] = []
    agy_mcp_calls: list[Path] = []
    monkeypatch.setattr(
        app_module,
        "_install_agy_hook",
        lambda hooks_dir: agy_hook_calls.append(hooks_dir) or hooks_dir / "agy_ingest.sh",
    )
    monkeypatch.setattr(app_module, "_register_agy_hook", lambda path: True)
    monkeypatch.setattr(
        app_module,
        "_register_agy_mcp",
        lambda path, cmd: agy_mcp_calls.append(path) or True,
    )
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/wwt-mcp")

    result = CliRunner().invoke(app_module.app, ["setup", "--source", "agy"])

    assert result.exit_code == 0, result.output
    assert called_bulk == [("agy", True)]
    assert len(agy_hook_calls) == 1
    assert len(agy_mcp_calls) == 1
    assert not (fake_home / ".claude" / "hooks" / "wwt_auto_ingest.sh").exists()
    assert not (fake_home / ".codex" / "hooks.json").exists()


def test_setup_rejects_invalid_source(tmp_data_dir, monkeypatch):
    import whatwasthat.cli.app as app_module

    monkeypatch.setattr(app_module, "_get_config", lambda: _config(tmp_data_dir))
    result = CliRunner().invoke(app_module.app, ["setup", "--source", "gemini-cli"])

    assert result.exit_code != 0
