"""SQLAlchemy models — the local mirror + knowledge base.

Design: one row per Plaud cloud file (``PlaudFile``), holding both the cloud
metadata we sync and the state of our own local processing. Derived artifacts
(transcript, summary, embedding chunks) hang off it. Audio bytes live on the
filesystem; everything else lives here.
"""

from __future__ import annotations

import enum
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column, relationship


def _now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Workspace(Base):
    """One private library. Every account owns exactly one; nothing is shared."""

    __tablename__ = "workspaces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), default="localplaud")
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("account_users.id", ondelete="SET NULL"), unique=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


@event.listens_for(Workspace.__table__, "after_create")
def _create_default_workspace(target, connection, **_kw) -> None:
    # Rows written before any account exists belong to the original workspace.
    connection.execute(target.insert().values(id=1, name="localplaud"))


class WorkspaceOwned:
    """Rows that belong to exactly one workspace.

    ``db.tenancy`` filters every ORM read and stamps every insert with the
    active workspace, so request handlers never see another account's rows.
    The server default only backfills rows that predate workspaces.
    """

    @declared_attr
    def workspace_id(cls) -> Mapped[int]:
        return mapped_column(
            Integer,
            ForeignKey("workspaces.id", ondelete="CASCADE"),
            index=getattr(cls, "__tablename__", None) in _INDEXED_WORKSPACE_TABLES,
            server_default="1",
        )


# Library roots queried directly by workspace; large child tables are reached
# through these, so their extra predicate never needs its own index.
_INDEXED_WORKSPACE_TABLES = {
    "plaud_files",
    "folders",
    "tags",
    "vocabulary_terms",
    "note_templates",
    "ask_threads",
    "user_notes",
    "knowledge_documents",
    "import_runs",
    "automation_rules",
    "notifications",
    "webhook_integrations",
    "email_integrations",
}


class AccountUser(Base):
    __tablename__ = "account_users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str | None] = mapped_column(Text)
    # ``owner`` administers the system; every ``member`` owns a private workspace.
    role: Mapped[str] = mapped_column(String(16), default="member")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # Unique nullable bootstrap slot prevents concurrent first-owner creation.
    owner_slot: Mapped[str | None] = mapped_column(String(16), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    __table_args__ = (
        CheckConstraint("role IN ('owner', 'member')"),
        CheckConstraint("status IN ('pending', 'active', 'disabled')"),
    )


class OAuthIdentity(Base):
    __tablename__ = "oauth_identities"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("account_users.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32), default="google")
    subject: Mapped[str] = mapped_column(String(255))
    __table_args__ = (UniqueConstraint("provider", "subject"), UniqueConstraint("provider", "user_id"))


class AuthTransaction(Base):
    __tablename__ = "auth_transactions"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    binding_hash: Mapped[str] = mapped_column(String(64))
    nonce: Mapped[str] = mapped_column(String(128))
    verifier: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("account_users.id"))
    session_id: Mapped[int | None] = mapped_column(Integer)
    next_path: Mapped[str] = mapped_column(String(2048), default="/")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class AndroidUploadApproval(Base):
    """System auth exchange; the issuing workspace is revalidated on claim."""

    __tablename__ = "android_upload_approvals"
    challenge_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[int] = mapped_column(Integer)
    session_binding: Mapped[str] = mapped_column(String(64))
    workspace_id: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    claimed: Mapped[bool] = mapped_column(default=False)


class AuthRateLimit(Base):
    __tablename__ = "auth_rate_limits"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class AccountAuditEvent(Base):
    __tablename__ = "account_audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(Integer)
    user_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(40))
    changes: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class BrowserSession(Base):
    """Revocable Web login session; the plaintext cookie is never stored."""

    __tablename__ = "browser_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("account_users.id"), index=True)
    auth_method: Mapped[str | None] = mapped_column(String(16))
    authenticated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_agent: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class FileStatus(enum.StrEnum):
    """Local lifecycle of a file, independent of the cloud's own flags."""

    discovered = "discovered"  # seen in the cloud listing, queued for download
    metadata_only = "metadata_only"  # visible locally; audio stays remote until requested
    downloading = "downloading"
    downloaded = "downloaded"  # audio on disk, pipeline not finished
    processing = "processing"
    partial = "partial"  # core transcript usable; one or more downstream stages degraded
    done = "done"  # pipeline complete
    error = "error"


recording_tags = Table(
    "recording_tags",
    Base.metadata,
    Column(
        "file_id", String(64), ForeignKey("plaud_files.id", ondelete="CASCADE"), primary_key=True
    ),
    Column(
        "tag_id", Integer, ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    ),
)


class Folder(WorkspaceOwned, Base):
    __tablename__ = "folders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80))
    color: Mapped[str | None] = mapped_column(String(64), default=None)
    execution_profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("execution_profiles.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    recordings: Mapped[list[PlaudFile]] = relationship(back_populates="folder")


class Tag(WorkspaceOwned, Base):
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80))
    color: Mapped[str | None] = mapped_column(String(64), default=None)
    # Category of the tag: "topic", "person", "org", or "custom" (user-made).
    # Auto-tagging fills topic/person/org; manual tags default to custom.
    kind: Mapped[str] = mapped_column(String(16), default="custom")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    recordings: Mapped[list[PlaudFile]] = relationship(
        secondary=recording_tags, back_populates="tags"
    )


