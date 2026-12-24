"""Perfil de la institución, plantillas y catálogo de materias (SQLite en memoria)."""
import unittest

from fastapi import HTTPException
from sqlalchemy import select

from test_academic_calendar import CalendarTests
from app.api.v1 import institution as I
from app.models import Enrollment, Instrument, Organization
from app.schemas.institution import ApplyTemplate, InstitutionProfileUpdate, SubjectCreate
from app.services import institution


class InstitutionTests(CalendarTests):
    async def _names(self, org_id: int) -> list[str]:
        return [s.name for s in await institution.catalog(self.db, org_id)]

    def _me(self):
        self.teacher.organization_id = self.org.id
        return self.teacher

    async def test_default_is_music_with_common_catalog(self) -> None:
        profile = await institution.get_profile(self.db, self.org.id)
        self.assertEqual((profile["institution_type"], profile["subject_label"], profile["configured"]),
                         ("music", "Instrumento", False))
        self.assertTrue(await self._names(self.org.id))

    async def test_template_replaces_catalog_only_for_that_school(self) -> None:
        other = Organization(name="Otra", slug="otra")
        self.s.add(other)
        self.s.commit()
        common = await self._names(other.id)

        profile = await I.apply_template(ApplyTemplate(institution_type="languages"), self.db, self._me())

        self.assertEqual((profile["subject_label"], profile["levels"][0], profile["class_duration"]),
                         ("Idioma", "A1", 60))
        self.assertIn("Inglés", await self._names(self.org.id))
        self.assertEqual(await self._names(other.id), common)
        # Aplicarla dos veces no duplica
        await I.apply_template(ApplyTemplate(institution_type="languages"), self.db, self._me())
        names = await self._names(self.org.id)
        self.assertEqual(len(names), len(set(names)))

    async def test_edit_profile_and_validate_hours(self) -> None:
        profile = await I.update_profile(
            InstitutionProfileUpdate(levels=["Uno", "Dos"], class_duration=50, break_start=None, break_end=None),
            self.db, self._me(),
        )
        self.assertEqual((profile["levels"], profile["class_duration"], profile["break_start"]),
                         (["Uno", "Dos"], 50, None))
        for bad in (dict(day_start="20:00", day_end="08:00"), dict(break_start="12:00", break_end=None)):
            with self.assertRaises(HTTPException):
                await I.update_profile(InstitutionProfileUpdate(**bad), self.db, self._me())

    async def test_palette_is_saved_without_marking_configured(self) -> None:
        profile = await I.update_profile(InstitutionProfileUpdate(palette="azul"), self.db, self._me())
        self.assertEqual((profile["palette"], profile["configured"]), ("azul", False))
        profile = await I.apply_template(ApplyTemplate(institution_type="languages"), self.db, self._me())
        self.assertEqual(profile["palette"], "azul")

    async def test_add_hide_and_recover_subject(self) -> None:
        me = self._me()
        common = (await institution.catalog(self.db, self.org.id))[0]
        await I.remove_subject(common.id, self.db, me)
        self.assertNotIn(common.name, await self._names(self.org.id))
        self.assertEqual((await I.create_subject(SubjectCreate(name=common.name), self.db, me)).id, common.id)

        own = await I.create_subject(SubjectCreate(name="Charango"), self.db, me)
        with self.assertRaises(HTTPException):
            await I.create_subject(SubjectCreate(name="charango"), self.db, me)
        await I.remove_subject(own.id, self.db, me)
        self.assertNotIn("Charango", await self._names(self.org.id))

    async def test_rename_own_and_common_subject(self) -> None:
        me = self._me()
        own = await I.create_subject(SubjectCreate(name="Charango"), self.db, me)
        self.assertEqual((await I.rename_subject(own.id, SubjectCreate(name="Ronroco"), self.db, me)).id, own.id)

        common = (await self.db.execute(
            select(Instrument).join(Enrollment, Enrollment.instrument_id == Instrument.id)
        )).scalars().first()
        await I.update_profile(InstitutionProfileUpdate(subject_durations={common.id: 70}), self.db, me)
        with self.assertRaises(HTTPException):
            await I.rename_subject(common.id, SubjectCreate(name="ronroco"), self.db, me)

        renamed = await I.rename_subject(common.id, SubjectCreate(name="Teclado"), self.db, me)
        self.assertNotEqual(renamed.id, common.id)
        self.assertEqual(common.organization_id, None)
        self.assertNotIn(common.name, await self._names(self.org.id))
        self.s.expire_all()
        used = (await self.db.execute(select(Enrollment.instrument_id))).scalars().all()
        self.assertIn(renamed.id, used)
        self.assertNotIn(common.id, used)
        profile = await institution.get_profile(self.db, self.org.id)
        self.assertEqual(profile["subject_durations"], {str(renamed.id): 70})

    async def test_foreign_subject_is_rejected(self) -> None:
        other = Organization(name="Otra", slug="otra")
        self.s.add(other)
        self.s.commit()
        foreign = Instrument(name="Secreta", organization_id=other.id)
        self.s.add(foreign)
        self.s.commit()
        with self.assertRaises(HTTPException):
            await institution.ensure_subjects_usable(self.db, self.org.id, [foreign.id])


# Los tests heredados ya corren en su módulo
for _name in [n for n in vars(CalendarTests) if n.startswith("test_")]:
    setattr(InstitutionTests, _name, None)
del CalendarTests

if __name__ == "__main__":
    unittest.main()
