"""Recorridos del panel que cada persona ya vio."""
from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin


class TourView(Base, TimestampMixin):
    __tablename__ = "tour_views"

    teacher_id: Mapped[int] = mapped_column(ForeignKey("teachers.id", ondelete="CASCADE"), primary_key=True)
    tour_id: Mapped[str] = mapped_column(String(40), primary_key=True)