class VocabularyTerm(WorkspaceOwned, Base):
    """A local, user-owned transcript correction rule.

    Rules are applied as immutable transcript revisions; raw provider output is
    never rewritten. ``language`` is optional and uses a BCP-47 prefix match.
    """

    __tablename__ = "vocabulary_terms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_text: Mapped[str] = mapped_column(String(300))
    replacement_text: Mapped[str] = mapped_column(String(300))
    language: Mapped[str | None] = mapped_column(String(24), default=None)
    case_sensitive: Mapped[bool] = mapped_column(default=False)
    enabled: Mapped[bool] = mapped_column(default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "source_text", "language", name="uq_vocabulary_source_language"
        ),
    )


class StageName(enum.StrEnum):
    convert = "convert"
    transcribe = "transcribe"
    align = "align"
    diarize = "diarize"
    # Retained for history written by the original explicit correction stage.
    # Correction now runs as transcript revision work, but deployed ledgers must
    # remain readable for acceptance reports and usage diagnostics.
    correct = "correct"
    summarize = "summarize"
    mind_map = "mind_map"
    outline = "outline"
    index = "index"


class StageStatus(enum.StrEnum):
    pending = "pending"
    running = "running"
    completed = "completed"
    degraded = "degraded"
    failed = "failed"
    skipped = "skipped"


class PlaudFile(WorkspaceOwned, Base):
    __tablename__ = "plaud_files"

    # Stable local id. In the original workspace it is Plaud's own file id;
    # other workspaces prefix it (see ``db.tenancy.local_file_id``) so two
    # accounts can never collide. The Plaud client translates at its boundary.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)

    # ---- Cloud metadata (from GET /file/simple/web) ----
    filename: Mapped[str] = mapped_column(String(512), default="")
    local_title: Mapped[str | None] = mapped_column(String(512), default=None)
    fullname: Mapped[str | None] = mapped_column(String(512), default=None)

    # Locally generated title (from the LLM summary), used only when the user
    # has not set a manual ``local_title``. Provenance is recorded so a generated
    # title is never mistaken for a user edit or a Plaud-provided name.
    generated_title: Mapped[str | None] = mapped_column(String(512), default=None)
    generated_title_provider: Mapped[str | None] = mapped_column(String(64), default=None)
    generated_title_model: Mapped[str | None] = mapped_column(String(128), default=None)
    generated_title_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # When auto-tagging last ran for this recording (gate so it runs once and
    # never re-adds a tag the user has since removed).
    auto_tagged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    filesize: Mapped[int | None] = mapped_column(BigInteger, default=None)
    file_md5: Mapped[str | None] = mapped_column(String(64), default=None)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, default=None)
    start_time_ms: Mapped[int | None] = mapped_column(BigInteger, default=None)
    end_time_ms: Mapped[int | None] = mapped_column(BigInteger, default=None)
    scene: Mapped[int | None] = mapped_column(Integer, default=None)
    is_trash: Mapped[bool] = mapped_column(default=False)

    # Change-detection: bump of version/version_ms means re-fetch.
    version: Mapped[int | None] = mapped_column(BigInteger, default=None)
    version_ms: Mapped[int | None] = mapped_column(BigInteger, default=None)
    edit_time: Mapped[int | None] = mapped_column(BigInteger, default=None)

    # Cloud's own processing flags — tells us whether Plaud already made a
    # transcript/summary we could reuse instead of recomputing.
    cloud_is_trans: Mapped[bool] = mapped_column(default=False)
    cloud_is_summary: Mapped[bool] = mapped_column(default=False)
    cloud_artifacts_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )

    # Full raw object as returned by the API, for anything we didn't model.
    raw: Mapped[dict] = mapped_column(JSON, default=dict)

    # ---- Local state ----
    status: Mapped[FileStatus] = mapped_column(
        Enum(FileStatus, native_enum=False, length=20), default=FileStatus.discovered
    )
    audio_path: Mapped[str | None] = mapped_column(String(1024), default=None)  # .opus
    wav_path: Mapped[str | None] = mapped_column(String(1024), default=None)  # converted
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    # Explicit user backfill can include recordings above the automatic length cap.
    process_overlong: Mapped[bool] = mapped_column(default=False)
    pipeline_retry_count: Mapped[int] = mapped_column(Integer, default=0)
    pipeline_next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, index=True
    )
    pipeline_last_failure_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    transcription_retry: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), default=None
    )
    processing_token: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    processing_lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, index=True
    )
    download_token: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    download_lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, index=True
    )
    origin: Mapped[str] = mapped_column(String(32), default="plaud", index=True)
    folder_id: Mapped[int | None] = mapped_column(
        ForeignKey("folders.id", ondelete="SET NULL"), default=None, index=True
    )
    note_template_key: Mapped[str | None] = mapped_column(String(64), default=None)
    # Per-recording Custom speech settings ({"language": "zh", "num_speakers": 3}
    # or {"min_speakers": 2, "max_speakers": 4}). Applied as the top resolution
    # layer on the next explicit ASR/diarize rerun; saving never touches artifacts.
    speech_overrides: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    transcripts: Mapped[list[Transcript]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
        order_by="Transcript.id",
    )
    summaries: Mapped[list[Summary]] = relationship(
        back_populates="file", cascade="all, delete-orphan"
    )
    chunks: Mapped[list[Chunk]] = relationship(
        back_populates="file", cascade="all, delete-orphan"
    )
    stage_runs: Mapped[list[StageRun]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
        order_by="StageRun.id",
    )
    speakers: Mapped[list[Speaker]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
        order_by="Speaker.id",
    )
    transcript_revisions: Mapped[list[TranscriptRevision]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
        order_by="TranscriptRevision.revision",
    )
    summary_revisions: Mapped[list[SummaryRevision]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
        order_by="SummaryRevision.revision",
    )
    user_notes: Mapped[list[UserNote]] = relationship(
        back_populates="file", cascade="all, delete-orphan", order_by="UserNote.id"
    )
    share_links: Mapped[list[ShareLink]] = relationship(
        back_populates="file", cascade="all, delete-orphan", order_by="ShareLink.created_at"
    )
    knowledge_documents: Mapped[list[KnowledgeDocument]] = relationship(
        back_populates="file", cascade="all, delete-orphan", order_by="KnowledgeDocument.id"
    )
    outlines: Mapped[list[Outline]] = relationship(
        back_populates="file", cascade="all, delete-orphan", order_by="Outline.revision"
    )
    folder: Mapped[Folder | None] = relationship(back_populates="recordings")
    tags: Mapped[list[Tag]] = relationship(
        secondary=recording_tags, back_populates="recordings", order_by="Tag.id"
    )

    @property
    def display_title(self) -> str:
        # Manual rename wins; then the locally generated title; then the
        # Plaud-provided filename; finally the id prefix as a last resort.
        return self.local_title or self.generated_title or self.filename or self.id[:12]

    @property
    def title_source(self) -> str:
        """Where ``display_title`` currently comes from: manual, generated,
        plaud, or id. Lets the UI label the title's provenance honestly."""
        if self.local_title:
            return "manual"
        if self.generated_title:
            return "generated"
        if self.filename:
            return "plaud"
        return "id"

    @property
    def local_transcript(self) -> Transcript | None:
        local = [row for row in self.transcripts if row.source == "local"]
        return local[-1] if local else None

    @property
    def plaud_transcript(self) -> Transcript | None:
        imported = [row for row in self.transcripts if row.source in {"cloud", "plaud"}]
        return imported[-1] if imported else None

    @property
    def transcript(self) -> Transcript | None:
        """Return the canonical transcript without hiding imported provenance.

        A locally generated transcript always wins. Plaud/cloud transcripts remain
        attached for migration or comparison and are returned only when no local
        result exists. Pipeline code applies the stricter configured artifact mode
        before deciding whether an existing transcript may be reused.
        """
        return self.local_transcript or self.plaud_transcript

    @transcript.setter
    def transcript(self, value: Transcript | None) -> None:
        """Compatibility setter for callers that assign one transcript."""
        self.transcripts = [] if value is None else [value]

    @property
    def corrected_transcript(self) -> TranscriptRevision | None:
        """Latest user-corrected revision, or ``None`` when no edits exist."""
        return self.transcript_revisions[-1] if self.transcript_revisions else None

    def corrected_transcript_for_source(self, source: str) -> TranscriptRevision | None:
        """Latest correction derived from the requested artifact source."""
        matches = [row for row in self.transcript_revisions if row.source == source]
        return matches[-1] if matches else None


