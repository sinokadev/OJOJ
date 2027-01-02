"""SQLAlchemy 2.0 Declarative ORM models for OJOJ."""

from __future__ import annotations

from sqlalchemy import (
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Base class for all OJOJ ORM models."""


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64, collation="NOCASE"), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_admin: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    email: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    email_verified: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    email_verified_at: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    bio: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    submit_ban_until: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    submit_banned: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    login_banned: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    privacy_policy_version: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    privacy_policy_agreed_at: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    is_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    deleted_at: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    submissions: Mapped[list[Submission]] = relationship(back_populates="user", cascade="all, delete-orphan")
    board_posts: Mapped[list[BoardPost]] = relationship(back_populates="user", cascade="all, delete-orphan")
    board_likes: Mapped[list[BoardPostLike]] = relationship(back_populates="user", cascade="all, delete-orphan")
    board_comments: Mapped[list[BoardComment]] = relationship(back_populates="user", cascade="all, delete-orphan")
    email_tokens: Mapped[list[EmailToken]] = relationship(back_populates="user", cascade="all, delete-orphan")
    copyright_contacts: Mapped[list[ProblemCopyrightContact]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class SourceGroup(Base):
    __tablename__ = "source_groups"
    __table_args__ = (
        Index("idx_source_groups_parent", "parent_id", "sort_order", "name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    parent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("source_groups.id", ondelete="CASCADE"), nullable=True
    )
    note: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    parent: Mapped[SourceGroup | None] = relationship(
        "SourceGroup", remote_side=[id], back_populates="children"
    )
    children: Mapped[list[SourceGroup]] = relationship(
        "SourceGroup",
        back_populates="parent",
        cascade="all, delete-orphan",
        order_by="SourceGroup.sort_order, SourceGroup.name",
    )
    problems: Mapped[list[Problem]] = relationship(back_populates="source_group")


class Problem(Base):
    __tablename__ = "problems"
    __table_args__ = (
        Index("idx_problems_category", "category"),
        Index("idx_problems_source_group", "source_group_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    source_code: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    source_group_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("source_groups.id", ondelete="SET NULL"), nullable=True
    )
    author: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    input_spec: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    output_spec: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    hint: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    time_limit_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=1000, server_default="1000")
    memory_limit_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=256, server_default="256")
    is_public: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    is_preparing: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    category: Mapped[str] = mapped_column(Text, nullable=False, default="OFFICIAL", server_default="OFFICIAL")
    is_special_judge: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_interactive: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    pass_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    no_extra_time: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    validator_lang: Mapped[str] = mapped_column(Text, nullable=False, default="python3", server_default="python3")
    validator_code: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    validator_filename: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    validator_files_json: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    statement_pdf: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    prefer_pdf: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    allowed_languages: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    source_group: Mapped[SourceGroup | None] = relationship(back_populates="problems")
    testcases: Mapped[list[Testcase]] = relationship(back_populates="problem", cascade="all, delete-orphan")
    submissions: Mapped[list[Submission]] = relationship(back_populates="problem", cascade="all, delete-orphan")
    board_posts: Mapped[list[BoardPost]] = relationship(back_populates="problem")


class Testcase(Base):
    __tablename__ = "testcases"
    __table_args__ = (
        Index("idx_testcases_problem", "problem_id", "rank"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    problem_id: Mapped[int] = mapped_column(Integer, ForeignKey("problems.id", ondelete="CASCADE"), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    is_sample: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    md5_input: Mapped[str] = mapped_column(Text, nullable=False)
    md5_output: Mapped[str] = mapped_column(Text, nullable=False)
    input_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    output_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    problem: Mapped[Problem] = relationship(back_populates="testcases")


class Submission(Base):
    __tablename__ = "submissions"
    __table_args__ = (
        Index("idx_submissions_problem", "problem_id"),
        Index("idx_submissions_user", "user_id"),
        Index("idx_submissions_result", "result"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    problem_id: Mapped[int] = mapped_column(Integer, ForeignKey("problems.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    language: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    code_length: Mapped[int] = mapped_column(Integer, nullable=False)
    result: Mapped[str] = mapped_column(Text, nullable=False, default="PD", server_default="PD")
    time_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    memory_kb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    submitted_at: Mapped[str] = mapped_column(Text, nullable=False)
    judged_at: Mapped[str | None] = mapped_column(Text, nullable=True)

    problem: Mapped[Problem] = relationship(back_populates="submissions")
    user: Mapped[User] = relationship(back_populates="submissions")
    judgings: Mapped[list[Judging]] = relationship(back_populates="submission", cascade="all, delete-orphan")


class Judging(Base):
    __tablename__ = "judgings"
    __table_args__ = (
        Index("idx_judgings_submission", "submission_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    submission_id: Mapped[int] = mapped_column(Integer, ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False)
    judgehost: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[str] = mapped_column(Text, nullable=False)
    ended_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    compile_success: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_compile: Mapped[str | None] = mapped_column(Text, nullable=True)
    valid: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    submission: Mapped[Submission] = relationship(back_populates="judgings")
    runs: Mapped[list[JudgingRun]] = relationship(back_populates="judging", cascade="all, delete-orphan")
    tasks: Mapped[list[JudgeTask]] = relationship(back_populates="judging", cascade="all, delete-orphan")


class JudgingRun(Base):
    __tablename__ = "judging_runs"
    __table_args__ = (
        UniqueConstraint("judging_id", "testcase_id", name="uq_judging_runs_judging_testcase"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    judging_id: Mapped[int] = mapped_column(Integer, ForeignKey("judgings.id", ondelete="CASCADE"), nullable=False)
    testcase_id: Mapped[int] = mapped_column(Integer, nullable=False)
    runresult: Mapped[str] = mapped_column(Text, nullable=False)
    runtime: Mapped[float | None] = mapped_column(Float, nullable=True)
    memory_kb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_system: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_diff: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    judging: Mapped[Judging] = relationship(back_populates="runs")


class Judgehost(Base):
    __tablename__ = "judgehosts"

    hostname: Mapped[str] = mapped_column(Text, primary_key=True)
    active: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    polltime: Mapped[str | None] = mapped_column(Text, nullable=True)


class JudgeTask(Base):
    __tablename__ = "judgetasks"
    __table_args__ = (
        Index("idx_judgetasks_judging", "judging_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    judging_id: Mapped[int] = mapped_column(Integer, ForeignKey("judgings.id", ondelete="CASCADE"), nullable=False)
    testcase_id: Mapped[int] = mapped_column(Integer, nullable=False)

    judging: Mapped[Judging] = relationship(back_populates="tasks")


class BoardPost(Base):
    __tablename__ = "board_posts"
    __table_args__ = (
        Index("idx_board_posts_list", "board", "is_pinned", "id"),
        Index("idx_board_posts_problem", "problem_id"),
        Index("idx_board_posts_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    board: Mapped[str] = mapped_column(Text, nullable=False, default="FREE", server_default="FREE")
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    problem_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("problems.id", ondelete="SET NULL"), nullable=True)
    is_pinned: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    user: Mapped[User] = relationship(back_populates="board_posts")
    problem: Mapped[Problem | None] = relationship(back_populates="board_posts")
    likes: Mapped[list[BoardPostLike]] = relationship(back_populates="post", cascade="all, delete-orphan")
    comments: Mapped[list[BoardComment]] = relationship(back_populates="post", cascade="all, delete-orphan")


class BoardComment(Base):
    __tablename__ = "board_comments"
    __table_args__ = (
        Index("idx_board_comments_post", "post_id", "id"),
        Index("idx_board_comments_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    post_id: Mapped[int] = mapped_column(Integer, ForeignKey("board_posts.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    post: Mapped[BoardPost] = relationship(back_populates="comments")
    user: Mapped[User] = relationship(back_populates="board_comments")


class BoardPostLike(Base):
    __tablename__ = "board_post_likes"
    __table_args__ = (
        Index("idx_board_post_likes_user", "user_id"),
    )

    post_id: Mapped[int] = mapped_column(Integer, ForeignKey("board_posts.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    post: Mapped[BoardPost] = relationship(back_populates="likes")
    user: Mapped[User] = relationship(back_populates="board_likes")


class EmailToken(Base):
    __tablename__ = "email_tokens"
    __table_args__ = (
        Index("idx_email_tokens_user_purpose", "user_id", "purpose"),
        Index("idx_email_tokens_hash", "token_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    expires_at: Mapped[str] = mapped_column(Text, nullable=False)
    used_at: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    user: Mapped[User] = relationship(back_populates="email_tokens")


class ProblemCopyrightContact(Base):
    """Separately stored original email for withdrawn problem authors (admin-only access)."""

    __tablename__ = "problem_copyright_contacts"
    __table_args__ = (
        Index("idx_problem_copyright_contacts_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    deleted_at: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)

    user: Mapped[User] = relationship(back_populates="copyright_contacts")


class SchemaMigration(Base):
    __tablename__ = "schema_migrations"

    version: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    applied_at: Mapped[str] = mapped_column(Text, nullable=False)
