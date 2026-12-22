"""
Script de gestión de organización — ProfesorSYS
================================================

Comandos disponibles:
    status          → Ver estado actual de tu org y teachers
    rename          → Renombrar tu organización
    set-admin       → Asegurarse de que un teacher sea org_admin
    create          → Alta de una escuela nueva con su org_admin (contraseña temporal)

Uso:
    cd C:\\ProfesorSYS\\backend
    venv\\Scripts\\activate
    python -m app.scripts.manage_org status
    python -m app.scripts.manage_org rename "Escuela de Música Armonía"
    python -m app.scripts.manage_org create "Escuela Nueva" director@correo.com "Nombre Apellido"
"""

import asyncio
from datetime import date
import sys
from sqlalchemy import select, update
from app.core.database import async_session_maker
from app.core.security import generate_temporary_password, get_password_hash
from app.crud import organization as org_crud
from app.crud import teacher as teacher_crud
from app.models.teacher import Teacher
from app.models.organization import Organization
from app.models.subscription import Subscription
from app.services import subscriptions
from app.schemas.organization import OrganizationCreate


async def status():
    """Muestra el estado completo de organizaciones y teachers."""
    async with async_session_maker() as db:
        # Organizaciones
        orgs = (await db.execute(select(Organization).order_by(Organization.id))).scalars().all()
        teachers = (await db.execute(select(Teacher).order_by(Teacher.id))).scalars().all()

        print("\n" + "="*60)
        print("  ESTADO DE LA BASE DE DATOS — ProfesorSYS")
        print("="*60)

        print(f"\n📁 ORGANIZACIONES ({len(orgs)} total)\n")
        if not orgs:
            print("  ⚠️  No hay ninguna organización creada.")
        for org in orgs:
            members = [t for t in teachers if t.organization_id == org.id]
            admins  = [t for t in members if t.role == 'org_admin']
            status_icon = "✅" if org.active else "❌"
            print(f"  {status_icon} [{org.id}] {org.name}")
            print(f"       slug: {org.slug}")
            print(f"       slug: {org.slug}")
            print(f"       miembros: {len(members)} | admins: {len(admins)}")
            for t in members:
                role_icon = "👑" if t.role == 'org_admin' else "👤"
                active_str = "" if t.active else " [INACTIVO]"
                print(f"         {role_icon} [{t.id}] {t.name} <{t.email}> — {t.role}{active_str}")
            print()

        # Teachers sin org
        sin_org = [t for t in teachers if t.organization_id is None]
        if sin_org:
            print(f"⚠️  TEACHERS SIN ORGANIZACIÓN ({len(sin_org)})\n")
            for t in sin_org:
                print(f"  🔴 [{t.id}] {t.name} <{t.email}> — {t.role}")
            print()

        print("="*60)
        print(f"  Total teachers: {len(teachers)} | Sin org: {len(sin_org)}")
        print("="*60 + "\n")


async def rename(new_name: str, org_id: int | None = None):
    """
    Renombra la organización.
    Si hay una sola, la renombra directamente.
    Si hay varias, requiere --org-id.
    """
    async with async_session_maker() as db:
        orgs = (await db.execute(select(Organization).order_by(Organization.id))).scalars().all()

        if not orgs:
            print("❌ No hay ninguna organización en la BD. Ejecutá 'status' para diagnosticar.")
            return

        # Elegir la org a renombrar
        if org_id:
            target = next((o for o in orgs if o.id == org_id), None)
            if not target:
                print(f"❌ No existe una organización con id={org_id}")
                return
        elif len(orgs) == 1:
            target = orgs[0]
        else:
            print(f"⚠️  Hay {len(orgs)} organizaciones. Especificá con --org-id N cuál renombrar:")
            for o in orgs:
                print(f"   [{o.id}] {o.name}")
            return

        # Generar slug desde el nombre
        import re
        slug = re.sub(r'[^a-z0-9]+', '-', new_name.lower()).strip('-')
        # Verificar unicidad del slug
        existing_slug = (await db.execute(
            select(Organization).where(Organization.slug == slug, Organization.id != target.id)
        )).scalar_one_or_none()
        if existing_slug:
            slug = f"{slug}-{target.id}"

        old_name = target.name
        target.name = new_name
        target.slug = slug
        await db.commit()

        print(f"\n✅ Organización renombrada:")
        print(f"   Antes: {old_name}")
        print(f"   Ahora: {new_name}  (slug: {slug})\n")


