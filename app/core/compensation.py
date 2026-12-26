"""
Reglas compartidas de validación y normalización de remuneración para docentes/personal.
Reutilizable en alta de personal (Paso 3a) e invitaciones (Paso 3b).
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

DEFAULT_TARIFF_INDIVIDUAL = Decimal("50.00")
DEFAULT_TARIFF_GROUP = Decimal("30.00")
VALID_PAYMENT_MODES = ("per_class", "monthly_fixed", "mixed")


@dataclass(frozen=True)
class CompensationValues:
    is_instructor: bool
    payment_mode: str
    monthly_salary: Decimal | None
    tariff_individual: Decimal
    tariff_group: Decimal


def _parse_money(value: Decimal | float | int | str | None, field_label: str) -> Decimal | None:
    if value is None:
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field_label} debe ser un número válido.")
    if not dec.is_finite():
        raise ValueError(f"{field_label} debe ser un número válido.")
    normalized = dec.normalize()
    exponent = normalized.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise ValueError(f"{field_label} debe tener como máximo 2 decimales.")
    return dec.quantize(Decimal("0.01"))


def validate_compensation(
    is_instructor: bool,
    payment_mode: str,
    monthly_salary: Decimal | float | int | str | None,
    tariff_individual: Decimal | float | int | str | None,
    tariff_group: Decimal | float | int | str | None,
) -> CompensationValues:
    """
    Valida y normaliza la configuración de remuneración.
    Lanza ValueError con mensaje claro en español ante cualquier inconsistencia.
    """
    if payment_mode not in VALID_PAYMENT_MODES:
        raise ValueError(
            "Modo de pago inválido. Opciones válidas: per_class, monthly_fixed, mixed."
        )

    salary = _parse_money(monthly_salary, "El salario mensual")
    t_ind = _parse_money(tariff_individual, "La tarifa individual")
    t_grp = _parse_money(tariff_group, "La tarifa grupal")

    if not is_instructor:
        if payment_mode != "monthly_fixed":
            raise ValueError(
                "El personal no instructor debe tener modo de pago 'monthly_fixed'."
            )
        if salary is None or salary <= 0:
            raise ValueError(
                "El salario mensual es obligatorio y debe ser mayor a 0."
            )
        if t_ind is not None and t_ind <= 0:
            raise ValueError("La tarifa individual debe ser mayor a 0.")
        if t_grp is not None and t_grp <= 0:
            raise ValueError("La tarifa grupal debe ser mayor a 0.")
        return CompensationValues(
            is_instructor=False,
            payment_mode="monthly_fixed",
            monthly_salary=salary,
            # Quien no da clases no tiene tarifas de clase
            tariff_individual=t_ind if t_ind is not None else Decimal("0"),
            tariff_group=t_grp if t_grp is not None else Decimal("0"),
        )

    if payment_mode == "per_class":
        if t_ind is None or t_ind <= 0:
            raise ValueError(
                "La tarifa individual es obligatoria y debe ser mayor a 0 para pago por clase."
            )
        if t_grp is None or t_grp <= 0:
            raise ValueError(
                "La tarifa grupal es obligatoria y debe ser mayor a 0 para pago por clase."
            )
        return CompensationValues(
            is_instructor=True,
            payment_mode="per_class",
            monthly_salary=None,
            tariff_individual=t_ind,
            tariff_group=t_grp,
        )

    if payment_mode == "monthly_fixed":
        if salary is None or salary <= 0:
            raise ValueError(
                "El salario mensual es obligatorio y debe ser mayor a 0 para sueldo fijo."
            )
        if t_ind is not None and t_ind <= 0:
            raise ValueError("La tarifa individual debe ser mayor a 0.")
        if t_grp is not None and t_grp <= 0:
            raise ValueError("La tarifa grupal debe ser mayor a 0.")
        return CompensationValues(
            is_instructor=True,
            payment_mode="monthly_fixed",
            monthly_salary=salary,
            tariff_individual=t_ind if t_ind is not None else DEFAULT_TARIFF_INDIVIDUAL,
            tariff_group=t_grp if t_grp is not None else DEFAULT_TARIFF_GROUP,
        )

    # payment_mode == "mixed"
    if salary is None or salary <= 0:
        raise ValueError(
            "El salario mensual es obligatorio y debe ser mayor a 0 para pago mixto."
        )
    if t_ind is None or t_ind <= 0:
        raise ValueError(
            "La tarifa individual es obligatoria y debe ser mayor a 0 para pago mixto."
        )
    if t_grp is None or t_grp <= 0:
        raise ValueError(
            "La tarifa grupal es obligatoria y debe ser mayor a 0 para pago mixto."
        )
    return CompensationValues(
        is_instructor=True,
        payment_mode="mixed",
        monthly_salary=salary,
        tariff_individual=t_ind,
        tariff_group=t_grp,
    )
