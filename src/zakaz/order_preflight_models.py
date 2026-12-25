"""Catalogue selections scoped to a draft version, name suggestions and the model's answers kept for them."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from zakaz.storage import Base


class DraftWorkChoice(Base):
    __tablename__ = "draft_work_choices"

    draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    line_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    catalog_sha: Mapped[str] = mapped_column(String(64))
    catalog_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    code: Mapped[str] = mapped_column(Text)


class WorkNameSuggestion(Base):
    __tablename__ = "work_name_suggestions"

    context_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    target_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    code: Mapped[str] = mapped_column(Text)


class WorkSearchPrompt(Base):
    __tablename__ = "work_search_prompts"

    draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.telegram_id"))
    message_id: Mapped[int] = mapped_column(BigInteger)
    token: Mapped[str] = mapped_column(String(64))


class WorkSuggestion(Base):
    """The model's answer for one wording: one request per meaning of the line, works list and model."""

    __tablename__ = "work_suggestions"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    meaning_key: Mapped[str] = mapped_column(String(64), index=True)
    catalog_sha: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    name: Mapped[str | None] = mapped_column(Text, nullable=True)  # None: the model found no work
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
