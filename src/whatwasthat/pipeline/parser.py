"""대화 로그 파싱 - JSONL 파일을 Turn 리스트로 변환."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlparse

from whatwasthat.models import SessionMeta, Turn

_ALLOWED_TYPES = {"user", "assistant"}

# 코드 블록 제거 패턴
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
# 코드 블록 추출 패턴 (언어 + 본문)
_CODE_BLOCK_EXTRACT_RE = re.compile(r"```(\w*)\n([\s\S]*?)```")
# 시스템 블록 전체 제거 (태그 + 내용)
_SYSTEM_BLOCK_RE = re.compile(
    r"<(system-reminder|command-name|command-message|command-args"
    r"|local-command-stdout|local-command-caveat|EXTREMELY_IMPORTANT"
    r"|session-restore|antml:[\w:]+)>[\s\S]*?</\1>",
    re.IGNORECASE,
)
# 남은 HTML/XML 태그 제거
_TAG_RE = re.compile(r"<[^>]+>")
# 의미 없는 짧은 턴 필터
_SKIP_PATTERNS = [
    r"^\[Request interrupted",
    r"^확인합니다",
    r"^진행하겠습니다",
    r"^계속하겠습니다",
    r"^실패한 것입니다",
    # 스킬/시스템 확장 내용
    r"^# /\w+",
    r"^## 실행 단계",
    r"^### Step \d+",
]
_SKIP_RE = re.compile("|".join(_SKIP_PATTERNS))

# 짧은 assistant 상태 메시지 (80자 미만일 때만 적용)
_SHORT_OP_RE = re.compile(
    r"하겠습니다\.?\s*$|완료되었습니다|실패합니다|변경 완료"
)

# search_text 최대 길이 (코드 제거 후)
_MAX_SEARCH_TEXT_LEN = 1000
_MAX_CONTENT_LEN = _MAX_SEARCH_TEXT_LEN  # pre-v1.0.12 compatibility


def _extract_text(content: str | list[dict]) -> str:
    """content 필드에서 텍스트만 추출."""
    if isinstance(content, str):
        return content
    text_parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text_parts.append(block["text"])
    return "\n".join(text_parts)


def _make_raw_text(text: str) -> str:
    """원문 보존용 텍스트: 시스템 태그만 제거하고 코드 블록은 유지."""
    cleaned = _SYSTEM_BLOCK_RE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _make_search_text(text: str, role: str) -> str:
    """검색 인덱싱용 텍스트: 코드 블록 제거 + 1000자 cap."""
    # 코드 블록 제거
    cleaned = _CODE_BLOCK_RE.sub("", text)
    # 시스템 블록 전체 제거 (태그 + 내용)
    cleaned = _SYSTEM_BLOCK_RE.sub("", cleaned)
    # 남은 HTML/XML 태그 제거
    cleaned = _TAG_RE.sub("", cleaned)
    # 연속 공백/줄바꿈 정리
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    # assistant 응답은 search_text만 길이 제한
    if role == "assistant" and len(cleaned) > _MAX_SEARCH_TEXT_LEN:
        cleaned = cleaned[:_MAX_SEARCH_TEXT_LEN]
    return cleaned


def _clean_content(text: str, role: str) -> str:
    """Deprecated compatibility wrapper for pre-v1.0.12 tests/callers."""
    return _make_search_text(text, role)


def _extract_code_blocks(text: str) -> list[dict[str, str]]:
    """코드블록을 추출하여 {language, code} 리스트로 반환."""
    blocks: list[dict[str, str]] = []
    for match in _CODE_BLOCK_EXTRACT_RE.finditer(text):
        lang = match.group(1) or "unknown"
        code = match.group(2).strip()
        if len(code) >= 10:  # 너무 짧은 코드는 무시
            blocks.append({"language": lang, "code": code})
    return blocks


def _is_meaningful(text: str, role: str = "") -> bool:
    """의미 있는 턴인지 판단."""
    if len(text) < 5:
        return False
    if _SKIP_RE.search(text):
        return False
    # 짧은 assistant 상태 메시지 필터
    if role == "assistant" and len(text) < 80 and _SHORT_OP_RE.search(text):
        return False
    return True


def parse_jsonl(file_path: Path) -> list[Turn]:
    """Claude Code JSONL 대화 로그를 파싱하여 Turn 리스트로 변환."""
    turns: list[Turn] = []
    if not file_path.exists() or file_path.stat().st_size == 0:
        return turns

    with file_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("type") not in _ALLOWED_TYPES:
                continue
            msg = obj.get("message", {})
            role = msg.get("role", "")
            raw_content = msg.get("content", "")
            text = _extract_text(raw_content)
            if not text:
                continue
            code_blocks = _extract_code_blocks(text)
            raw_text = _make_raw_text(text)
            search_text = _make_search_text(text, role)
            if not search_text and code_blocks:
                search_text = raw_text[:_MAX_SEARCH_TEXT_LEN]
            if _is_meaningful(search_text, role=role) or code_blocks:
                turns.append(
                    Turn(
                        role=role,
                        raw_text=raw_text,
                        search_text=search_text,
                        code_snippets=code_blocks,
                    )
                )
    return turns


def parse_session_dir(session_dir: Path) -> dict[str, list[Turn]]:
    """디렉토리 내 모든 JSONL 세션 파일을 재귀적으로 파싱."""
    results: dict[str, list[Turn]] = {}
    for jsonl_file in sorted(session_dir.rglob("*.jsonl")):
        session_id = jsonl_file.stem
        results[session_id] = parse_jsonl(jsonl_file)
    return results


def parse_session_meta(file_path: Path) -> SessionMeta | None:
    """JSONL 파일에서 세션 메타데이터를 추출."""
    if not file_path.exists() or file_path.stat().st_size == 0:
        return None

    session_id: str | None = None
    cwd: str | None = None
    git_branch: str | None = None
    started_at: datetime | None = None

    with file_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if session_id is None:
                session_id = obj.get("sessionId")
            if cwd is None:
                cwd = obj.get("cwd")
            if git_branch is None:
                git_branch = obj.get("gitBranch")
            if started_at is None:
                ts = obj.get("timestamp")
                if ts:
                    started_at = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if session_id and cwd and git_branch and started_at:
                break

    if not (session_id and cwd and git_branch and started_at):
        return None

    project = Path(cwd).name
    return SessionMeta(
        session_id=session_id,
        project=project,
        project_path=cwd,
        git_branch=git_branch,
        started_at=started_at,
    )


# ---------------------------------------------------------------------------
# SessionParser Protocol + 구현체
# ---------------------------------------------------------------------------

class SessionParser(Protocol):
    """대화 로그 파서 공통 인터페이스."""

    @property
    def source(self) -> str: ...
    def can_parse(self, file_path: Path) -> bool: ...
    def parse_turns(self, file_path: Path) -> list[Turn]: ...
    def parse_meta(self, file_path: Path) -> SessionMeta | None: ...
    def discover_sessions(self, directory: Path) -> dict[str, Path]: ...


class ClaudeCodeParser:
    """Claude Code JSONL 대화 로그 파서."""

    @property
    def source(self) -> str:
        return "claude-code"

    def can_parse(self, file_path: Path) -> bool:
        if file_path.suffix != ".jsonl":
            return False
        try:
            with file_path.open("r", encoding="utf-8") as f:
                first_line = f.readline().strip()
                if not first_line:
                    return False
                obj = json.loads(first_line)
                return "sessionId" in obj or obj.get("type") in _ALLOWED_TYPES
        except (json.JSONDecodeError, OSError):
            return False

    def parse_turns(self, file_path: Path) -> list[Turn]:
        turns = parse_jsonl(file_path)
        for t in turns:
            t.source = self.source
        return turns

    def parse_meta(self, file_path: Path) -> SessionMeta | None:
        meta = parse_session_meta(file_path)
        if meta:
            meta.source = self.source
        return meta

    def discover_sessions(self, directory: Path) -> dict[str, Path]:
        return {f.stem: f for f in sorted(directory.rglob("*.jsonl")) if self.can_parse(f)}


# Antigravity (agy) 트랜스크립트 파싱 상수
_AGY_STEP_TYPES: set[str] = {
    "USER_INPUT",
    "PLANNER_RESPONSE",
    "GENERIC",
    "SYSTEM_MESSAGE",
    "ERROR_MESSAGE",
    "CHECKPOINT",
}
_AGY_SOURCES: set[str] = {"USER_EXPLICIT", "MODEL", "SYSTEM"}
_AGY_TURN_ROLE_MAP: dict[str, str] = {
    "USER_INPUT": "user",
    "PLANNER_RESPONSE": "assistant",
}
_AGY_STRIP_BLOCK_RE = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_AGY_USER_REQUEST_TAG_RE = re.compile(r"</?USER_REQUEST>", re.IGNORECASE)


def _clean_agy_text(text: str, role: str) -> str:
    """Antigravity USER_INPUT의 메타데이터/래퍼 태그를 제거."""
    if role != "user":
        return text
    cleaned = _AGY_STRIP_BLOCK_RE.sub("", text)
    cleaned = _AGY_USER_REQUEST_TAG_RE.sub("", cleaned)
    return cleaned.strip()


def _resolve_agy_transcript_path(file_path: Path) -> Path:
    """compact transcript.jsonl 대신 형제 transcript_full.jsonl이 있으면 우선 사용."""
    if file_path.name == "transcript.jsonl":
        full_path = file_path.with_name("transcript_full.jsonl")
        try:
            if full_path.is_file() and full_path.stat().st_size > 0:
                return full_path
        except OSError:
            pass
    return file_path


def _extract_agy_session_id(file_path: Path) -> str:
    """Antigravity transcript 경로에서 conversation ID를 추출."""
    if file_path.stem in ("transcript", "transcript_full"):
        parents = file_path.parents
        if (
            len(parents) >= 3
            and file_path.parent.name == "logs"
            and parents[1].name == ".system_generated"
            and parents[2].name
        ):
            return parents[2].name
        if file_path.parent.name and file_path.parent.name not in (
            "/",
            ".",
            "logs",
            ".system_generated",
        ):
            return file_path.parent.name
    return file_path.stem


def _find_agy_summaries_db(file_path: Path) -> Path | None:
    """트랜스크립트 상위 디렉토리에서 conversation_summaries.db 탐색."""
    for parent in list(file_path.parents)[:6]:
        candidate = parent / "conversation_summaries.db"
        if candidate.is_file():
            return candidate
    return None


def _lookup_agy_workspace(file_path: Path, session_id: str) -> tuple[str, str]:
    """conversation_summaries.db에서 (project, project_path) 메타데이터 조회."""
    db_path = _find_agy_summaries_db(file_path)
    if db_path is None:
        return "", ""

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute(
                "SELECT workspace_uris FROM conversation_summaries "
                "WHERE conversation_id = ? LIMIT 1",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return "", ""

    if not row or not row[0]:
        return "", ""

    try:
        uris = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return "", ""

    if not isinstance(uris, list):
        return "", ""

    for uri in uris:
        if not isinstance(uri, str) or not uri.strip():
            continue
        if uri.startswith("file://"):
            decoded = unquote(urlparse(uri).path).rstrip("/")
        else:
            decoded = uri.strip().rstrip("/")
        if decoded:
            return Path(decoded).name, decoded

    return "", ""


class AgyParser:
    """Antigravity (agy) JSONL 대화 로그 파서."""

    @property
    def source(self) -> str:
        return "agy"

    def can_parse(self, file_path: Path) -> bool:
        if file_path.suffix != ".jsonl":
            return False
        try:
            checked = 0
            with file_path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    checked += 1
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        return False
                    if "message" in obj or "sessionId" in obj:
                        return False
                    obj_type = obj.get("type", "")
                    if obj_type in ("session_meta", "event_msg"):
                        return False
                    if obj_type in _AGY_STEP_TYPES and (
                        "step_index" in obj or obj.get("source") in _AGY_SOURCES
                    ):
                        return True
                    if checked >= 10:
                        break
            return False
        except (json.JSONDecodeError, OSError):
            return False

    def parse_turns(self, file_path: Path) -> list[Turn]:
        target = _resolve_agy_transcript_path(file_path)
        turns: list[Turn] = []
        if not target.exists() or target.stat().st_size == 0:
            return turns

        try:
            with target.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue

                    role = _AGY_TURN_ROLE_MAP.get(obj.get("type", ""))
                    if role is None:
                        continue

                    raw_content = obj.get("content", "")
                    if not isinstance(raw_content, str) or not raw_content:
                        continue

                    text = _clean_agy_text(raw_content, role)
                    if not text:
                        continue

                    code_blocks = _extract_code_blocks(text)
                    raw_text = _make_raw_text(text)
                    search_text = _make_search_text(text, role)
                    if not search_text and code_blocks:
                        search_text = raw_text[:_MAX_SEARCH_TEXT_LEN]
                    if _is_meaningful(search_text, role=role) or code_blocks:
                        timestamp: datetime | None = None
                        ts_str = obj.get("created_at")
                        if isinstance(ts_str, str) and ts_str:
                            try:
                                timestamp = datetime.fromisoformat(
                                    ts_str.replace("Z", "+00:00")
                                )
                            except ValueError:
                                timestamp = None
                        turns.append(
                            Turn(
                                role=role,
                                raw_text=raw_text,
                                search_text=search_text,
                                timestamp=timestamp,
                                source=self.source,
                                code_snippets=code_blocks,
                            )
                        )
        except OSError:
            pass

        return turns

    def parse_meta(self, file_path: Path) -> SessionMeta | None:
        target = _resolve_agy_transcript_path(file_path)
        if not target.exists() or target.stat().st_size == 0:
            return None

        turns = self.parse_turns(file_path)
        if not turns:
            return None

        started_at: datetime | None = None
        try:
            with target.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ts_str = obj.get("created_at")
                    if isinstance(ts_str, str) and ts_str:
                        try:
                            started_at = datetime.fromisoformat(
                                ts_str.replace("Z", "+00:00")
                            )
                            break
                        except ValueError:
                            continue
        except OSError:
            return None

        if started_at is None:
            started_at = datetime.now(timezone.utc)

        session_id = _extract_agy_session_id(file_path)
        project, project_path = _lookup_agy_workspace(file_path, session_id)

        return SessionMeta(
            session_id=session_id,
            project=project,
            project_path=project_path,
            git_branch="",
            started_at=started_at,
            turn_count=len(turns),
            source=self.source,
        )

    def discover_sessions(self, directory: Path) -> dict[str, Path]:
        results: dict[str, Path] = {}
        antigravity_candidates = sorted(
            directory.glob("antigravity*/brain/*/.system_generated/logs/transcript*.jsonl")
        )
        candidates = antigravity_candidates or sorted(directory.rglob("*.jsonl"))
        for f in candidates:
            if not f.is_file() or not self.can_parse(f):
                continue
            sid = _extract_agy_session_id(f)
            existing = results.get(sid)
            if existing is not None:
                if f.name == "transcript_full.jsonl" and existing.name != "transcript_full.jsonl":
                    results[sid] = f
                continue
            results[sid] = _resolve_agy_transcript_path(f)
        return results


_CODEX_EVENT_ROLE_MAP: dict[str, str] = {
    "user_message": "user",
    "agent_message": "assistant",
}


class CodexCliParser:
    """OpenAI Codex CLI 롤아웃 JSONL 파서."""

    @property
    def source(self) -> str:
        return "codex-cli"

    def can_parse(self, file_path: Path) -> bool:
        if file_path.suffix != ".jsonl":
            return False
        try:
            with file_path.open("r", encoding="utf-8") as f:
                first_line = f.readline().strip()
                if not first_line:
                    return False
                obj = json.loads(first_line)
                if obj.get("type") == "session_meta" and "payload" in obj:
                    return True
                if obj.get("type") == "event_msg" and "payload" in obj:
                    return True
            return False
        except (json.JSONDecodeError, OSError):
            return False

    def parse_turns(self, file_path: Path) -> list[Turn]:
        turns: list[Turn] = []
        if not file_path.exists() or file_path.stat().st_size == 0:
            return turns
        with file_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("type") != "event_msg":
                    continue
                payload = obj.get("payload", {})
                event_type = payload.get("type", "")
                role = _CODEX_EVENT_ROLE_MAP.get(event_type)
                if role is None:
                    continue
                text = payload.get("message", "")
                if not isinstance(text, str) or not text:
                    continue
                code_blocks = _extract_code_blocks(text)
                raw_text = _make_raw_text(text)
                search_text = _make_search_text(text, role)
                if not search_text and code_blocks:
                    search_text = raw_text[:_MAX_SEARCH_TEXT_LEN]
                if _is_meaningful(search_text, role=role) or code_blocks:
                    timestamp: datetime | None = None
                    ts_str = obj.get("timestamp")
                    if ts_str:
                        try:
                            timestamp = datetime.fromisoformat(
                                ts_str.replace("Z", "+00:00")
                            )
                        except ValueError:
                            timestamp = None
                    turns.append(
                        Turn(
                            role=role,
                            raw_text=raw_text,
                            search_text=search_text,
                            timestamp=timestamp,
                            source=self.source,
                            code_snippets=code_blocks,
                        )
                    )
        return turns

    def parse_meta(self, file_path: Path) -> SessionMeta | None:
        if not file_path.exists() or file_path.stat().st_size == 0:
            return None
        session_id: str | None = None
        cwd: str | None = None
        git_branch: str = ""
        started_at: datetime | None = None
        try:
            with file_path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    if obj.get("type") == "session_meta":
                        payload = obj.get("payload", {})
                        session_id = payload.get("id")
                        cwd = payload.get("cwd")
                        git_info = payload.get("git") or {}
                        git_branch = git_info.get("branch", "")
                        ts_str = payload.get("timestamp") or obj.get("timestamp")
                        if ts_str:
                            try:
                                started_at = datetime.fromisoformat(
                                    ts_str.replace("Z", "+00:00")
                                )
                            except ValueError:
                                pass
                        break
        except (json.JSONDecodeError, OSError):
            return None

        if not session_id:
            session_id = file_path.stem
        if not started_at:
            started_at = datetime.now(timezone.utc)

        project = Path(cwd).name if cwd else ""
        turns = self.parse_turns(file_path)
        return SessionMeta(
            session_id=session_id,
            project=project,
            project_path=cwd or "",
            git_branch=git_branch,
            started_at=started_at,
            turn_count=len(turns),
            source=self.source,
        )

    def discover_sessions(self, directory: Path) -> dict[str, Path]:
        results: dict[str, Path] = {}
        for f in sorted(directory.rglob("*.jsonl")):
            if self.can_parse(f):
                results[f.stem] = f
        return results


_PARSERS: list[SessionParser] = [CodexCliParser(), AgyParser(), ClaudeCodeParser()]


def detect_parser(file_path: Path) -> SessionParser | None:
    """파일을 분석하여 적합한 파서를 자동 감지."""
    for parser in _PARSERS:
        if parser.can_parse(file_path):
            return parser
    return None


def resolve_session_id(file_path: Path, meta: SessionMeta | None = None) -> str:
    """트랜스크립트 경로와 메타데이터에서 안정적인 session_id를 결정."""
    if file_path.stem in ("transcript", "transcript_full"):
        if meta is not None and meta.session_id:
            return meta.session_id
        return _extract_agy_session_id(file_path)
    return file_path.stem
