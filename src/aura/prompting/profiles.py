"""Persistent user and isolated project profile management with privacy safeguards."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from aura.prompting.exceptions import ProfileValidationError

logger = logging.getLogger(__name__)

HISTORICAL_SEED_VERIFIED_AT = "2026-12 (previously recorded baseline)"


class ProfileCategory(StrEnum):
    """Structured categories for selective user-profile retrieval."""

    IDENTITY = "identity"
    EDUCATION = "education"
    CAREER_GOALS = "career_goals"
    UPSC_GOALS = "upsc_goals"
    TECHNICAL_INTERESTS = "technical_interests"
    LEARNING_PREFERENCES = "learning_preferences"
    PROGRAMMING_PREFERENCES = "programming_preferences"
    ACADEMIC_PREFERENCES = "academic_preferences"
    COMMUNICATION = "communication"
    DEV_ENVIRONMENT = "dev_environment"


class ProfileSource(StrEnum):
    """Provenance of a stored profile or project attribute."""

    SEED_HISTORICAL = "seed_historical"
    USER_EXPLICIT = "user_explicit"
    INFERRED = "inferred"


class ProfileSensitivity(StrEnum):
    """Privacy classification controlling storage and prompt exposure."""

    PUBLIC = "public"
    PERSONAL = "personal"
    RESTRICTED = "restricted"


_FORBIDDEN_KEY_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "api_key",
    "apikey",
    "secret",
    "access_token",
    "refresh_token",
    "auth_token",
    "bearer",
    "private_key",
    "credential",
    "credit_card",
    "cvv",
    "ssn",
    "aadhaar",
    "pan_number",
    "otp",
)

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def _infer_value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    raise ProfileValidationError(f"Unsupported profile value type: {type(value).__name__}")


def _validate_no_credentials(key: str, value: Any, sensitivity: ProfileSensitivity) -> None:
    if sensitivity == ProfileSensitivity.RESTRICTED:
        raise ProfileValidationError(
            f"Refusing to persist restricted/sensitive entry '{key}' in ordinary profile memory."
        )
    lowered_key = key.strip().lower()
    for token in _FORBIDDEN_KEY_TOKENS:
        if token in lowered_key:
            raise ProfileValidationError(
                f"Credentials or sensitive identifiers ('{key}') are forbidden in profile storage."
            )
    serialized = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    for pattern in _SECRET_VALUE_PATTERNS:
        if pattern.search(serialized):
            raise ProfileValidationError(
                f"Detected secret/token pattern in profile value for '{key}'; storage blocked."
            )


class UserProfileEntry(BaseModel):
    """Single provenance-tracked user profile field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: str = Field(min_length=1, max_length=160)
    category: ProfileCategory
    key: str = Field(min_length=1, max_length=100)
    value: Any
    value_type: str = Field(min_length=1, max_length=32)
    source: ProfileSource = ProfileSource.USER_EXPLICIT
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    user_confirmed: bool = False
    sensitivity: ProfileSensitivity = ProfileSensitivity.PERSONAL
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_verified_at: str | None = Field(default=None, max_length=80)

    @field_validator("key")
    @classmethod
    def _clean_key(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Profile key must not be empty.")
        return cleaned


class ProfileUpdateResult(BaseModel):
    """Outcome of attempting to create or update a user profile field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    applied: bool
    created: bool = False
    conflict: bool = False
    conflict_reason: str | None = None
    entry: UserProfileEntry


class ProjectProfile(BaseModel):
    """Strictly isolated metadata for a software engineering project."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=120)
    root_path: str = Field(min_length=1, max_length=300)
    project_type: str = Field(min_length=1, max_length=160)
    summary: str = Field(min_length=1, max_length=1000)
    principles: tuple[str, ...] = ()
    architecture_notes: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    source: ProfileSource = ProfileSource.SEED_HISTORICAL
    user_confirmed: bool = False
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_verified_at: str | None = Field(default=None, max_length=80)


class UserProfileStore:
    """SQLite persistence backing UserProfileEntry and ProjectProfile records."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path
        self._memory_conn: sqlite3.Connection | None = None
        if db_path is None:
            self._memory_conn = sqlite3.connect(":memory:")
            self._memory_conn.row_factory = sqlite3.Row
        else:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self) -> tuple[sqlite3.Connection, bool]:
        if self._memory_conn is not None:
            return self._memory_conn, False
        if self._db_path is None:
            raise ProfileValidationError("Database path is not configured.")
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn, True

    def close(self) -> None:
        """Close the in-memory SQLite connection if present."""
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    def _ensure_schema(self) -> None:
        conn, should_close = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS user_profile_entries (
                    profile_id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    entry_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    value_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    user_confirmed INTEGER NOT NULL,
                    sensitivity TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_verified_at TEXT,
                    UNIQUE(category, entry_key)
                );
                CREATE INDEX IF NOT EXISTS ix_user_profile_category
                    ON user_profile_entries(category, entry_key);

                CREATE TABLE IF NOT EXISTS project_profiles (
                    project_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    root_path TEXT NOT NULL,
                    project_type TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    principles_json TEXT NOT NULL,
                    architecture_notes_json TEXT NOT NULL,
                    constraints_json TEXT NOT NULL,
                    keywords_json TEXT NOT NULL,
                    source TEXT NOT NULL,
                    user_confirmed INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_verified_at TEXT
                );
                """
            )
            conn.commit()
        finally:
            if should_close:
                conn.close()

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> UserProfileEntry:
        return UserProfileEntry(
            profile_id=str(row["profile_id"]),
            category=ProfileCategory(str(row["category"])),
            key=str(row["entry_key"]),
            value=json.loads(str(row["value_json"])),
            value_type=str(row["value_type"]),
            source=ProfileSource(str(row["source"])),
            confidence=float(row["confidence"]),
            user_confirmed=bool(row["user_confirmed"]),
            sensitivity=ProfileSensitivity(str(row["sensitivity"])),
            version=int(row["version"]),
            created_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
            last_verified_at=row["last_verified_at"],
        )

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> ProjectProfile:
        return ProjectProfile(
            project_id=str(row["project_id"]),
            name=str(row["name"]),
            root_path=str(row["root_path"]),
            project_type=str(row["project_type"]),
            summary=str(row["summary"]),
            principles=tuple(json.loads(str(row["principles_json"]))),
            architecture_notes=tuple(json.loads(str(row["architecture_notes_json"]))),
            constraints=tuple(json.loads(str(row["constraints_json"]))),
            keywords=tuple(json.loads(str(row["keywords_json"]))),
            source=ProfileSource(str(row["source"])),
            user_confirmed=bool(row["user_confirmed"]),
            version=int(row["version"]),
            created_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
            last_verified_at=row["last_verified_at"],
        )

    def get_entry(self, category: ProfileCategory, key: str) -> UserProfileEntry | None:
        conn, should_close = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM user_profile_entries WHERE category = ? AND entry_key = ?",
                (category.value, key),
            ).fetchone()
            return self._row_to_entry(row) if row is not None else None
        finally:
            if should_close:
                conn.close()

    def list_entries(
        self,
        categories: Sequence[ProfileCategory] | None = None,
    ) -> tuple[UserProfileEntry, ...]:
        conn, should_close = self._connect()
        try:
            if categories:
                placeholders = ",".join("?" for _ in categories)
                sql = (
                    f"SELECT * FROM user_profile_entries "
                    f"WHERE category IN ({placeholders}) ORDER BY category, entry_key"
                )
                rows = conn.execute(sql, [c.value for c in categories]).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM user_profile_entries ORDER BY category, entry_key"
                ).fetchall()
            return tuple(self._row_to_entry(row) for row in rows)
        finally:
            if should_close:
                conn.close()

    def save_entry(self, entry: UserProfileEntry) -> None:
        conn, should_close = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO user_profile_entries (
                    profile_id, category, entry_key, value_json, value_type,
                    source, confidence, user_confirmed, sensitivity, version,
                    created_at, updated_at, last_verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(category, entry_key) DO UPDATE SET
                    value_json = excluded.value_json,
                    value_type = excluded.value_type,
                    source = excluded.source,
                    confidence = excluded.confidence,
                    user_confirmed = excluded.user_confirmed,
                    sensitivity = excluded.sensitivity,
                    version = excluded.version,
                    updated_at = excluded.updated_at,
                    last_verified_at = excluded.last_verified_at
                """,
                (
                    entry.profile_id,
                    entry.category.value,
                    entry.key,
                    json.dumps(entry.value, sort_keys=True),
                    entry.value_type,
                    entry.source.value,
                    entry.confidence,
                    1 if entry.user_confirmed else 0,
                    entry.sensitivity.value,
                    entry.version,
                    entry.created_at.isoformat(),
                    entry.updated_at.isoformat(),
                    entry.last_verified_at,
                ),
            )
            conn.commit()
        finally:
            if should_close:
                conn.close()

    def delete_entry(self, category: ProfileCategory, key: str) -> bool:
        conn, should_close = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM user_profile_entries WHERE category = ? AND entry_key = ?",
                (category.value, key),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            if should_close:
                conn.close()

    def get_project(self, project_id: str) -> ProjectProfile | None:
        conn, should_close = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM project_profiles WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return self._row_to_project(row) if row is not None else None
        finally:
            if should_close:
                conn.close()

    def list_projects(self) -> tuple[ProjectProfile, ...]:
        conn, should_close = self._connect()
        try:
            rows = conn.execute("SELECT * FROM project_profiles ORDER BY project_id").fetchall()
            return tuple(self._row_to_project(row) for row in rows)
        finally:
            if should_close:
                conn.close()

    def save_project(self, project: ProjectProfile) -> None:
        conn, should_close = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO project_profiles (
                    project_id, name, root_path, project_type, summary,
                    principles_json, architecture_notes_json, constraints_json,
                    keywords_json, source, user_confirmed, version,
                    created_at, updated_at, last_verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = excluded.name,
                    root_path = excluded.root_path,
                    project_type = excluded.project_type,
                    summary = excluded.summary,
                    principles_json = excluded.principles_json,
                    architecture_notes_json = excluded.architecture_notes_json,
                    constraints_json = excluded.constraints_json,
                    keywords_json = excluded.keywords_json,
                    source = excluded.source,
                    user_confirmed = excluded.user_confirmed,
                    version = excluded.version,
                    updated_at = excluded.updated_at,
                    last_verified_at = excluded.last_verified_at
                """,
                (
                    project.project_id,
                    project.name,
                    project.root_path,
                    project.project_type,
                    project.summary,
                    json.dumps(list(project.principles)),
                    json.dumps(list(project.architecture_notes)),
                    json.dumps(list(project.constraints)),
                    json.dumps(list(project.keywords)),
                    project.source.value,
                    1 if project.user_confirmed else 0,
                    project.version,
                    project.created_at.isoformat(),
                    project.updated_at.isoformat(),
                    project.last_verified_at,
                ),
            )
            conn.commit()
        finally:
            if should_close:
                conn.close()

    def delete_project(self, project_id: str) -> bool:
        conn, should_close = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM project_profiles WHERE project_id = ?",
                (project_id,),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            if should_close:
                conn.close()


