"""
Aplicación principal FastAPI - ProfesorSYS

Sistema de gestión para profesores de música.

Características:
- API RESTful con FastAPI
- PostgreSQL con SQLAlchemy 2.0+
- Autenticación JWT
- CORS configurado
- Validación con Pydantic

Arquitectura:
    Teacher → Student → Enrollment → Instrument
                            ↓
                      Schedule → Class → Attendance

Para iniciar el servidor:
    uvicorn app.main:app --reload
    
Para crear las tablas:
    python -m app.core.init_db
"""

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
import logging

class WsTokenFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Hide websocket connections with token from uvicorn/gunicorn/websockets logs
        if record.getMessage() and "/api/v1/ws?token=" in record.getMessage():
            return False
        return True

# Aplicar a los loggers comunes que podrían emitir este log
for logger_name in ["uvicorn.access", "uvicorn.error", "websockets.server", "gunicorn.access"]:
    logging.getLogger(logger_name).addFilter(WsTokenFilter())

from app.core.config import settings, mask_database_url
from app.core.scheduler import start_scheduler, shutdown_scheduler, check_and_run_missed_job, break_licenses_job
from app.core.security import should_refresh_token, refresh_access_token

# ========================================
# IMPORTAR ROUTERS
# ========================================
from app.api.v1.recovery import router as recovery_router, admin_router as recovery_admin_router
from app.api.v1.tuition import router as tuition_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.tours import router as tours_router
from app.api.v1 import (
    auth_router,
    admin_router,
    teachers_router,
    students_router,
    instruments_router,
    enrollments_router,
    schedules_router,
    classes_router,
    attendances_router,
    jobs_router,
    sync_router,
    batch_router,
    websocket_router,
    notes_router,
    superadmin_router,
    academic_router,
    institution_router,
    room_periods_router,
    office_router,
)
from app.api.v1.student_import import router as student_import_router

# ========================================
# IMPORTAR MODELOS (IMPORTANTE)
# ========================================
# SQLAlchemy necesita que los modelos estén importados
# para crear las tablas correctamente
from app.models import (
    Base,
    Organization,
    Invitation,
    SecurityLog,
    Teacher,
    Student,
    Instrument,
    Enrollment,
    Schedule,
    Class,
    Attendance,
    TeacherAvailability,
    # Enums
    EnrollmentStatus,
    EnrollmentLevel,
    DayOfWeek,
    ClassStatus,
    ClassType,
    ClassFormat,
    AttendanceStatus,
    # Enrollment Notes
    EnrollmentNote,
    NoteType,
)


# ========================================
# MIDDLEWARE DE TOKEN REFRESH (SLIDING WINDOW)
# ========================================

class TokenRefreshMiddleware(BaseHTTPMiddleware):
    """
    Middleware que implementa sliding window para tokens JWT.

    En cada respuesta exitosa (200-299):
    1. Verifica si el token actual tiene menos de 25 días de vida
    2. Si es así, emite un nuevo token con 30 días adicionales
    3. Incluye el nuevo token en el header X-New-Token

    El frontend debe detectar este header y guardar automáticamente el nuevo token.

    Esto permite que usuarios activos nunca vean expirar su sesión,
    mientras que usuarios inactivos por más de 30 días deben reautenticarse.
    """

    async def dispatch(self, request: Request, call_next):
        # Procesar la petición normalmente
        response: Response = await call_next(request)

        # Solo procesar respuestas exitosas (200-299)
        if 200 <= response.status_code < 300:
            # Intentar extraer token del header Authorization
            auth_header = request.headers.get("Authorization")

            if auth_header and auth_header.startswith("Bearer "):
                token = auth_header.replace("Bearer ", "")

                try:
                    # Verificar si el token debe ser refrescado
                    if should_refresh_token(token) and "X-New-Token" not in response.headers:
                        # Emitir nuevo token
                        new_token = refresh_access_token(token)

                        # Añadir header con nuevo token
                        response.headers["X-New-Token"] = new_token

                except Exception:
                    # Si hay cualquier error, no hacer nada
                    # (evitar que el middleware rompa peticiones legítimas)
                    pass

        return response


# ========================================
# CREAR APLICACIÓN FASTAPI
# ========================================
# Swagger UI deshabilitado en producción (expone todos los endpoints públicamente)
_docs_url  = "/docs"  if settings.ENVIRONMENT != "production" else None
_redoc_url = "/redoc" if settings.ENVIRONMENT != "production" else None

