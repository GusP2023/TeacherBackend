"""
Configuración de APScheduler

Sistema de jobs automatizados con APScheduler.

JOBS CONFIGURADOS:
1. Generación mensual de clases (día 10 de cada mes a las 2:00 AM)

IMPORTANTE:
- El scheduler se inicia automáticamente con la app (startup event)
- Se detiene automáticamente al cerrar la app (shutdown event)
- Los jobs corren en el mismo proceso de FastAPI (no requiere workers externos)
"""

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from datetime import date, datetime, timezone

from app.core.database import get_db, async_session_maker
from app.jobs.class_generator import generate_monthly_classes
from app.services.break_licenses import apply_due_break_licenses
from app.jobs.financial_jobs import generate_billing_periods, generate_personnel_payments
from app.models.job_run_log import JobRunLog


# ============================================
# CREAR SCHEDULER GLOBAL
# ============================================

scheduler = AsyncIOScheduler()


# ============================================
# DEFINIR JOBS
# ============================================

async def monthly_billing_periods_job():
    """
    Job mensual: Genera BillingPeriod para enrollments activos

    Ejecuta día 1 de cada mes a las 00:00 AM
    Procesa todos los enrollments activos y genera períodos de cobro para el mes actual.
    Aplica FeeDiscounts vigentes para calcular descuentos.

    Lógica:
    - Obtener todos los enrollments con status='active'
    - Para cada enrollment, generar BillingPeriod si no existe para el mes
    - Calcular descuento aplicando FeeDiscounts vigentes
    - Loguear estadísticas
    """
    print("[JOB] Iniciando generación mensual de billing periods...")

    # Obtener sesión de base de datos
    async for db in get_db():
        try:
            # Intentar adquirir lock exclusivo con key distinta al job de clases
            lock_result = await db.execute(
                text("SELECT pg_try_advisory_lock(87654321)")
            )
            lock_acquired = lock_result.scalar()
            if not lock_acquired:
                print("[JOB] Otro worker ya está ejecutando el job de billing periods, omitiendo.")
                break

            result = await generate_billing_periods(db)

            print(f"[JOB] Generación de billing periods completada:")
            print(f"  - Períodos creados: {result['created']}")
            print(f"  - Períodos saltados: {result['skipped']}")
            print(f"  - Enrollments procesados: {result['enrollments_processed']}")

            if result.get('errors'):
                print(f"  - Errores: {len(result['errors'])}")
                for error in result['errors'][:5]:  # Mostrar solo primeros 5
                    print(f"    • {error}")

            # Actualizar marcador de ejecución
            current_month = date.today().strftime("%Y-%m")
            log_entry = await db.get(JobRunLog, "monthly_billing_periods")
            if log_entry:
                log_entry.last_run_year_month = current_month
                log_entry.last_run_at = datetime.now(timezone.utc)
            else:
                db.add(JobRunLog(
                    job_name="monthly_billing_periods",
                    last_run_year_month=current_month,
                    last_run_at=datetime.now(timezone.utc)
                ))

            await db.commit()
            print(f"[JOB] Marcador actualizado para {current_month}")

        except Exception as e:
            print(f"[JOB] Error en generación de billing periods: {str(e)}")

        break  # Solo usar la primera sesión


async def monthly_personnel_payments_job():
    """
    Job mensual: Genera PersonnelPayment para teachers activos

    Ejecuta día 1 de cada mes a las 00:30 AM
    Procesa todos los teachers activos y genera liquidaciones para el mes actual
    (liquidando clases del mes anterior).

    Lógica:
    - Obtener todos los teachers con active=True
    - Para cada teacher, generar PersonnelPayment si no existe para el mes
    - Calcular según payment_mode (per_class, monthly_fixed, mixed)
    - Loguear estadísticas
    """
    print("[JOB] Iniciando generación mensual de personnel payments...")

    # Obtener sesión de base de datos
    async for db in get_db():
        try:
            # Intentar adquirir lock exclusivo con key distinta
            lock_result = await db.execute(
                text("SELECT pg_try_advisory_lock(54321098)")
            )
            lock_acquired = lock_result.scalar()
            if not lock_acquired:
                print("[JOB] Otro worker ya está ejecutando el job de personnel payments, omitiendo.")
                break

            result = await generate_personnel_payments(db)

            print(f"[JOB] Generación de personnel payments completada:")
            print(f"  - Liquidaciones creadas: {result['created']}")
            print(f"  - Liquidaciones saltadas: {result['skipped']}")
            print(f"  - Teachers procesados: {result['teachers_processed']}")

            if result.get('errors'):
                print(f"  - Errores: {len(result['errors'])}")
                for error in result['errors'][:5]:  # Mostrar solo primeros 5
                    print(f"    • {error}")

            # Actualizar marcador de ejecución
            current_month = date.today().strftime("%Y-%m")
            log_entry = await db.get(JobRunLog, "monthly_personnel_payments")
            if log_entry:
                log_entry.last_run_year_month = current_month
                log_entry.last_run_at = datetime.now(timezone.utc)
            else:
                db.add(JobRunLog(
                    job_name="monthly_personnel_payments",
                    last_run_year_month=current_month,
                    last_run_at=datetime.now(timezone.utc)
                ))

            await db.commit()
            print(f"[JOB] Marcador actualizado para {current_month}")

        except Exception as e:
            print(f"[JOB] Error en generación de personnel payments: {str(e)}")

        break  # Solo usar la primera sesión