class UserProfileManager:
    """High-level manager for Aman's user profile and strictly isolated project profiles."""

    def __init__(
        self,
        store: UserProfileStore | None = None,
        *,
        db_path: Path | None = None,
        seed_defaults: bool = False,
    ) -> None:
        self._store = store or UserProfileStore(db_path=db_path)
        if seed_defaults:
            self.seed_aman_profile()
            self.seed_default_projects()

    def close(self) -> None:
        """Release underlying SQLite resources if any."""
        self._store.close()

    def upsert_entry(
        self,
        *,
        category: ProfileCategory,
        key: str,
        value: Any,
        source: ProfileSource = ProfileSource.USER_EXPLICIT,
        confidence: float = 1.0,
        user_confirmed: bool | None = None,
        sensitivity: ProfileSensitivity = ProfileSensitivity.PERSONAL,
        last_verified_at: str | None = None,
    ) -> ProfileUpdateResult:
        """Create or update a profile entry while protecting confirmed data from inference."""
        cleaned_key = key.strip()
        if not cleaned_key:
            raise ProfileValidationError("Profile key must not be empty.")
        value_type = _infer_value_type(value)
        _validate_no_credentials(cleaned_key, value, sensitivity)

        confirmed = (
            user_confirmed
            if user_confirmed is not None
            else (source == ProfileSource.USER_EXPLICIT)
        )
        existing = self._store.get_entry(category, cleaned_key)
        if existing is not None:
            if existing.user_confirmed and not confirmed:
                return ProfileUpdateResult(
                    applied=False,
                    created=False,
                    conflict=True,
                    conflict_reason=(
                        f"Refused to overwrite confirmed field '{category.value}.{cleaned_key}' "
                        f"with unconfirmed {source.value} data."
                    ),
                    entry=existing,
                )
            now = datetime.now(UTC)
            updated = UserProfileEntry(
                profile_id=existing.profile_id,
                category=category,
                key=cleaned_key,
                value=value,
                value_type=value_type,
                source=source,
                confidence=confidence,
                user_confirmed=confirmed,
                sensitivity=sensitivity,
                version=existing.version + 1,
                created_at=existing.created_at,
                updated_at=now,
                last_verified_at=last_verified_at
                or (now.date().isoformat() if confirmed else existing.last_verified_at),
            )
            self._store.save_entry(updated)
            return ProfileUpdateResult(applied=True, created=False, conflict=False, entry=updated)

        now = datetime.now(UTC)
        created = UserProfileEntry(
            profile_id=f"{category.value}:{cleaned_key}",
            category=category,
            key=cleaned_key,
            value=value,
            value_type=value_type,
            source=source,
            confidence=confidence,
            user_confirmed=confirmed,
            sensitivity=sensitivity,
            version=1,
            created_at=now,
            updated_at=now,
            last_verified_at=last_verified_at or (now.date().isoformat() if confirmed else None),
        )
        self._store.save_entry(created)
        return ProfileUpdateResult(applied=True, created=True, conflict=False, entry=created)

    def get_entry(self, category: ProfileCategory, key: str) -> UserProfileEntry | None:
        """Retrieve a single profile field."""
        return self._store.get_entry(category, key)

    def get_entries(
        self,
        categories: Sequence[ProfileCategory] | None = None,
    ) -> tuple[UserProfileEntry, ...]:
        """Retrieve profile entries, optionally scoped to specific categories."""
        return self._store.list_entries(categories=categories)

    def delete_entry(self, category: ProfileCategory, key: str) -> bool:
        """Delete a profile entry cleanly."""
        return self._store.delete_entry(category, key)

    def upsert_project(self, project: ProjectProfile) -> ProjectProfile:
        """Store or update an isolated project profile without overwriting confirmed records."""
        existing = self._store.get_project(project.project_id)
        now = datetime.now(UTC)
        if existing is not None:
            if existing.user_confirmed and not project.user_confirmed:
                return existing
            updated = project.model_copy(
                update={
                    "version": existing.version + 1,
                    "created_at": existing.created_at,
                    "updated_at": now,
                }
            )
            self._store.save_project(updated)
            return updated
        self._store.save_project(project)
        return project

    def get_project(self, project_id: str) -> ProjectProfile | None:
        """Retrieve one project profile by ID."""
        return self._store.get_project(project_id)

    def list_projects(self) -> tuple[ProjectProfile, ...]:
        """List all registered project profiles."""
        return self._store.list_projects()

    def delete_project(self, project_id: str) -> bool:
        """Delete a project profile by ID."""
        return self._store.delete_project(project_id)

    def detect_project_for_query(self, query: str) -> ProjectProfile | None:
        """Deterministically resolve the single matching project for a user query."""
        lowered = query.lower()
        scored: list[tuple[int, ProjectProfile]] = []
        for project in self._store.list_projects():
            hits = sum(1 for kw in project.keywords if kw.lower() in lowered)
            if hits > 0:
                scored.append((hits, project))
        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], item[1].project_id))
        return scored[0][1]

    def seed_aman_profile(self) -> int:
        """Seed initial historical Aman profile without overwriting existing confirmed fields."""
        seed_records: list[tuple[ProfileCategory, str, Any]] = [
            (ProfileCategory.IDENTITY, "preferred_name", "Aman"),
            (ProfileCategory.EDUCATION, "degree", "Bachelor of Technology (B.Tech)"),
            (ProfileCategory.EDUCATION, "branch", "Computer Science and Engineering (CSE Core)"),
            (
                ProfileCategory.EDUCATION,
                "branch_note",
                "CSE Core; do not restrict recommendations to a single specialization.",
            ),
            (
                ProfileCategory.EDUCATION,
                "institution",
                "IIMT College of Engineering, Greater Noida",
            ),
            (
                ProfileCategory.EDUCATION,
                "university",
                "Dr. A.P.J. Abdul Kalam Technical University (AKTU), Lucknow",
            ),
            (ProfileCategory.EDUCATION, "academic_session", "2026-27"),
            (ProfileCategory.EDUCATION, "last_recorded_semester", "Third semester"),
            (ProfileCategory.EDUCATION, "educational_medium", "English medium since Class 1"),
            (
                ProfileCategory.CAREER_GOALS,
                "primary_objective",
                "Become a strong, independent Computer Science engineer.",
            ),
            (
                ProfileCategory.CAREER_GOALS,
                "focus_areas",
                [
                    "Technical internships",
                    "Campus placements",
                    "Software engineering",
                    "Technical interviews",
                    "Independent programming",
                    "Competitive problem-solving",
                    "Production-quality projects",
                    "Software architecture & system design",
                ],
            ),
            (
                ProfileCategory.UPSC_GOALS,
                "parallel_interest",
                "UPSC preparation (keep strictly separate from engineering career guidance).",
            ),
            (
                ProfileCategory.TECHNICAL_INTERESTS,
                "languages",
                ["C", "C++", "Python"],
            ),
            (
                ProfileCategory.TECHNICAL_INTERESTS,
                "core_cs",
                [
                    "Data Structures and Algorithms",
                    "Object-Oriented Programming",
                    "DBMS & SQL",
                    "Operating Systems",
                    "Computer Networks",
                    "Computer Organization and Architecture",
                    "Discrete Structures and Logic",
                    "Software Engineering",
                ],
            ),
            (
                ProfileCategory.TECHNICAL_INTERESTS,
                "advanced_topics",
                [
                    "System Design",
                    "Backend Development",
                    "Cybersecurity",
                    "AI & Machine Learning",
                    "Cloud Computing & AWS",
                    "Local AI & LLMs",
                ],
            ),
            (
                ProfileCategory.LEARNING_PREFERENCES,
                "progression",
                "BEGINNER -> INTERMEDIATE -> ADVANCED -> PRACTICAL APPLICATION",
            ),
            (
                ProfileCategory.LEARNING_PREFERENCES,
                "teaching_method",
                [
                    "Teach from first principles; do not assume mastery.",
                    "Cover concept, why it exists, internal working, analogy, dry run, mistakes.",
                    "Use diagrams, tables, examples, memory hooks, and revision notes.",
                    "Accept 'skip' immediately when user asks to move on.",
                ],
            ),
            (
                ProfileCategory.COMMUNICATION,
                "language_style",
                "Simple English with accurate technical terms; occasional Hindi when clarifying.",
            ),
            (
                ProfileCategory.COMMUNICATION,
                "style_rules",
                "Answer first, avoid filler introductions, match detail level to complexity.",
            ),
            (
                ProfileCategory.PROGRAMMING_PREFERENCES,
                "dsa_primary_language",
                "Python (use C for coursework or when explicitly requested).",
            ),
            (
                ProfileCategory.PROGRAMMING_PREFERENCES,
                "problem_solving_workflow",
                (
                    "Hint-first unless complete solution is requested: understand -> hint -> "
                    "user attempt -> review -> debug -> edge cases -> time/space complexity -> "
                    "optimization."
                ),
            ),
            (
                ProfileCategory.ACADEMIC_PREFERENCES,
                "exam_context",
                (
                    "AKTU context: balance first-principles correctness with exam readiness "
                    "(definitions, diagrams, algorithms, examples, pros/cons, complexity, notes)."
                ),
            ),
            (
                ProfileCategory.DEV_ENVIRONMENT,
                "hardware",
                {
                    "os": "Windows 11",
                    "laptop": "ASUS Vivobook 16",
                    "cpu": "Intel Core i5-13420H",
                    "ram_gb": 16,
                    "gpu": "Intel integrated graphics (no dedicated NVIDIA GPU)",
                },
            ),
            (
                ProfileCategory.DEV_ENVIRONMENT,
                "tooling",
                [
                    "VS Code",
                    "Windows PowerShell (do not mix CMD/Bash syntax)",
                    "Git",
                    "Python",
                    "uv",
                    "pytest",
                    "Ollama",
                    "AWS CLI",
                    "MSYS2 GCC/G++",
                ],
            ),
        ]

        added = 0
        for category, key, value in seed_records:
            if self._store.get_entry(category, key) is not None:
                continue
            res = self.upsert_entry(
                category=category,
                key=key,
                value=value,
                source=ProfileSource.SEED_HISTORICAL,
                confidence=0.85,
                user_confirmed=False,
                sensitivity=ProfileSensitivity.PERSONAL,
                last_verified_at=HISTORICAL_SEED_VERIFIED_AT,
            )
            if res.created:
                added += 1
        return added

    def seed_default_projects(self) -> int:
        """Seed the AURA AI project profile if not already present."""
        defaults = (
            ProjectProfile(
                project_id="aura_ai",
                name="AURA AI (Autonomous Utility and Reasoning Assistant)",
                root_path=r"D:\AURA AI (Autonomous Utility and Reasoning Assistant)",
                project_type="Local-first Windows 11 desktop AI assistant (Python + PySide6)",
                summary=(
                    "Modular, event-driven desktop assistant using Ollama offline models, SQLite "
                    "with Alembic migrations, ToolRegistry, and deterministic PolicyEngine."
                ),
                principles=(
                    "Local-first & privacy-conscious",
                    "Modular, type-safe, testable, maintainable",
                    "Application-controlled security via PolicyEngine",
                    "Verify actual repository state rather than assuming historical state",
                ),
                architecture_notes=(
                    "PySide6 UI + EventBus + StateManager + SessionManager + DatabaseManager",
                    "AIProviderManager + ConversationEngine + MemoryService + KnowledgeService",
                    "ToolRegistry + PolicyEngine + ToolExecutor + AgentEngine + WorkflowEngine",
                ),
                constraints=(
                    (
                        "Keep repository, config, and architecture strictly isolated "
                        "from unrelated projects."
                    ),
                    "Prefer Windows PowerShell commands and uv/pytest/ruff workflows.",
                ),
                keywords=(
                    "aura",
                    "aura ai",
                    "aura-gui",
                    "pyside6",
                    "conversationengine",
                    "policyengine",
                    "reflex_router",
                    "main_window",
                    "systempromptmanager",
                ),
                source=ProfileSource.SEED_HISTORICAL,
                user_confirmed=False,
                last_verified_at=HISTORICAL_SEED_VERIFIED_AT,
            ),
        )
        added = 0
        for proj in defaults:
            if self._store.get_project(proj.project_id) is None:
                self._store.save_project(proj)
                added += 1
        return added