class ShareLink(WorkspaceOwned, Base):
    """Revocable public read-only access to one recording."""

    __tablename__ = "share_links"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    file_id: Mapped[str] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), index=True
    )
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # Per-link content selection ({audio, transcript, notes, plaud_artifacts});
    # None means the defaults (everything local, no Plaud-imported artifacts).
    options: Mapped[dict | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    file: Mapped[PlaudFile] = relationship(back_populates="share_links")


class Transcript(WorkspaceOwned, Base):
    __tablename__ = "transcripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(ForeignKey("plaud_files.id", ondelete="CASCADE"))

    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    language: Mapped[str | None] = mapped_column(String(16), default=None)
    has_speakers: Mapped[bool] = mapped_column(default=False)
    source: Mapped[str] = mapped_column(String(16), default="local")  # local | cloud

    text: Mapped[str] = mapped_column(Text, default="")
    # Full segment list (with words/speakers/timestamps) as JSON — see
    # asr.base.Segment for the shape.
    segments: Mapped[list] = mapped_column(JSON, default=list)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    file: Mapped[PlaudFile] = relationship(back_populates="transcripts")


class Speaker(WorkspaceOwned, Base):
    """A stable per-recording speaker identity with an editable display name.

    ``key`` is the diarization label stored inside the transcript segment JSON
    (e.g. ``SPEAKER_00``) and never changes; ``display_name`` is what the user
    renames it to. ``None`` means "no custom name yet" — show the key.
    """

    __tablename__ = "speakers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(ForeignKey("plaud_files.id", ondelete="CASCADE"))

    key: Mapped[str] = mapped_column(String(64))
    display_name: Mapped[str | None] = mapped_column(String(128), default=None)
    # Last trusted diarization timeline used to reconcile run-local labels after
    # a rebuild. The key remains stable even when pyannote renumbers speakers.
    timeline: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    file: Mapped[PlaudFile] = relationship(back_populates="speakers")

    __table_args__ = (UniqueConstraint("file_id", "key", name="uq_speaker_file_key"),)


class TranscriptRevision(WorkspaceOwned, Base):
    """A non-destructive corrected transcript revision over immutable raw ASR.

    Each edit produces the next ``revision`` for the file; the latest revision
    is the corrected canonical transcript. ``base_transcript_id`` points at the
    raw ASR transcript the revision chain was built on and is nullable so user
    edits survive a re-run of ASR (the raw row may be replaced, edits stay).
    """

    __tablename__ = "transcript_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(ForeignKey("plaud_files.id", ondelete="CASCADE"))
    base_transcript_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("transcripts.id", ondelete="SET NULL"), default=None
    )

    revision: Mapped[int] = mapped_column(Integer, default=1)
    # Editing an imported Plaud transcript must retain cloud provenance.
    source: Mapped[str] = mapped_column(String(16), default="local")
    # Same shape as Transcript.segments (see asr.base.Segment).
    segments: Mapped[list] = mapped_column(JSON, default=list)
    text: Mapped[str] = mapped_column(Text, default="")
    has_speakers: Mapped[bool] = mapped_column(default=False)
    note: Mapped[str | None] = mapped_column(String(256), default=None)
    kind: Mapped[str] = mapped_column(String(32), default="user_edit")
    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    prompt_version: Mapped[str | None] = mapped_column(String(64), default=None)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    file: Mapped[PlaudFile] = relationship(back_populates="transcript_revisions")

    __table_args__ = (
        UniqueConstraint("file_id", "revision", name="uq_transcript_revision_file_revision"),
    )