async def monthly_class_generation_job():
    """
    Job mensual: Genera clases del próximo mes

    Ejecuta día 1 de cada mes a las 2:00 AM
    Procesa todos los enrollments activos y genera clases para el próximo mes.

    Lógica:
    - Obtener todos los enrollments con status='active'
    - Para cada enrollment, generar clases del próximo mes
    - Saltar clases duplicadas y feriados
    - Loguear estadísticas
    """
    print("[JOB] Iniciando generación mensual de clases...")

    # Obtener sesión de base de datos
    async for db in get_db():
        try:
            # Intentar adquirir lock exclusivo. Si otro worker ya lo tiene, salir.
            lock_result = await db.execute(
                text("SELECT pg_try_advisory_lock(12345678)")
            )
            lock_acquired = lock_result.scalar()
            if not lock_acquired:
                print("[JOB] Otro worker ya está ejecutando el job, omitiendo.")
                break

            from_date = date.today().replace(day=1)  # Generar clases a partir del primer día del mes actual
            result = await generate_monthly_classes(db, from_date=from_date)

            print(f"[JOB] Generación completada:")
            print(f"  - Clases creadas: {result['created']}")
            print(f"  - Clases saltadas: {result['skipped']}")
            print(f"  - Enrollments procesados: {result['enrollments_processed']}")

            if result.get('errors'):
                print(f"  - Errores: {len(result['errors'])}")
                for error in result['errors'][:5]:  # Mostrar solo primeros 5
                    print(f"    • {error}")

            # Actualizar marcador de ejecución
            current_month = date.today().strftime("%Y-%m")
            log_entry = await db.get(JobRunLog, "monthly_class_generation")
            if log_entry:
                log_entry.last_run_year_month = current_month
                log_entry.last_run_at = datetime.now(timezone.utc)
            else:
                db.add(JobRunLog(
                    job_name="monthly_class_generation",
                    last_run_year_month=current_month,
                    last_run_at=datetime.now(timezone.utc)
                ))

            await db.commit()
            print(f"[JOB] Marcador actualizado para {current_month}")

        except Exception as e:
            print(f"[JOB] Error en generación mensual: {str(e)}")

        break  # Solo usar la primera sesión


