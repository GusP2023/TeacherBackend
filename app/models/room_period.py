"""
Salas por período.

RoomPeriod: un horario recurrente usa otra sala entre dos fechas (sin fin = en adelante);
al terminar vuelve a su sala habitual (Schedule.room_id). Si hay varios, gana el más nuevo.
RoomOutage: una sala que no se puede usar entre dos fechas.
"""
from datetime import date

from sqlalchemy import JSON, Date, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin


class RoomOutage(Base, TimestampMixin):
    __tablename__ = "room_outages"

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), index=True)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Clases sueltas (sin horario) que se movieron, para devolverlas si se anula
    class_ids: Mapped[list] = mapped_column(JSON, default=list)


class RoomPeriod(Base, TimestampMixin):
    __tablename__ = "room_periods"

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("schedules.id", ondelete="CASCADE"), index=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), nullable=True)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    outage_id: Mapped[int | None] = mapped_column(
        ForeignKey("room_outages.id", ondelete="CASCADE"), nullable=True, index=True
    )