class Summary(WorkspaceOwned, Base):
    __tablename__ = "summaries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(ForeignKey("plaud_files.id", ondelete="CASCADE"))

    # A file can have several notes under different templates (like Plaud's
    # multi-dimensional summaries).
    template: Mapped[str] = mapped_column(String(64), default="default")
    template_version: Mapped[int | None] = mapped_column(Integer, default=None)
    template_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    title: Mapped[str | None] = mapped_column(String(512), default=None)
    content_md: Mapped[str] = mapped_column(Text, default="")  # markdown
    llm_provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    source: Mapped[str] = mapped_column(String(16), default="local")  # local | cloud
    input_transcript_id: Mapped[int | None] = mapped_column(Integer, default=None)
    input_transcript_revision: Mapped[int | None] = mapped_column(Integer, default=None)
    input_transcript_source: Mapped[str | None] = mapped_column(String(16), default=None)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    # Set only by an explicit history restore; a fresh generation inserts a new
    # row, so it naturally clears back to NULL.
    restored_from_revision: Mapped[int | None] = mapped_column(Integer, default=None)

    file: Mapped[PlaudFile] = relationship(back_populates="summaries")
    knowledge_document: Mapped[KnowledgeDocument | None] = relationship(
        back_populates="summary", cascade="all, delete-orphan", single_parent=True
    )

    __table_args__ = (UniqueConstraint("file_id", "template", name="uq_summary_file_template"),)


class SummaryRevision(WorkspaceOwned, Base):
    """Immutable archived version of a generated note (one Summary output).

    Rows are written when a live Summary is displaced — by regeneration or by
    restoring an older version — never edited afterwards. Attribute names
    mirror ``Summary`` so snapshots copy field-for-field; the two explicit
    column names (``transcript_revision``, ``profile_snapshot``) preserve the
    pre-existing ``summary_revisions`` table layout in deployed libraries.
    """

    __tablename__ = "summary_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(ForeignKey("plaud_files.id", ondelete="CASCADE"))
    template: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer)
    title: Mapped[str | None] = mapped_column(String(512), default=None)
    content_md: Mapped[str] = mapped_column(Text, default="")
    llm_provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    source: Mapped[str] = mapped_column(String(16), default="local")
    template_version: Mapped[int | None] = mapped_column(Integer, default=None)
    template_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    input_transcript_id: Mapped[int | None] = mapped_column(Integer, default=None)
    input_transcript_revision: Mapped[int | None] = mapped_column(
        "transcript_revision", Integer, default=None
    )
    input_transcript_source: Mapped[str | None] = mapped_column(String(16), default=None)
    resolved_profile_snapshot: Mapped[dict] = mapped_column(
        "profile_snapshot", JSON, default=dict
    )
    # When the content was originally generated (copied from the live row).
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # When and why the version left the live slot.
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=_now
    )
    archive_reason: Mapped[str | None] = mapped_column(String(32), default=None)

    file: Mapped[PlaudFile] = relationship(back_populates="summary_revisions")

    __table_args__ = (
        UniqueConstraint(
            "file_id",
            "template",
            "revision",
            name="uq_summary_revision_file_template_revision",
        ),
    )


class Outline(WorkspaceOwned, Base):
    """One immutable generation of a recording's chapter outline.

    Every generation inserts the next ``revision``; the highest revision is the
    live outline and earlier rows remain as history. ``chapters`` is an ordered,
    contiguous list of ``{"start_ms", "end_ms", "title"}`` covering the whole
    canonical transcript. ``method`` distinguishes an LLM outline (``llm``) from
    the explicitly selected deterministic alternative (``time_slices``) so a
    time-sliced outline is never presented as an AI result.
    """

    __tablename__ = "outlines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), index=True
    )
    revision: Mapped[int] = mapped_column(Integer, default=1)
    chapters: Mapped[list] = mapped_column(JSON, default=list)
    method: Mapped[str] = mapped_column(String(32), default="llm")
    source: Mapped[str] = mapped_column(String(16), default="local")
    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    prompt_version: Mapped[str | None] = mapped_column(String(64), default=None)
    language: Mapped[str | None] = mapped_column(String(16), default=None)
    input_transcript_id: Mapped[int | None] = mapped_column(Integer, default=None)
    input_transcript_revision: Mapped[int | None] = mapped_column(Integer, default=None)
    input_transcript_source: Mapped[str | None] = mapped_column(String(16), default=None)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    # Local-only thumbs up/down; never sent anywhere.
    feedback: Mapped[str | None] = mapped_column(String(8), default=None)
    feedback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    file: Mapped[PlaudFile] = relationship(back_populates="outlines")

    __table_args__ = (UniqueConstraint("file_id", "revision", name="uq_outline_file_revision"),)