async def check_and_run_missed_job():
    """
    Verifica si el job mensual se perdió por reinicio del servidor.

    Se ejecuta una sola vez en el startup, después de que la BD está lista.
    Si el job no se ejecutó este mes, lo ejecuta inmediatamente y actualiza el marcador.

    Lógica:
    - Verificar marcador en JobRunLog para "monthly_class_generation"
    - Si no existe o last_run_year_month != mes actual → ejecutar
    - Actualizar marcador después de ejecutar
    """
    today = date.today()

    # El job debe correr el día 1, así que cualquier día del mes es válido para verificar
    current_month = today.strftime("%Y-%m")

    try:
        async with async_session_maker() as db:
            # Intentar adquirir lock exclusivo. Si otro worker ya lo tiene, salir.
            lock_result = await db.execute(
                text("SELECT pg_try_advisory_lock(12345678)")
            )
            lock_acquired = lock_result.scalar()
            if not lock_acquired:
                print("[SCHEDULER] Otro worker ya está ejecutando check_and_run_missed_job, omitiendo.")
                return

            # Buscar el marcador para "monthly_class_generation"
            log_entry = await db.get(JobRunLog, "monthly_class_generation")

            # Si ya corrió este mes, no hacer nada
            if log_entry and log_entry.last_run_year_month == current_month:
                print(f"[SCHEDULER] Job mensual ya ejecutado este mes ({current_month}), omitiendo")
                return

            # No corrió este mes → ejecutar ahora
            print(f"[SCHEDULER] Job mensual no detectado para {current_month}, ejecutando...")
            start_of_month = date.today().replace(day=1)
            result = await generate_monthly_classes(db, from_date=start_of_month)
            print(f"[SCHEDULER] Job completado: {result}")

            # Actualizar o crear el marcador
            if log_entry:
                log_entry.last_run_year_month = current_month
                log_entry.last_run_at = datetime.now(timezone.utc)
            else:
                db.add(JobRunLog(
                    job_name="monthly_class_generation",
                    last_run_year_month=current_month,
                    last_run_at=datetime.now(timezone.utc)
                ))

            await db.commit()
            print(f"[SCHEDULER] Marcador actualizado para {current_month}")

    except Exception as e:
        print(f"[SCHEDULER] Error en check_and_run_missed_job: {str(e)} — se ejecutará con la primera request")
        # No relanzar la excepción para no interrumpir el startup


# ============================================
# INICIALIZAR SCHEDULER
# ============================================

async def break_licenses_job():
    """Crea las licencias de los recesos cuya ventana de anticipación ya abrió."""
    async for db in get_db():
        try:
            result = await apply_due_break_licenses(db)
            print(f"[JOB] Licencias de receso: {result}")
        except Exception as e:
            print(f"[JOB] Error en licencias de receso: {e}")
        break


def start_scheduler():
    """
    Inicia el scheduler y registra todos los jobs

    Se ejecuta automáticamente en el startup event de FastAPI.
    """
    # Job mensual: día 1 de cada mes a las 2:00 AM - Generación de clases
    scheduler.add_job(
        monthly_class_generation_job,
        trigger=CronTrigger(day=1, hour=2, minute=0),
        id='generate_monthly_classes',
        name='Generación mensual de clases',
        replace_existing=True  # Reemplazar si ya existe (útil en desarrollo)
    )

    # Job mensual: día 1 de cada mes a las 00:00 AM - Generación de billing periods
    scheduler.add_job(
        monthly_billing_periods_job,
        trigger=CronTrigger(day=1, hour=0, minute=0),
        id='generate_billing_periods',
        name='Generación mensual de billing periods',
        replace_existing=True
    )

    # DESHABILITADO: La liquidación de personal ahora es manual (panel Finanzas).
    # generate_personnel_payments() es obsoleta (usaba period_year/period_month,
    # reemplazados por period_from/period_to). No eliminar por si se reactiva
    # una versión adaptada en el futuro.
    # scheduler.add_job(
    #     monthly_personnel_payments_job,
    #     trigger=CronTrigger(day=1, hour=0, minute=30),
    #     id='generate_personnel_payments',
    #     name='Generación mensual de personnel payments',
    #     replace_existing=True
    # )

    # Diario: licencias de receso (también corre al iniciar la app, ver main.py)
    scheduler.add_job(
        break_licenses_job,
        trigger=CronTrigger(hour=1, minute=30),
        id='apply_break_licenses',
        name='Licencias automáticas de receso',
        replace_existing=True
    )

    scheduler.start()
    print("[SCHEDULER] ✅ Iniciado - Jobs mensuales configurados:")
    print("  - Clases: día 1, 02:00 AM")
    print("  - Billing Periods: día 1, 00:00 AM")
    print("  - Personnel Payments: deshabilitado (flujo manual)")


def shutdown_scheduler():
    """
    Detiene el scheduler

    Se ejecuta automáticamente en el shutdown event de FastAPI.
    """
    scheduler.shutdown()
    print("[SCHEDULER] ❌ Detenido")


# ============================================
# FUNCIONES HELPER (OPCIONAL)
# ============================================

def get_scheduled_jobs():
    """
    Obtiene información de todos los jobs programados

    Útil para debugging y monitoreo.

    Returns:
        list: Lista de jobs programados con su información
    """
    jobs = scheduler.get_jobs()
    return [
        {
            "id": job.id,
            "name": job.name,
            "next_run": str(job.next_run_time) if job.next_run_time else None,
            "trigger": str(job.trigger),
        }
        for job in jobs
    ]
