import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import service
from history import STATUS_DOWNLOADED, STATUS_FAILED, STATUS_MANUAL, History
from service import ComicService


def issue(slug, title):
    return {"title": title, "article_url": f"https://getcomics.org/marvel/{slug}/"}


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.library = Path(self._tmp.name) / "library"
        self.base = self.library / "Marvel"
        self.base.mkdir(parents=True)
        self.history = History(Path(self._tmp.name) / "data" / "history.db", self.library)
        self.service = ComicService(self.history, self.base, use_aria2c=False, delay_range=(0, 0))
        self.events = []

    def _download(self, issues):
        return self.service.download("Pack", issues, self.events.append)

    def _kinds(self):
        return [e.kind for e in self.events]

    def test_select_issues(self):
        issues = [issue("a", "A #1"), issue("b", "B #2"), issue("c", "C #3")]
        statuses = {issues[0]["article_url"]: STATUS_DOWNLOADED}
        select = ComicService.select_issues
        self.assertEqual(select(issues, statuses, "pending"), issues[1:])
        self.assertEqual(select(issues, statuses, "all"), issues)
        self.assertEqual(select(issues, statuses, [2, 0]), [issues[2], issues[0]])

    def test_pack_state_is_partial_until_all_known_issues_are_on_disk(self):
        items = [issue("a", "A #1"), issue("b", "B #2")]
        self.assertEqual(self.service.pack_states(["Pack"]), {})
        self.service.issue_statuses("Pack", items)
        self.assertEqual(self.service.pack_states(["Pack"]), {"Pack": {"state": "none", "manual": False}})

        files = []
        for item in items:
            path = self.base / f"{item['title']}.cbz"
            path.write_bytes(b"x")
            files.append(path)
            self.history.record(item["article_url"], item["title"], STATUS_DOWNLOADED, "Pack", path)
            expected = "complete" if item is items[-1] else "partial"
            self.assertEqual(
                self.service.pack_states(["Pack", "Other"]), {"Pack": {"state": expected, "manual": False}}
            )

        files[0].unlink()
        self.assertEqual(self.service.pack_states(["Pack"]), {"Pack": {"state": "partial", "manual": False}})
        files[1].unlink()
        self.assertEqual(self.service.pack_states(["Pack"]), {"Pack": {"state": "none", "manual": False}})

    def test_pack_state_flags_manual_downloads(self):
        items = [issue("a", "A #1"), issue("b", "B #2")]
        self.service.issue_statuses("Pack", items)
        self.history.record(items[0]["article_url"], items[0]["title"], STATUS_MANUAL, "Pack")
        self.assertEqual(self.service.pack_states(["Pack"]), {"Pack": {"state": "none", "manual": True}})

        path = self.base / "B.cbz"
        path.write_bytes(b"x")
        self.history.record(items[1]["article_url"], items[1]["title"], STATUS_DOWNLOADED, "Pack", path)
        self.assertEqual(self.service.pack_states(["Pack"]), {"Pack": {"state": "partial", "manual": True}})

    def test_manual_pending_lists_links_in_preference_order_and_reads_old_notes(self):
        a, b, c = issue("a", "Hulk #2"), issue("b", "Thor #5"), issue("c", "Storm #1")
        new_note = json.dumps([
            {"label": "DOWNLOAD NOW", "url": "https://getcomics.org/dls/x"},
            {"label": "TERABOX", "url": "https://1024terabox.com/s/y"},
        ])
        self.history.record(a["article_url"], a["title"], STATUS_MANUAL, "Pack B", note=new_note)
        self.history.record(b["article_url"], b["title"], STATUS_MANUAL, "Pack A", note=b["article_url"])
        self.history.record(c["article_url"], c["title"], STATUS_MANUAL, "Pack A",
                            note="https://1024terabox.com/s/z (erro qualquer)")
        done = issue("d", "Vision #1")
        self.history.record(done["article_url"], done["title"], STATUS_FAILED, "Pack A", note="erro")

        pending = {p["title"]: p for p in self.service.manual_pending()}
        self.assertEqual(sorted(pending), ["Hulk #2", "Storm #1", "Thor #5"])
        self.assertEqual(
            [(l["label"], l["url"]) for l in pending["Hulk #2"]["links"]],
            [("DOWNLOAD NOW", "https://getcomics.org/dls/x"), ("TERABOX", "https://1024terabox.com/s/y")],
        )
        self.assertEqual(pending["Thor #5"]["links"], [])
        self.assertEqual(pending["Storm #1"]["links"], [{"label": "1024terabox.com", "url": "https://1024terabox.com/s/z"}])

    def test_successful_download_is_recorded(self):
        item = issue("a", "Spider-Man #1 (2020)")

        def fake_download(**kwargs):
            kwargs["on_progress"](50, 100)
            dest = kwargs["target_dir"] / f"{kwargs['target_stem']}.cbz"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"x")
            return True, str(dest)

        with mock.patch.object(service, "resolve_issue_download_links",
                               return_value=[{"url": "http://x/f", "label": "MAIN"}]), \
             mock.patch.object(service, "download_single_issue", side_effect=fake_download):
            result = self._download([item])

        self.assertEqual((result.succeeded, result.total, result.manual_links), (1, 1, []))
        self.assertEqual(self._kinds(), ["started", "progress", "saved"])
        self.assertEqual(self.events[-1].label, "MAIN")
        self.assertEqual(self.history.statuses([item["article_url"]])[item["article_url"]], STATUS_DOWNLOADED)

    def test_failed_candidates_fall_back_to_manual(self):
        item = issue("a", "Spider-Man #1 (2020)")
        candidates = [{"url": "http://x/1", "label": "A"}, {"url": "http://x/2", "label": "B"}]

        with mock.patch.object(service, "resolve_issue_download_links", return_value=candidates), \
             mock.patch.object(service, "download_single_issue",
                               side_effect=[(False, "http://host/1"), (False, "http://host/2")]):
            result = self._download([item])

        self.assertEqual(result.succeeded, 0)
        # o link manual é o preferido (o primeiro), não o do último host tentado
        self.assertEqual(result.manual_links, [(item["title"], "http://x/1")])
        self.assertEqual(self.events[-1].detail, "http://x/1")
        self.assertEqual(self._kinds(), ["started", "manual"])
        self.assertEqual(self.history.statuses([item["article_url"]])[item["article_url"]], STATUS_MANUAL)
        links = self.service.manual_pending()[0]["links"]
        self.assertEqual([(l["label"], l["url"]) for l in links], [("A", "http://x/1"), ("B", "http://x/2")])

    def test_page_read_error_is_recorded_and_does_not_stop_the_run(self):
        bad, empty = issue("a", "A #1"), issue("b", "B #2")

        with mock.patch.object(service, "resolve_issue_download_links",
                               side_effect=[RuntimeError("boom"), []]):
            result = self._download([bad, empty])

        self.assertEqual(self._kinds(), ["started", "read_failed", "started", "no_links"])
        self.assertEqual(result.total, 2)
        self.assertEqual(len(result.manual_links), 2)
        statuses = self.history.statuses([bad["article_url"], empty["article_url"]])
        self.assertEqual(statuses[bad["article_url"]], STATUS_FAILED)
        self.assertEqual(statuses[empty["article_url"]], STATUS_MANUAL)

    def test_downloader_warnings_become_events(self):
        item = issue("a", "Spider-Man #1 (2020)")

        def fake_download(**kwargs):
            kwargs["log"]("aria2c falhou")
            return False, "http://host/1"

        with mock.patch.object(service, "resolve_issue_download_links",
                               return_value=[{"url": "http://x/1", "label": "A"}]), \
             mock.patch.object(service, "download_single_issue", side_effect=fake_download):
            self._download([item])

        self.assertEqual(self._kinds(), ["started", "warning", "manual"])
        self.assertEqual(self.events[1].detail, "aria2c falhou")


if __name__ == "__main__":
    unittest.main()