class NoteTemplate(WorkspaceOwned, Base):
    """Versioned, locally editable prompt used to generate structured notes."""

    __tablename__ = "note_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(80))
    system_prompt: Mapped[str] = mapped_column(Text)
    instructions: Mapped[str] = mapped_column(Text)
    # ``direct`` sends the stored prompt without localplaud's markdown wrapper.
    prompt_mode: Mapped[str] = mapped_column(String(16), default="structured")
    category: Mapped[str | None] = mapped_column(String(80), default=None)
    scenario: Mapped[str | None] = mapped_column(String(80), default=None)
    description: Mapped[str | None] = mapped_column(String(512), default=None)
    author: Mapped[str | None] = mapped_column(String(120), default=None)
    provenance: Mapped[str | None] = mapped_column(String(32), default=None)
    popularity: Mapped[int | None] = mapped_column(Integer, default=None)
    execution_profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("execution_profiles.id", ondelete="SET NULL"), default=None
    )
    is_builtin: Mapped[bool] = mapped_column(default=False)
    is_active: Mapped[bool] = mapped_column(default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "key", "version", name="uq_note_template_key_version"
        ),
    )


class AskThread(WorkspaceOwned, Base):
    __tablename__ = "ask_threads"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    file_id: Mapped[str | None] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), default=None, index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    retrieval_scope: Mapped[dict] = mapped_column(JSON, default=dict)
    request_token: Mapped[str | None] = mapped_column(String(64), default=None)
    request_lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    request_owner: Mapped[str | None] = mapped_column(String(32), default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    messages: Mapped[list[AskMessage]] = relationship(
        back_populates="thread",
        cascade="all, delete-orphan",
        order_by="AskMessage.id",
    )


class AskMessage(WorkspaceOwned, Base):
    __tablename__ = "ask_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(
        ForeignKey("ask_threads.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    sources: Mapped[list] = mapped_column(JSON, default=list)
    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    skill_key: Mapped[str | None] = mapped_column(String(64), default=None)
    skill_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    thread: Mapped[AskThread] = relationship(back_populates="messages")


class UserNote(WorkspaceOwned, Base):
    __tablename__ = "user_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str | None] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), default=None, index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    content_md: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(String(32), default="manual")
    ask_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("ask_messages.id", ondelete="SET NULL"), unique=True, default=None
    )
    source_summary_id: Mapped[int | None] = mapped_column(
        ForeignKey("summaries.id", ondelete="SET NULL"), unique=True, default=None
    )
    # Immutable copy-time provenance (template, model, creation time, content
    # fingerprint). source_summary_id tracks the live output slot, which a
    # history restore rewrites in place; this records which version was copied.
    source_summary_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    citations: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    file: Mapped[PlaudFile | None] = relationship(back_populates="user_notes")
    revisions: Mapped[list[UserNoteRevision]] = relationship(
        back_populates="note",
        cascade="all, delete-orphan",
        order_by="UserNoteRevision.version",
    )
    knowledge_document: Mapped[KnowledgeDocument | None] = relationship(
        back_populates="user_note", cascade="all, delete-orphan", single_parent=True
    )


class UserNoteRevision(WorkspaceOwned, Base):
    """Immutable title/body snapshot displaced from an editable UserNote."""

    __tablename__ = "user_note_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    note_id: Mapped[int] = mapped_column(
        ForeignKey("user_notes.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(200))
    content_md: Mapped[str] = mapped_column(Text)
    content_preview: Mapped[str] = mapped_column(String(240), default="", server_default="")
    archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    note: Mapped[UserNote] = relationship(back_populates="revisions")

    __table_args__ = (
        UniqueConstraint("note_id", "version", name="uq_user_note_revision_note_version"),
    )


class KnowledgeDocument(WorkspaceOwned, Base):
    """Durable indexing state for one current note artifact."""

    __tablename__ = "knowledge_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32))
    file_id: Mapped[str | None] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), default=None, index=True
    )
    summary_id: Mapped[int | None] = mapped_column(
        ForeignKey("summaries.id", ondelete="CASCADE"), default=None
    )
    user_note_id: Mapped[int | None] = mapped_column(
        ForeignKey("user_notes.id", ondelete="CASCADE"), default=None
    )
    artifact_version: Mapped[int | None] = mapped_column(Integer, default=None)
    content_sha256: Mapped[str] = mapped_column(String(64))
    generation: Mapped[str] = mapped_column(String(64))

    status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lease_token: Mapped[str | None] = mapped_column(String(64), default=None)
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    error: Mapped[str | None] = mapped_column(Text, default=None)

    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    dim: Mapped[int | None] = mapped_column(Integer, default=None)
    profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    indexed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )

    file: Mapped[PlaudFile | None] = relationship(back_populates="knowledge_documents")
    summary: Mapped[Summary | None] = relationship(back_populates="knowledge_document")
    user_note: Mapped[UserNote | None] = relationship(back_populates="knowledge_document")
    chunks: Mapped[list[KnowledgeChunk]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        order_by="KnowledgeChunk.idx",
    )
    index_attempts: Mapped[list[KnowledgeIndexAttempt]] = relationship(
        back_populates="document",
        order_by="KnowledgeIndexAttempt.id",
    )

    __table_args__ = (
        CheckConstraint(
            "kind IN ('generated_summary', 'user_note')",
            name="ck_knowledge_documents_kind",
        ),
        CheckConstraint(
            "(summary_id IS NOT NULL AND user_note_id IS NULL) OR "
            "(summary_id IS NULL AND user_note_id IS NOT NULL)",
            name="ck_knowledge_documents_exactly_one_artifact",
        ),
        UniqueConstraint("summary_id", name="uq_knowledge_documents_summary_id"),
        UniqueConstraint("user_note_id", name="uq_knowledge_documents_user_note_id"),
        Index(
            "ix_knowledge_documents_status_next_retry_at", "status", "next_retry_at"
        ),
    )


