"""Schemas de salas por período y salas no disponibles."""
import datetime as dt

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Range(BaseModel):
    start_date: dt.date
    end_date: dt.date | None = None

    @model_validator(mode="after")
    def _order(self):
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("La fecha de fin no puede ser anterior a la de inicio.")
        return self


class RoomPeriodCreate(_Range):
    schedule_id: int
    room_id: int | None = None


class RoomPeriodResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    schedule_id: int
    room_id: int | None
    start_date: dt.date
    end_date: dt.date | None
    outage_id: int | None


class OutageRequest(_Range):
    room_id: int
    end_date: dt.date


class OutageAssignment(BaseModel):
    schedule_ids: list[int] = []
    class_ids: list[int] = []
    room_id: int | None = None


class OutageCreate(OutageRequest):
    reason: str | None = Field(None, max_length=200)
    assignments: list[OutageAssignment] = []


class RoomOption(BaseModel):
    room_id: int
    name: str
    conflict: str | None = None


class OutageItem(BaseModel):
    schedule_ids: list[int]
    class_ids: list[int]
    teacher_name: str
    students: list[str]
    time: dt.time
    duration: int
    dates: list[dt.date]
    options: list[RoomOption]


class OutagePreview(BaseModel):
    items: list[OutageItem]


class OutageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    room_id: int
    start_date: dt.date
    end_date: dt.date
    reason: str | None
