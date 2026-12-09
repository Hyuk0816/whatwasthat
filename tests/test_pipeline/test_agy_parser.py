"""AgyParser + detect_parser Antigravity (agy) 감지 및 메타데이터 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from whatwasthat.pipeline.ingest import prepare_transcript
from whatwasthat.pipeline.parser import AgyParser, detect_parser, resolve_session_id

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _create_summaries_db(db_path: Path, rows: list[tuple[str, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, "
            "workspace_uris TEXT)"
        )
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, workspace_uris) VALUES (?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


class TestAgyParser:
    def test_source_name(self):
        assert AgyParser().source == "agy"

    def test_can_parse_agy_jsonl(self):
        assert AgyParser().can_parse(FIXTURES / "agy_session.jsonl") is True

    def test_cannot_parse_claude_jsonl(self, tmp_path):
        f = tmp_path / "claude.jsonl"
        f.write_text('{"type":"user","message":{"role":"user","content":"hi"},"sessionId":"s1"}\n')
        assert AgyParser().can_parse(f) is False

    def test_cannot_parse_codex_jsonl(self):
        assert AgyParser().can_parse(FIXTURES / "codex_rollout.jsonl") is False

    def test_cannot_parse_json_file(self, tmp_path):
        f = tmp_path / "session.json"
        f.write_text('{"sessionId":"s1","messages":[]}')
        assert AgyParser().can_parse(f) is False

    def test_parse_turns_extracts_user_and_assistant_only(self):
        parser = AgyParser()
        turns = parser.parse_turns(FIXTURES / "agy_session.jsonl")
        # tool_calls 전용 PLANNER_RESPONSE, GENERIC, SYSTEM_MESSAGE 제외
        assert len(turns) == 4
        assert [t.role for t in turns] == ["user", "assistant", "user", "assistant"]
        assert all(t.source == "agy" for t in turns)
        assert "USER_REQUEST" not in turns[0].raw_text
        assert "ADDITIONAL_METADATA" not in turns[0].raw_text
        assert "USER_SETTINGS_CHANGE" not in turns[0].raw_text
        assert "src/main.ts" in turns[0].search_text
        assert turns[0].timestamp is not None
        assert len(turns[3].code_snippets) == 1
        assert turns[3].code_snippets[0].language == "ts"

    def test_prefers_sibling_transcript_full_jsonl(self, tmp_path):
        conv_id = "11111111-2222-3333-4444-555555555555"
        logs_dir = tmp_path / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)

        compact = logs_dir / "transcript.jsonl"
        full = logs_dir / "transcript_full.jsonl"

        user_msg = "<USER_REQUEST>\nRedis 대신 Valkey를 선택한 이유를 정리해줘\n</USER_REQUEST>"
        full_reply = (
            "라이선스 정책 때문에 Redis 대신 Valkey를 선택했습니다. "
            "완전한 원문 응답입니다."
        )

        compact.write_text(
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-09T10:00:00Z",
                "content": user_msg,
            }) + "\n"
            + json.dumps({
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-09T10:00:05Z",
                "content": "잘린 미리보기...",
                "truncated_fields": ["content"],
            }) + "\n",
            encoding="utf-8",
        )
        full.write_text(
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-09T10:00:00Z",
                "content": user_msg,
            }) + "\n"
            + json.dumps({
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-09T10:00:05Z",
                "content": full_reply,
            }) + "\n",
            encoding="utf-8",
        )

        parser = AgyParser()
        turns = parser.parse_turns(compact)
        assert len(turns) == 2
        assert "완전한 원문 응답입니다" in turns[1].raw_text

    def test_parse_meta_extracts_conversation_id_and_workspace(self, tmp_path):
        conv_id = "6b4fc0c3-8733-4c80-af8b-6284b661e4b8"
        product_root = tmp_path / "antigravity-cli"
        logs_dir = product_root / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript_full.jsonl"
        transcript.write_text((FIXTURES / "agy_session.jsonl").read_text(encoding="utf-8"))

        _create_summaries_db(
            product_root / "conversation_summaries.db",
            [(conv_id, json.dumps(["file:///Users/hyuk/PycharmProjects/whatwasthat"]))],
        )

        parser = AgyParser()
        meta = parser.parse_meta(transcript)
        assert meta is not None
        assert meta.session_id == conv_id
        assert meta.project == "whatwasthat"
        assert meta.project_path == "/Users/hyuk/PycharmProjects/whatwasthat"
        assert meta.source == "agy"
        assert meta.turn_count == 4
        assert resolve_session_id(transcript, meta) == conv_id

    def test_discover_sessions_deduplicates_compact_and_full(self, tmp_path):
        conv_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        logs_dir = tmp_path / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        content = (FIXTURES / "agy_session.jsonl").read_text(encoding="utf-8")
        (logs_dir / "transcript.jsonl").write_text(content, encoding="utf-8")
        full = logs_dir / "transcript_full.jsonl"
        full.write_text(content, encoding="utf-8")

        discovered = AgyParser().discover_sessions(tmp_path)
        assert list(discovered.keys()) == [conv_id]
        assert discovered[conv_id] == full

    def test_prepare_transcript_uses_conversation_uuid(self, tmp_path):
        conv_id = "99999999-8888-7777-6666-555555555555"
        product_root = tmp_path / "antigravity-cli"
        logs_dir = product_root / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)

        compact = logs_dir / "transcript.jsonl"
        full = logs_dir / "transcript_full.jsonl"
        long_user = (
            "PostgreSQL과 SQLite 중 어떤 로컬 저장소를 선택할지 트레이드오프를 비교해 주세요. "
        ) * 6
        long_assistant = (
            "로컬 원문 보존은 SQLite, 의미 검색은 ChromaDB를 병행하는 구성이 가장 안정적입니다. "
        ) * 6
        lines = (
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-09T10:00:00Z",
                "content": f"<USER_REQUEST>\n{long_user}\n</USER_REQUEST>",
            }) + "\n"
            + json.dumps({
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-09T10:00:10Z",
                "content": long_assistant,
            }) + "\n"
        )
        compact.write_text(lines, encoding="utf-8")
        full.write_text(lines, encoding="utf-8")
        _create_summaries_db(
            product_root / "conversation_summaries.db",
            [(conv_id, json.dumps(["file:///Users/hyuk/PycharmProjects/my%20app"]))],
        )

        prepared = prepare_transcript(compact)
        assert prepared.session_id == conv_id
        assert prepared.chunks
        assert all(chunk.session_id == conv_id for chunk in prepared.chunks)
        assert all(chunk.source == "agy" for chunk in prepared.chunks)
        assert all(chunk.project == "my app" for chunk in prepared.chunks)


class TestDetectAgy:
    def test_detects_agy_jsonl(self):
        parser = detect_parser(FIXTURES / "agy_session.jsonl")
        assert parser is not None
        assert parser.source == "agy"