class KnowledgeChunk(WorkspaceOwned, Base):
    """One embedded text span belonging to a versioned knowledge document."""

    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True
    )
    idx: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="")
    embedding_model: Mapped[str | None] = mapped_column(String(128), default=None)
    dim: Mapped[int | None] = mapped_column(Integer, default=None)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    document: Mapped[KnowledgeDocument] = relationship(back_populates="chunks")

    __table_args__ = (
        UniqueConstraint(
            "document_id", "idx", name="uq_knowledge_chunks_document_idx"
        ),
        Index("ix_knowledge_chunks_dim_document_id", "dim", "document_id"),
    )


class KnowledgeIndexAttempt(WorkspaceOwned, Base):
    """Immutable-cost ledger for one note-index claim attempt."""

    __tablename__ = "knowledge_index_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="SET NULL"),
        default=None,
        index=True,
    )
    file_id: Mapped[str | None] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), default=None, index=True
    )
    generation: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="running")
    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )

    document: Mapped[KnowledgeDocument | None] = relationship(
        back_populates="index_attempts"
    )

    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "generation",
            "attempt",
            name="uq_knowledge_index_attempt_document_generation_attempt",
        ),
        Index("ix_knowledge_index_attempts_file_status", "file_id", "status"),
    )


class ProviderCostReservation(WorkspaceOwned, Base):
    """Durable in-flight/direct-call provider cost charged to one budget scope."""

    __tablename__ = "provider_cost_reservations"

    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(128), index=True)
    file_id: Mapped[str | None] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), default=None, index=True
    )
    operation: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    owner: Mapped[str | None] = mapped_column(String(32), default=None, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, index=True
    )
    profile_fingerprint: Mapped[str | None] = mapped_column(String(64), default=None)
    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class ImportRun(WorkspaceOwned, Base):
    """Durable progress for a user-triggered metadata-only import."""

    __tablename__ = "import_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), default="plaud")
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    new_count: Mapped[int] = mapped_column(Integer, default=0)
    changed_count: Mapped[int] = mapped_column(Integer, default=0)
    transcript_count: Mapped[int] = mapped_column(Integer, default=0)
    summary_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class AutomationRule(WorkspaceOwned, Base):
    """AutoFlow rule with explicit trigger/action JSON and edit ownership."""

    __tablename__ = "automation_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    enabled: Mapped[bool] = mapped_column(default=True, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    trigger: Mapped[dict] = mapped_column(JSON, default=dict)
    actions: Mapped[dict] = mapped_column(JSON, default=dict)
    notify: Mapped[bool] = mapped_column(default=False)
    owner_type: Mapped[str] = mapped_column(String(16), default="local", index=True)
    owner_key: Mapped[str | None] = mapped_column(String(64), default=None)
    owner_label: Mapped[str | None] = mapped_column(String(120), default=None)
    external_id: Mapped[str | None] = mapped_column(String(128), default=None)
    owner_detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "owner_key",
            "external_id",
            name="uq_automation_rule_owner_external",
        ),
    )


class AutomationRun(WorkspaceOwned, Base):
    """One idempotent evaluation/application of a rule version to a recording."""

    __tablename__ = "automation_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[int] = mapped_column(
        ForeignKey("automation_rules.id", ondelete="CASCADE"), index=True
    )
    rule_version: Mapped[int] = mapped_column(Integer)
    file_id: Mapped[str] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(20), index=True)
    matched: Mapped[bool] = mapped_column(default=False)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        UniqueConstraint(
            "rule_id", "rule_version", "file_id", name="uq_automation_run_rule_version_file"
        ),
    )