# Instancia global del rate limiter importada desde core.limiter
from app.core.limiter import limiter

app = FastAPI(
    title="Virtuoso Suite API",
    description="Sistema de gestión para profesores de música",
    version="1.0.0",
    docs_url=_docs_url,
    redoc_url=_redoc_url,
)

# Registrar rate limiter en la app
app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    lambda request, exc: JSONResponse(
        status_code=429,
        content={"detail": "Demasiados intentos. Espera un momento antes de volver a intentarlo."},
    ),
)

# ========================================
# CONFIGURAR CORS
# ========================================

_extra_web_origins = ["http://localhost:8081", "http://localhost:19006"]
cors_origins = list(dict.fromkeys(settings.BACKEND_CORS_ORIGINS + _extra_web_origins))

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-New-Token"],
)

# ========================================
# TOKEN REFRESH MIDDLEWARE
# ========================================

# IMPORTANTE: Debe ir DESPUÉS de CORS para que el header X-New-Token sea accesible
app.add_middleware(TokenRefreshMiddleware)

# ========================================
# EVENTOS DE CICLO DE VIDA
# ========================================

@app.on_event("startup")
async def startup_event():
    print(">> Iniciando Virtuoso Suite API...")
    print(f">> Entorno: {settings.ENVIRONMENT}")
    print(f">> Base de datos: {mask_database_url(settings.DATABASE_URL)}")

    # Validación crítica: SECRET_KEY en producción
    if settings.ENVIRONMENT == "production":
        if settings.SECRET_KEY == "dev-secret-key-change-in-production":
            raise RuntimeError(
                "FATAL: SECRET_KEY no configurada. "
                "Genera una con: openssl rand -hex 32"
            )

    # ── WARMUP DE BASE DE DATOS (Neon free tier) ─────────────────────────────
    # Neon se suspende tras 5 minutos de inactividad y tarda 1-3s en despertar.
    # Sin este warmup, la primera request real (login, full sync) carga con ese
    # retraso o falla si el cliente tiene un timeout corto.
    #
    # Se reintenta hasta 5 veces con delays progresivos (2s, 5s, 10s, 15s, 20s).
    # Si todos fallan, la app sigue iniciando: Neon despertará con la
    # primera query real (solo esa request verá el retraso residual).
    # ─────────────────────────────────────────────────────────────────────────
    import asyncio
    from sqlalchemy import text
    from app.core.database import async_session_maker

    print(">> Despertando base de datos (Neon warmup)...")
    _db_ready = False
    delays = [2, 5, 10, 15, 20]  # Delays progresivos
    for attempt in range(1, len(delays) + 1):
        try:
            async with async_session_maker() as session:
                await session.execute(text("SELECT 1"))
            print(f">> Base de datos lista (intento {attempt}/{len(delays)})")
            _db_ready = True
            break
        except Exception as e:
            print(f">> Warmup BD intento {attempt}/{len(delays)} fallido: {e}")
            if attempt < len(delays):
                print(f">> Esperando {delays[attempt]}s antes del siguiente intento...")
                await asyncio.sleep(delays[attempt])

    if not _db_ready:
        print(">> Warmup no completado — Neon despertará con la primera request")

    # Crear tablas faltantes (JobRunLog)
    try:
        from app.core.database import engine
        from app.models.job_run_log import JobRunLog
        async with engine.begin() as conn:
            await conn.run_sync(JobRunLog.__table__.create, checkfirst=True) # type: ignore
        print(">> Tabla JobRunLog verificada/creada")
    except Exception as e:
        print(f">> Creación tabla JobRunLog fallida: {e} — se creará con la primera query")

    # Iniciar scheduler de jobs automáticos
    start_scheduler()

    # Iniciar listener de websockets multi-worker (PostgreSQL LISTEN)
    try:
        from app.api.v1.websocket import start_websocket_listener
        start_websocket_listener()
        print(">> Listener de Websockets multi-worker iniciado")
    except Exception as e:
        print(f">> Error iniciando listener de Websockets multi-worker: {e}")

    # Verificar si el job mensual se perdió por reinicio del servidor
    await check_and_run_missed_job()
    await break_licenses_job()

    print(">> Aplicacion lista")


@app.on_event("shutdown")
async def shutdown_event():
    print(">> Cerrando Virtuoso Suite API...")
    shutdown_scheduler()


