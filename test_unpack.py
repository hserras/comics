import tempfile
import unittest
import zipfile
from pathlib import Path

from history import EXTRACTED_NOTE, STATUS_DOWNLOADED, History
from unpack import title_from_filename, unpack_packs

PACK = "Marvel NOW+ (01-14-2015)"
COMICS = [
    "Ant-Man 001 (2015) (Digital) (Zone-Empire).cbr",
    "Hulk 010(2015)(Digital)(TLK-EMPIRE-HD).cbr",
    "Avengers 034.2 (2015) (Digital) (Zone-Empire).cbr",
    "Death of Wolverine - The Weapon X Program 05 (of 05) (2015) (digital) (Minutemen-Faessla).cbz",
]


class TitleFromFilenameTests(unittest.TestCase):
    def test_real_names(self):
        cases = {
            "Ant-Man 001 (2015) (Digital) (Zone-Empire).cbr": "Ant-Man #001 (2015)",
            "Hulk 010(2015)(Digital)(TLK-EMPIRE-HD).cbr": "Hulk #010 (2015)",
            "Avengers 034.2 (2015) (Digital) (Zone-Empire).cbr": "Avengers #034.2 (2015)",
            "Spider-Man 2099 005 (2015).cbz": "Spider-Man 2099 #005 (2015)",
            "Death of Wolverine - The Weapon X Program 05 (of 05) (2015) (digital).cbz": (
                "Death of Wolverine - The Weapon X Program #05 (2015)"
            ),
        }
        for name, title in cases.items():
            with self.subTest(name=name):
                self.assertEqual(title_from_filename(name), title)
        self.assertIsNone(title_from_filename("Marvel checklist.txt"))
        self.assertIsNone(title_from_filename("Capa especial (2015).cbr"))


class UnpackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.library = Path(self._tmp.name) / "library"
        self.base = self.library
        unsorted = self.library / "_Por classificar"
        unsorted.mkdir(parents=True)
        self.history = History(Path(self._tmp.name) / "data" / "history.db", self.library)
        self.archive = unsorted / "2015.01.14 Marvel NOW.zip"
        with zipfile.ZipFile(self.archive, "w") as zf:
            for name in COMICS:
                zf.writestr(f"{PACK}/{name}", b"comic " + name.encode())
            zf.writestr(f"{PACK}/Capa especial (2015).cbr", b"x")
            zf.writestr(f"{PACK}/Marvel checklist.txt", b"lista")
        self.url = "https://getcomics.org/marvel/2015-01-14-marvel-now/"
        self.history.record(self.url, "2015.01.14 Marvel NOW", STATUS_DOWNLOADED, "Pack", self.archive)

    def test_dry_run_changes_nothing(self):
        items = unpack_packs(self.history, self.base, apply=False)
        self.assertEqual([e.result for e in items[0].entries].count("move"), 4)
        self.assertFalse((self.base / "Ant-Man").exists())

    def test_extracts_recognised_comics_and_keeps_the_zip(self):
        items = unpack_packs(self.history, self.base, apply=True)

        self.assertEqual(
            (self.base / "Ant-Man" / "Ant-Man #001 (2015).cbr").read_bytes(), b"comic " + COMICS[0].encode()
        )
        self.assertTrue((self.base / "Hulk" / "Hulk #010 (2015).cbr").is_file())
        self.assertTrue((self.base / "Avengers" / "Avengers #034.2 (2015).cbr").is_file())
        wolverine = self.base / "Death of Wolverine - The Weapon X Program" / "Death of Wolverine - The Weapon X Program #005 (2015).cbz"
        self.assertTrue(wolverine.is_file())
        self.assertTrue(self.archive.exists())
        self.assertEqual(sorted(p.name for p in self.base.rglob(".*.part")), [])

        # "Capa especial" não se reconhece: o zip continua por tratar
        self.assertEqual([e.result for e in items[0].entries].count("no_match"), 1)
        self.assertFalse(items[0].finished)
        self.assertEqual(len(unpack_packs(self.history, self.base, apply=False)), 1)

    def test_rerun_does_not_overwrite_and_finished_zip_can_be_deleted(self):
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr(f"{PACK}/{COMICS[0]}", b"new")
        existing = self.base / "Ant-Man" / "Ant-Man #001 (2015).cbr"
        existing.parent.mkdir()
        existing.write_bytes(b"old")

        items = unpack_packs(self.history, self.base, apply=True)
        self.assertEqual([e.result for e in items[0].entries], ["conflict"])
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertTrue(items[0].finished)
        self.assertEqual(self.history.zip_rows(), [])

        self.archive.unlink()
        self.assertEqual(self.history.status_of(self.url), STATUS_DOWNLOADED)
        self.assertEqual(self.history.reconcile(), {"checked": 0, "missing": 0})

    def test_series_names_differing_only_in_case_share_one_folder(self):
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr(f"{PACK}/All-New X-factor 019 (2015) (Digital).cbr", b"a")
            zf.writestr(f"{PACK}/All-New X-Factor 020 (2015) (Digital).cbr", b"b")
        unpack_packs(self.history, self.base, apply=True)
        folders = [p.name for p in self.base.iterdir() if p.is_dir() and p.name.lower().startswith("all-new")]
        self.assertEqual(len(folders), 1)
        self.assertEqual(len(list((self.base / folders[0]).iterdir())), 2)

    def test_corrupt_comic_is_reported_and_leaves_no_partial_file(self):
        corrupt = b"x" * 100
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr(f"{PACK}/{COMICS[0]}", corrupt)
        data = bytearray(self.archive.read_bytes())
        data[data.index(corrupt) + 10] ^= 0xFF  # estraga um byte dos dados; o CRC deixa de bater
        self.archive.write_bytes(bytes(data))

        items = unpack_packs(self.history, self.base, apply=True)
        entry = items[0].entries[0]
        self.assertEqual(entry.result, "error")
        self.assertIn("corrompido", entry.error)
        self.assertFalse(items[0].finished)
        self.assertEqual(list(self.base.rglob("Ant-Man*")), [])
        self.assertEqual(len(self.history.zip_rows()), 1)

    def test_zip_without_comics_is_ignored(self):
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("page1.jpg", b"x")
        self.assertEqual(unpack_packs(self.history, self.base, apply=True), [])

    def test_same_target_from_two_files_is_not_extracted(self):
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr(f"{PACK}/Ant-Man 001 (2015) (Digital) (A).cbr", b"a")
            zf.writestr(f"{PACK}/Ant-Man 01 (2015) (Digital) (B).cbr", b"b")
        items = unpack_packs(self.history, self.base, apply=True)
        self.assertEqual({e.result for e in items[0].entries}, {"duplicate"})
        self.assertFalse((self.base / "Ant-Man").exists())


if __name__ == "__main__":
    unittest.main()