class Notification(WorkspaceOwned, Base):
    """Durable local inbox item produced by an AutoFlow run."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    automation_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="SET NULL"), unique=True, index=True
    )
    file_id: Mapped[str | None] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AutomationExport(WorkspaceOwned, Base):
    """One durable transcript export delivery for an AutoFlow run."""

    __tablename__ = "automation_exports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    automation_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="SET NULL"), index=True
    )
    file_id: Mapped[str | None] = mapped_column(String(64), index=True)
    format: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(20), index=True, default="pending")
    path: Mapped[str | None] = mapped_column(Text, default=None)
    sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    provenance: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    __table_args__ = (
        UniqueConstraint(
            "automation_run_id", "format", name="uq_automation_export_run_format"
        ),
    )


class WebhookIntegration(WorkspaceOwned, Base):
    """Explicitly authorized outbound webhook destination."""

    __tablename__ = "webhook_integrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    url: Mapped[str] = mapped_column(String(2048))
    secret_ref: Mapped[str | None] = mapped_column(String(256), default=None)
    scopes: Mapped[list] = mapped_column(JSON, default=lambda: ["metadata"])
    enabled: Mapped[bool] = mapped_column(default=True, index=True)
    allow_private_network: Mapped[bool] = mapped_column(default=False)
    health: Mapped[dict] = mapped_column(JSON, default=dict)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class AutomationWebhookDelivery(WorkspaceOwned, Base):
    """Durable, independently retryable outbound AutoFlow webhook attempt."""

    __tablename__ = "automation_webhook_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    automation_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="SET NULL"), index=True
    )
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("webhook_integrations.id", ondelete="SET NULL"), index=True
    )
    file_id: Mapped[str | None] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20), index=True, default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    integration_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    payload_sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    response_status: Mapped[int | None] = mapped_column(Integer, default=None)
    response_excerpt: Mapped[str | None] = mapped_column(Text, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    __table_args__ = (
        UniqueConstraint(
            "automation_run_id",
            "integration_id",
            name="uq_automation_webhook_run_integration",
        ),
    )


class EmailIntegration(WorkspaceOwned, Base):
    """Explicitly authorized SMTP email destination."""

    __tablename__ = "email_integrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    smtp_host: Mapped[str] = mapped_column(String(255))
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    security: Mapped[str] = mapped_column(String(16), default="starttls")
    allow_insecure_private: Mapped[bool] = mapped_column(default=False)
    username: Mapped[str | None] = mapped_column(String(320), default=None)
    password_ref: Mapped[str | None] = mapped_column(String(256), default=None)
    from_address: Mapped[str] = mapped_column(String(320))
    to_addresses: Mapped[list] = mapped_column(JSON, default=list)
    subject_prefix: Mapped[str] = mapped_column(String(80), default="[localplaud]")
    scopes: Mapped[list] = mapped_column(JSON, default=lambda: ["metadata"])
    enabled: Mapped[bool] = mapped_column(default=True, index=True)
    health: Mapped[dict] = mapped_column(JSON, default=dict)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class AutomationEmailDelivery(WorkspaceOwned, Base):
    """Durable, independently retryable AutoFlow SMTP delivery."""

    __tablename__ = "automation_email_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    automation_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="SET NULL"), index=True
    )
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("email_integrations.id", ondelete="SET NULL"), index=True
    )
    file_id: Mapped[str | None] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20), index=True, default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    message_id: Mapped[str] = mapped_column(String(255))
    integration_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    payload_sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    __table_args__ = (
        UniqueConstraint(
            "automation_run_id",
            "integration_id",
            name="uq_automation_email_run_integration",
        ),
    )


class BackupDestination(Base):
    """Explicitly authorized remote destination for encrypted-transport backup PUTs."""

    __tablename__ = "backup_destinations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    url: Mapped[str] = mapped_column(String(2048))
    secret_ref: Mapped[str | None] = mapped_column(String(256), default=None)
    enabled: Mapped[bool] = mapped_column(default=True, index=True)
    allow_private_network: Mapped[bool] = mapped_column(default=False)
    health: Mapped[dict] = mapped_column(JSON, default=dict)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class BackupSyncDelivery(Base):
    """Durable, independently retryable upload of one backup archive."""

    __tablename__ = "backup_sync_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    destination_id: Mapped[int | None] = mapped_column(
        ForeignKey("backup_destinations.id", ondelete="SET NULL"), index=True
    )
    backup_name: Mapped[str] = mapped_column(String(80), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    destination_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    backup_sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    response_status: Mapped[int | None] = mapped_column(Integer, default=None)
    response_excerpt: Mapped[str | None] = mapped_column(Text, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class Chunk(WorkspaceOwned, Base):
    """A retrievable text chunk with its embedding, for Q&A / semantic search."""

    __tablename__ = "chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Indexed: every reindex, search filter and startup profile check looks chunks up
    # per recording, and an unindexed lookup scans the whole (multi-GB) table.
    file_id: Mapped[str] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), index=True
    )

    idx: Mapped[int] = mapped_column(Integer, default=0)  # order within the file
    text: Mapped[str] = mapped_column(Text, default="")
    start: Mapped[float | None] = mapped_column(Float, default=None)  # seconds
    end: Mapped[float | None] = mapped_column(Float, default=None)
    speaker: Mapped[str | None] = mapped_column(String(64), default=None)

    embedding_model: Mapped[str | None] = mapped_column(String(128), default=None)
    dim: Mapped[int | None] = mapped_column(Integer, default=None)
    # float32 vector packed as bytes; decode with numpy.frombuffer.
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, default=None)
    input_transcript_id: Mapped[int | None] = mapped_column(Integer, default=None)
    input_transcript_revision: Mapped[int | None] = mapped_column(Integer, default=None)
    input_transcript_source: Mapped[str | None] = mapped_column(String(16), default=None)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    file: Mapped[PlaudFile] = relationship(back_populates="chunks")


class StageRun(WorkspaceOwned, Base):
    """Durable state for one processing stage of one recording."""

    __tablename__ = "stage_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(ForeignKey("plaud_files.id", ondelete="CASCADE"))
    stage: Mapped[StageName] = mapped_column(
        Enum(StageName, native_enum=False, length=32)
    )
    status: Mapped[StageStatus] = mapped_column(
        Enum(StageStatus, native_enum=False, length=20), default=StageStatus.pending
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    artifact_source: Mapped[str | None] = mapped_column(String(32), default=None)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    file: Mapped[PlaudFile] = relationship(back_populates="stage_runs")

    __table_args__ = (UniqueConstraint("file_id", "stage", name="uq_stage_run_file_stage"),)


class StageAttempt(WorkspaceOwned, Base):
    """Append-only execution and usage ledger for a concrete stage attempt."""

    __tablename__ = "stage_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), index=True
    )
    stage: Mapped[StageName] = mapped_column(Enum(StageName, native_enum=False, length=32))
    attempt: Mapped[int] = mapped_column(Integer)
    status: Mapped[StageStatus] = mapped_column(
        Enum(StageStatus, native_enum=False, length=20), default=StageStatus.running
    )
    provider: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    resolved_profile_snapshot: Mapped[dict | None] = mapped_column(JSON, default=None)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[int | None] = mapped_column(BigInteger, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (
        UniqueConstraint("file_id", "stage", "attempt", name="uq_stage_attempt_number"),
    )


class ProviderConnection(Base):
    """Configured provider endpoint. Credentials live behind ``secret_ref`` only."""

    __tablename__ = "provider_connections"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    provider_type: Mapped[str] = mapped_column(String(64))
    execution_target: Mapped[str] = mapped_column(String(32), default="local")
    data_egress: Mapped[bool] = mapped_column(default=False)
    secret_ref: Mapped[str | None] = mapped_column(String(256), default=None)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    health: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ModelCatalogEntry(Base):
    __tablename__ = "model_catalog_entries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    connection_id: Mapped[int] = mapped_column(
        ForeignKey("provider_connections.id", ondelete="CASCADE")
    )
    model_key: Mapped[str] = mapped_column(String(256))
    display_name: Mapped[str] = mapped_column(String(256))
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    __table_args__ = (
        UniqueConstraint("connection_id", "model_key", name="uq_model_connection_key"),
    )


class ExecutionProfile(Base):
    __tablename__ = "execution_profiles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(128))
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_system_default: Mapped[bool] = mapped_column(default=False)
    privacy_policy: Mapped[str] = mapped_column(String(32), default="allow-egress")
    no_egress: Mapped[bool] = mapped_column(default=False)
    cost_ceiling: Mapped[float | None] = mapped_column(Float, default=None)
    quality_floor: Mapped[dict] = mapped_column(JSON, default=dict)
    fallback_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    stage_selections: Mapped[list[ProfileStageSelection]] = relationship(
        back_populates="profile", cascade="all, delete-orphan", order_by="ProfileStageSelection.id"
    )
    __table_args__ = (UniqueConstraint("key", "version", name="uq_profile_key_version"),)


class ProfileStageSelection(Base):
    __tablename__ = "profile_stage_selections"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("execution_profiles.id", ondelete="CASCADE")
    )
    stage: Mapped[str] = mapped_column(String(32))
    connection_id: Mapped[int] = mapped_column(
        ForeignKey("provider_connections.id", ondelete="RESTRICT")
    )
    model_id: Mapped[int] = mapped_column(ForeignKey("model_catalog_entries.id", ondelete="RESTRICT"))
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    profile: Mapped[ExecutionProfile] = relationship(back_populates="stage_selections")
    connection: Mapped[ProviderConnection] = relationship()
    model_entry: Mapped[ModelCatalogEntry] = relationship()
    __table_args__ = (UniqueConstraint("profile_id", "stage", name="uq_profile_stage"),)


class RecordingProfileOverride(WorkspaceOwned, Base):
    __tablename__ = "recording_profile_overrides"
    file_id: Mapped[str] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), primary_key=True
    )
    profile_id: Mapped[int] = mapped_column(ForeignKey("execution_profiles.id"))
    stage_overrides: Mapped[dict] = mapped_column(JSON, default=dict)
    policy_overrides: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class RecordingRuleProfileAssignment(WorkspaceOwned, Base):
    """Durable AutoFlow profile action, kept below a user's recording override."""

    __tablename__ = "recording_rule_profile_assignments"
    file_id: Mapped[str] = mapped_column(
        ForeignKey("plaud_files.id", ondelete="CASCADE"), primary_key=True
    )
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("execution_profiles.id", ondelete="RESTRICT")
    )
    # This is intentionally a source identifier rather than a live foreign key:
    # deleting an AutoFlow stops future runs but must not undo its past actions.
    rule_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_version: Mapped[int] = mapped_column(Integer)
    priority_snapshot: Mapped[int] = mapped_column(Integer)
    automation_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="SET NULL"), default=None
    )
    rule_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class RemoteWorker(Base):
    """Controller-side registration; authentication remains an env reference."""

    __tablename__ = "remote_workers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    base_url: Mapped[str] = mapped_column(String(1024))
    token_env: Mapped[str] = mapped_column(String(128), default="LOCALPLAUD_WORKER_TOKEN")
    protocol_version: Mapped[str | None] = mapped_column(String(16), default=None)
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    health: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class RemoteJob(Base):
    """Durable worker job ledger, including checksummed inline artifacts."""

    __tablename__ = "remote_jobs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True)
    protocol_version: Mapped[str] = mapped_column(String(16), default="1")
    stage: Mapped[str] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(256), default=None)
    status: Mapped[str] = mapped_column(String(24), default="queued")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    input_manifest: Mapped[dict] = mapped_column(JSON, default=dict)
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    artifacts: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[dict | None] = mapped_column(JSON, default=None)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class KeyValue(Base):
    """Small persistent store for sync bookkeeping (cursors, last poll, etc.)."""

    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