# ========================================
# RUTAS PRINCIPALES
# ========================================

@app.get("/")
async def root():
    return {
        "message": "Virtuoso Suite API",
        "version": "1.0.0",
        "status": "online",
    }


@app.get("/health", tags=["Health"])
async def health_check():
    """Endpoint liviano para verificar que el servidor está activo.
    Usado por la app móvil para detectar si el backend es alcanzable."""
    return {"status": "ok"}


# ========================================
# INCLUIR ROUTERS (API v1)
# ========================================

app.include_router(auth_router,        prefix=f"{settings.API_V1_PREFIX}/auth",        tags=["Authentication"])
app.include_router(admin_router,       prefix=f"{settings.API_V1_PREFIX}/admin",        tags=["Admin"])
app.include_router(institution_router, prefix=f"{settings.API_V1_PREFIX}/institution",  tags=["Institution"])
app.include_router(room_periods_router, prefix=f"{settings.API_V1_PREFIX}/admin",        tags=["Rooms"])
app.include_router(student_import_router, prefix=f"{settings.API_V1_PREFIX}/admin",        tags=["Students"])
app.include_router(academic_router,    prefix=f"{settings.API_V1_PREFIX}/admin",        tags=["Academic"])
app.include_router(office_router,      prefix=f"{settings.API_V1_PREFIX}/admin",        tags=["Office"])
app.include_router(superadmin_router,  prefix=f"{settings.API_V1_PREFIX}/superadmin",   tags=["Superadmin"])
app.include_router(teachers_router,    prefix=f"{settings.API_V1_PREFIX}/teachers",     tags=["Teachers"])
app.include_router(students_router,    prefix=f"{settings.API_V1_PREFIX}/students",     tags=["Students"])
app.include_router(instruments_router, prefix=f"{settings.API_V1_PREFIX}/instruments",  tags=["Instruments"])
app.include_router(enrollments_router, prefix=f"{settings.API_V1_PREFIX}/enrollments",  tags=["Enrollments"])
app.include_router(schedules_router,   prefix=f"{settings.API_V1_PREFIX}/schedules",    tags=["Schedules"])
app.include_router(classes_router,     prefix=f"{settings.API_V1_PREFIX}/classes",      tags=["Classes"])
app.include_router(attendances_router, prefix=f"{settings.API_V1_PREFIX}/attendances",  tags=["Attendances"])
app.include_router(jobs_router,        prefix=f"{settings.API_V1_PREFIX}/jobs",         tags=["Jobs"])
app.include_router(websocket_router,   prefix=f"{settings.API_V1_PREFIX}",              tags=["WebSocket"])
app.include_router(sync_router,        prefix=f"{settings.API_V1_PREFIX}/sync",         tags=["Sync"])
app.include_router(recovery_router,    prefix=f"{settings.API_V1_PREFIX}",          tags=["Recoveries"])
app.include_router(recovery_admin_router, prefix=f"{settings.API_V1_PREFIX}/admin", tags=["Recoveries"])
app.include_router(tuition_router,     prefix=f"{settings.API_V1_PREFIX}/tuition",  tags=["Tuition"])
app.include_router(notifications_router, prefix=f"{settings.API_V1_PREFIX}/notifications", tags=["Notifications"])
app.include_router(tours_router,       prefix=f"{settings.API_V1_PREFIX}/tours",        tags=["Tours"])
app.include_router(batch_router,       prefix=f"{settings.API_V1_PREFIX}/batch",        tags=["Batch"])
app.include_router(notes_router,       prefix=f"{settings.API_V1_PREFIX}/notes",        tags=["Notes"])


# ========================================
# MANEJO DE ERRORES
# ========================================

@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    # Los 404 propios traen su motivo; "Not Found" a secas es una ruta que no existe
    detail = getattr(exc, "detail", None)
    own = detail if detail != "Not Found" else None
    message = own if isinstance(own, str) else "El recurso solicitado no existe"
    return JSONResponse(status_code=404, content={
        "error": "Not Found",
        "message": message,
        "detail": own or message,
        "path": str(request.url),
    })


@app.exception_handler(500)
async def internal_error_handler(request: Request, exc):
    return JSONResponse(status_code=500, content={
        "error": "Internal Server Error",
        "message": "Ocurrió un error interno en el servidor",
    })


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
    )
