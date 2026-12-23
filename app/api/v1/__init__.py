"""
API v1 package - Routers

Exporta todos los routers de la API v1 para su uso en main.py

Uso en main.py:
    from app.api.v1 import (
        auth_router,
        teachers_router,
        students_router,
        ...
    )
    
    app.include_router(auth_router, prefix="/api/v1/auth", tags=["Auth"])
    app.include_router(students_router, prefix="/api/v1/students", tags=["Students"])
"""

from app.api.v1.auth import router as auth_router
from app.api.v1.admin import router as admin_router
from app.api.v1.teachers import router as teachers_router
from app.api.v1.students import router as students_router
from app.api.v1.instruments import router as instruments_router
from app.api.v1.enrollments import router as enrollments_router
from app.api.v1.schedules import router as schedules_router
from app.api.v1.classes import router as classes_router
from app.api.v1.attendances import router as attendances_router
from app.api.v1.jobs import router as jobs_router
from app.api.v1.sync import router as sync_router
from app.api.v1.batch import router as batch_router
from app.api.v1.websocket import router as websocket_router
from app.api.v1.academic import router as academic_router
from app.api.v1.superadmin import router as superadmin_router
from app.api.v1.office import router as office_router
from app.api.v1.institution import router as institution_router
from app.api.v1.room_periods import router as room_periods_router
from app.api.v1.enrollment_notes import router as notes_router

__all__ = [
    "auth_router",
    "admin_router",
    "teachers_router",
    "students_router",
    "instruments_router",
    "enrollments_router",
    "schedules_router",
    "classes_router",
    "attendances_router",
    "jobs_router",
    "sync_router",
    "batch_router",
    "websocket_router",
    "notes_router",
    "academic_router",
    "superadmin_router",
    "office_router",
    "institution_router",
    "room_periods_router"
]