async def set_admin(email: str):
    """Establece un teacher como org_admin (útil si necesitás promover a alguien)."""
    async with async_session_maker() as db:
        # get_by_email normaliza (strip + lower) igual que login y alta de personal
        teacher = await teacher_crud.get_by_email(db, email)

        if not teacher:
            print(f"❌ No existe un teacher con email: {email}")
            return

        if not teacher.organization_id:
            print(f"❌ El teacher '{teacher.name}' no tiene organización asignada.")
            return

        old_role = teacher.role
        teacher.role = 'org_admin'
        await db.commit()

        print(f"\n✅ Rol actualizado:")
        print(f"   Teacher: {teacher.name} <{email}>")
        print(f"   Antes: {old_role}")
        print(f"   Ahora: org_admin\n")


async def create_school(
    db, name: str, email: str, admin_name: str, trial_months: int = subscriptions.SCHOOL_TRIAL_MONTHS
) -> tuple[int, str]:
    """
    Crea la organización y su primer org_admin, que debe cambiar la contraseña al entrar.
    Arranca su prueba. Devuelve (organization_id, contraseña temporal). ValueError si el email ya existe o faltan datos.
    """
    name, email, admin_name = name.strip(), email.strip().lower(), admin_name.strip()
    if len(name) < 2 or len(admin_name) < 2 or "@" not in email:
        raise ValueError("Se necesitan nombre de la escuela, email válido y nombre del administrador.")
    if await teacher_crud.get_by_email(db, email=email):
        raise ValueError(f"El email {email} ya está registrado.")

    password = generate_temporary_password()
    org = await org_crud.create(db, OrganizationCreate(name=name))
    db.add(Teacher(
        email=email,
        password_hash=get_password_hash(password),
        name=admin_name,
        organization_id=org.id,
        role="org_admin",
        active=True,
        must_change_password=True,
        instruments=[],
    ))
    db.add(Subscription(
        organization_id=org.id, plan="school", status="trial", grace_days=7,
        trial_ends_at=subscriptions.add_months(date.today(), trial_months),
    ))
    await db.commit()
    return org.id, password


async def create_superadmin(db, email: str, name: str) -> str:
    """Cuenta propia del dueño del SaaS, sin organización. Devuelve la contraseña temporal."""
    email, name = email.strip().lower(), name.strip()
    if "@" not in email or len(name) < 2:
        raise ValueError("Se necesitan un email válido y un nombre.")
    if await teacher_crud.get_by_email(db, email=email):
        raise ValueError(f"El email {email} ya está registrado: usá una cuenta propia y nueva.")
    password = generate_temporary_password()
    db.add(Teacher(
        email=email, password_hash=get_password_hash(password), name=name, role="org_admin",
        active=True, must_change_password=True, is_superadmin=True, is_instructor=False, instruments=[],
    ))
    await db.commit()
    return password


async def superadmin(email: str, name: str):
    async with async_session_maker() as db:
        try:
            password = await create_superadmin(db, email, name)
        except ValueError as e:
            print(f"❌ {e}")
            sys.exit(1)
    print(f"✅ Superadmin creado: {email.strip().lower()}")
    print(f"   Contraseña temporal (se muestra una sola vez): {password}")


async def create(name: str, email: str, admin_name: str):
    async with async_session_maker() as db:
        try:
            _, password = await create_school(db, name, email, admin_name)
        except ValueError as e:
            print(f"❌ {e}")
            sys.exit(1)
    print(f"✅ Escuela creada: {name}")
    print(f"   Usuario: {email.strip().lower()}")
    print(f"   Contraseña temporal (se muestra una sola vez): {password}")


def main():
    args = sys.argv[1:]

    if not args or args[0] == 'status':
        asyncio.run(status())

    elif args[0] == 'rename':
        if len(args) < 2:
            print("❌ Uso: python -m app.scripts.manage_org rename \"Nombre de mi Escuela\"")
            sys.exit(1)
        org_id = None
        if '--org-id' in args:
            idx = args.index('--org-id')
            org_id = int(args[idx + 1])
        asyncio.run(rename(args[1], org_id=org_id))

    elif args[0] == 'create':
        if len(args) < 4:
            print('❌ Uso: python -m app.scripts.manage_org create "Escuela" email "Nombre del admin"')
            sys.exit(1)
        asyncio.run(create(args[1], args[2], args[3]))

    elif args[0] == 'create-superadmin':
        if len(args) < 3:
            print('❌ Uso: python -m app.scripts.manage_org create-superadmin email "Nombre"')
            sys.exit(1)
        asyncio.run(superadmin(args[1], args[2]))

    elif args[0] == 'set-admin':
        if len(args) < 2:
            print("❌ Uso: python -m app.scripts.manage_org set-admin email@ejemplo.com")
            sys.exit(1)
        asyncio.run(set_admin(args[1]))

    else:
        print(f"❌ Comando desconocido: {args[0]}")
        print("Comandos: status | create | rename \"Nombre\" | set-admin email@ejemplo.com")
        sys.exit(1)


if __name__ == '__main__':
    main()
