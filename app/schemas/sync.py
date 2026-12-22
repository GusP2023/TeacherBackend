"""
Schemas Pydantic para Sincronización Offline-First

CONCEPTO:
Endpoints optimizados para apps móviles (Capacitor) que necesitan:
1. Carga inicial completa (todos los datos del año)
2. Sincronización incremental (solo cambios)
3. Soporte offline (datos en localStorage)

FLUJO:
1. Login → /sync/initial (carga pesada, una vez)
2. Guardar en localStorage del móvil
3. Mostrar datos inmediatamente (offline-first)
4. Background sync cada 5 min → /sync/delta (solo cambios)
5. Merge incremental en localStorage

BENEFICIOS:
- UX instantáneo (0ms de carga)
- Funciona sin internet
- Tráfico de red mínimo después de inicial
- Baja batería (pocos requests)
"""

from datetime import datetime
from typing import List, Dict, Any, Optional, Literal
import datetime as dt
from pydantic import BaseModel, Field

# Importar schemas de cada modelo (para reutilizar validaciones)
from app.schemas.student import StudentResponse
from app.schemas.enrollment import EnrollmentResponse
from app.schemas.schedule import ScheduleResponse
from app.schemas.class_schema import ClassResponse
from app.schemas.attendance import AttendanceResponse
from app.schemas.instrument import InstrumentResponse
from app.schemas.enrollment_note import EnrollmentNoteResponse
from app.schemas.credit_transaction import CreditTransactionResponse


# ========================================
# SCHEMAS DE REQUEST
# ========================================


class InitialSyncRequest(BaseModel):
    """
    Request para sincronización inicial.

    El frontend especifica el año a sincronizar (ej: 2025).
    El backend devuelve TODOS los datos de ese año.

    Ejemplo:
    {
        "year": 2025
    }
    """

    year: int = Field(
        ...,
        ge=2020,
        le=2050,
        description="Año a sincronizar (ej: 2025)",
        json_schema_extra={"example": 2025},
    )


# ========================================
# SCHEMAS DE RESPONSE
# ========================================


class SyncMetadata(BaseModel):
    """
    Metadata de la sincronización.

    Incluye:
    - sync_timestamp: Momento exacto de la sincronización (guardar para próximo delta)
    - total_records: Número total de registros sincronizados
    """

    sync_timestamp: datetime = Field(
        ...,
        description="Timestamp de la sincronización (ISO 8601 con timezone)",
        json_schema_extra={"example": "2025-01-27T12:00:00Z"},
    )

    total_records: int = Field(
        ..., ge=0, description="Número total de registros en esta sync", json_schema_extra={"example": 1234}
    )


class SyncHoliday(BaseModel):
    date: dt.date
    name: str


class SyncBreak(BaseModel):
    name: str
    start_date: dt.date
    end_date: dt.date
    break_class_mode: str


class SyncYear(BaseModel):
    start_date: dt.date
    end_date: dt.date


class SyncCalendar(BaseModel):
    """Calendario de la organización. Null: el cliente usa sus feriados locales."""
    years: List[SyncYear]
    holidays: List[SyncHoliday]
    breaks: List[SyncBreak]


class InitialSyncResponse(BaseModel):
    """
    Response de sincronización inicial.

    Contiene TODOS los datos del año especificado:
    - students: Todos los alumnos del profesor
    - enrollments: Todas las inscripciones
    - schedules: Todos los horarios
    - classes: Todas las clases del año
    - attendances: Todas las asistencias del año
    - instruments: Todos los instrumentos disponibles
    - credit_transactions: Todas las transacciones de créditos del profesor
    - data_version: Versión del esquema de datos (para detectar cambios)
    - metadata: Timestamp y conteo total

    El frontend guarda todo esto en localStorage para uso offline.

    Ejemplo:
    {
        "students": [{ id: 1, name: "Juan", ... }, ...],
        "enrollments": [...],
        "schedules": [...],
        "classes": [...],
        "attendances": [...],
        "instruments": [...],
        "credit_transactions": [...],
        "data_version": 1,
        "metadata": {
            "sync_timestamp": "2025-01-27T12:00:00Z",
            "total_records": 1234
        }
    }
    """

    students: List[StudentResponse]
    enrollments: List[EnrollmentResponse]
    schedules: List[ScheduleResponse]
    classes: List[ClassResponse]
    attendances: List[AttendanceResponse]
    instruments: List[InstrumentResponse]
    notes: List[EnrollmentNoteResponse]
    credit_transactions: List[CreditTransactionResponse]
    calendar: Optional[SyncCalendar] = None
    # Perfil de la institución (nombre de la materia, niveles, duración y horario)
    institution: Optional[dict] = None
    data_version: int
    metadata: SyncMetadata

class SchedulesDelta(BaseModel):
    active: List[ScheduleResponse]
    deactivated: List[ScheduleResponse]

class DeltaSyncResponse(BaseModel):
    """
    Response de sincronización incremental (delta) mejorado.

    Estructura simplificada para facilitar el manejo de estados en frontend.

    Si needs_full_sync es true, el cliente debe ignorar los demás campos
    y ejecutar un full sync en su lugar (data_version desactualizado).
    """
    needs_full_sync: bool = False
    schedules: SchedulesDelta
    enrollments: List[EnrollmentResponse]
    classes: List[ClassResponse]
    students: List[StudentResponse] = []
    attendances: List[AttendanceResponse] = []
    notes: List[EnrollmentNoteResponse] = []
    credit_transactions: List[CreditTransactionResponse] = []
    valid_class_ids: List[int] = []  # IDs de todas las clases reales del profesor (para purgar eliminadas)
    valid_attendance_ids: List[int] = [] # IDs de todas las asistencias reales del profesor
    valid_note_ids: List[int] = [] # IDs de todas las notas reales del profesor
    calendar: Optional[SyncCalendar] = None
    # Perfil de la institución (nombre de la materia, niveles, duración y horario)
    institution: Optional[dict] = None
    instruments: Optional[List[InstrumentResponse]] = None
    sync_timestamp: str


class VerifyOperationRequest(BaseModel):
    operation_id: str
    type: Literal[
        'UPDATE_STUDENT', 'DELETE_STUDENT',
        'UPDATE_ENROLLMENT', 'DELETE_ENROLLMENT',
        'UPDATE_SCHEDULE', 'DELETE_SCHEDULE',
        'UPDATE_CLASS', 'DELETE_CLASS',
        'DELETE_RECOVERY_CLASS',
        'CANCEL_CLASS',
        'UPDATE_ATTENDANCE', 'DELETE_ATTENDANCE'
    ]
    entity_type: Literal['student', 'enrollment', 'schedule', 'class', 'attendance']
    entity_id: int
    sent_at: datetime


class VerifyOperationResult(BaseModel):
    operation_id: str
    entity_type: Literal['student', 'enrollment', 'schedule', 'class', 'attendance']
    entity_id: int
    verdict: Literal['applied', 'not_applied', 'not_found']
    server_updated_at: Optional[datetime] = None


class VerifyOperationsRequest(BaseModel):
    operations: List[VerifyOperationRequest]


class VerifyOperationsResponse(BaseModel):
    results: List[VerifyOperationResult]
