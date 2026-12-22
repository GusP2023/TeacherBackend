"""
Plantilla global de feriados (tabla holiday_templates) — ProfesorSYS
====================================================================

Solo para el dueño del sistema: no hay endpoint público. Las organizaciones reciben una
copia editable al crear su gestión; cambiar la plantilla NO modifica las copias existentes.

Comandos (desde C:\\ProfesorSYS\\backend con el venv activado):
    python -m app.scripts.manage_holidays list 2027
    python -m app.scripts.manage_holidays load 2027
    python -m app.scripts.manage_holidays add 2027-03-15 "Traslado por decreto" [departmental]
    python -m app.scripts.manage_holidays remove 2027-03-15
"""

import asyncio
import sys
from datetime import date
from typing import Any

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.holidays import get_holidays_by_year
from app.models.academic import HolidayScope, HolidayTemplate

# `core/holidays.py` solo guarda fechas; aquí van los nombres para cargarlas.
_FIXED_NAMES: dict[tuple[int, int], str] = {
    (1, 1): "Año Nuevo",
    (1, 22): "Estado Plurinacional de Bolivia",
    (1, 23): "Estado Plurinacional de Bolivia",
    (5, 1): "Día del Trabajo",
    (6, 21): "Año Nuevo Andino Amazónico",
    (8, 6): "Día de la Independencia",
    (11, 2): "Día de los Difuntos",
    (12, 25): "Navidad",
}
_VARIABLE_NAMES: dict[date, str] = {
    date(2025, 2, 24): "Lunes de Carnaval",
    date(2025, 2, 25): "Martes de Carnaval",
    date(2025, 4, 18): "Viernes Santo",
    date(2025, 6, 19): "Corpus Christi",
    date(2026, 2, 16): "Lunes de Carnaval",
    date(2026, 2, 17): "Martes de Carnaval",
    date(2026, 4, 3): "Viernes Santo",
    date(2026, 6, 4): "Corpus Christi",
    date(2026, 6, 5): "Corpus Christi (feriado ampliado)",
    date(2026, 6, 22): "Año Nuevo Andino Amazónico (asueto)",
    date(2026, 8, 7): "Día de la Independencia (asueto)",
    date(2027, 2, 8): "Lunes de Carnaval",
    date(2027, 2, 9): "Martes de Carnaval",
    date(2027, 3, 26): "Viernes Santo",
    date(2027, 5, 27): "Corpus Christi",
}
_SANTA_CRUZ_NAME = "Aniversario de Santa Cruz"
_SANTA_CRUZ_DAYS = {(9, 24), (9, 25)}


def holiday_info(day: date) -> tuple[str, HolidayScope]:
    """Nombre y alcance de una fecha de `core/holidays.py`."""
    if (day.month, day.day) in _SANTA_CRUZ_DAYS:
        return _SANTA_CRUZ_NAME, HolidayScope.DEPARTMENTAL
    name = _VARIABLE_NAMES.get(day) or _FIXED_NAMES.get((day.month, day.day)) or "Feriado"
    return name, HolidayScope.NATIONAL


async def load_year(db: Any, year: int) -> int:
    """Carga desde `core/holidays.py` las fechas del año que falten. Devuelve cuántas agregó."""
    days = sorted(set(get_holidays_by_year(year)))
    if not days:
        return 0
    existing = set((await db.execute(
        select(HolidayTemplate.date).where(HolidayTemplate.date.in_(days))
    )).scalars().all())
    added = 0
    for day in days:
        if day in existing:
            continue
        name, scope = holiday_info(day)
        db.add(HolidayTemplate(date=day, name=name, scope=scope))
        added += 1
    await db.commit()
    return added


async def add_date(db: Any, day: date, name: str, scope: HolidayScope) -> bool:
    """Agrega una fecha. False si ya estaba."""
    found = (await db.execute(
        select(HolidayTemplate).where(HolidayTemplate.date == day)
    )).scalar_one_or_none()
    if found:
        return False
    db.add(HolidayTemplate(date=day, name=name.strip(), scope=scope))
    await db.commit()
    return True


async def remove_date(db: Any, day: date) -> bool:
    """Quita una fecha. False si no estaba."""
    found = (await db.execute(
        select(HolidayTemplate).where(HolidayTemplate.date == day)
    )).scalar_one_or_none()
    if not found:
        return False
    await db.delete(found)
    await db.commit()
    return True


async def list_year(db: Any, year: int) -> list[HolidayTemplate]:
    result = await db.execute(
        select(HolidayTemplate)
        .where(HolidayTemplate.date >= date(year, 1, 1), HolidayTemplate.date <= date(year, 12, 31))
        .order_by(HolidayTemplate.date)
    )
    return list(result.scalars().all())


async def _run(args: list[str]) -> None:
    command = args[0]
    async with async_session_maker() as db:
        if command == "list":
            rows = await list_year(db, int(args[1]))
            for row in rows:
                print(f"  {row.date}  {row.scope.value:<13} {row.name}")
            print(f"Total: {len(rows)}")
        elif command == "load":
            print(f"Agregados: {await load_year(db, int(args[1]))}")
        elif command == "add":
            scope = HolidayScope(args[3]) if len(args) > 3 else HolidayScope.NATIONAL
            ok = await add_date(db, date.fromisoformat(args[1]), args[2], scope)
            print("Agregado." if ok else "Esa fecha ya estaba en la plantilla.")
        elif command == "remove":
            ok = await remove_date(db, date.fromisoformat(args[1]))
            print("Quitado." if ok else "Esa fecha no está en la plantilla.")


def main() -> None:
    args = sys.argv[1:]
    needed = {"list": 2, "load": 2, "add": 3, "remove": 2}
    if not args or args[0] not in needed or len(args) < needed[args[0]]:
        print(__doc__)
        sys.exit(1)
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
