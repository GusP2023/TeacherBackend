"""Carga de alumnos con su inscripción desde una planilla."""
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.websocket import notify_data_change
from app.core.database import engine, get_db
from app.core.security import require_permission
from app.models.teacher import Teacher
from app.services import staff_email, student_import

router = APIRouter()


class ImportRequest(BaseModel):
    # Tandas cortas: cada fila genera clases y cobros
    rows: list[dict[str, str | None]] = Field(..., min_length=1, max_length=25)
    teacher_emails: dict[str, str] = Field(default_factory=dict)
    preview: bool = True


@router.post("/import/students", summary="Revisar o cargar alumnos desde una planilla")
async def import_students(
    data: ImportRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_organization")),
):
    org_id = current_teacher.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")
    async with student_import.sandbox(engine, keep=not data.preview) as open_row:
        report = await student_import.run(open_row, org_id, data.rows, data.teacher_emails, data.preview)

    credentials = []
    # Recién con todo guardado se avisa a las apps y se envían los correos
    if not data.preview:
        for item in report["credentials"]:
            teacher = item["teacher"]
            credentials.append({
                "id": teacher.id, "name": teacher.name, "email": teacher.email, "temporary_password": item["password"],
                "email_sent": await staff_email.send_temporary_password(teacher, item["password"], created=True),
            })
        if any(row["ok"] for row in report["rows"]):
            await notify_data_change(current_teacher.id, "student", "create")
    report["credentials"] = credentials
    response.headers["Cache-Control"] = "no-store"
    return report
