import unittest
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

import webapp
from jobs import DownloadQueue
from library import ManualImport
from service import ComicService, DownloadEvent, DownloadResult
from unpack import UnpackEntry, UnpackItem
from webapp import create_app

PACK_URL = "https://getcomics.org/marvel/some-pack/"
ISSUES = [
    {"title": f"Series #{n}", "article_url": f"https://getcomics.org/marvel/series-{n}/"}
    for n in range(1, 4)
]


class FakeService:
    base_dir = Path("/library/Marvel")
    select_issues = staticmethod(ComicService.select_issues)

    def __init__(self):
        self.loaded = []
        self.statuses = {}
        self.pack_infos = {}
        self.manual_applied = False
        self.unpack_applied = False

    def list_packs(self, page):
        return [
            {"title": "Pack A", "url": PACK_URL, "meta": "3 edições"},
            {"title": "Pack B", "url": "https://getcomics.org/marvel/pack-b/", "meta": "5 edições"},
        ]

    def load_pack(self, pack):
        self.loaded.append(pack["url"])
        return ISSUES

    def issue_statuses(self, pack_title, issues):
        return self.statuses

    def pack_states(self, titles):
        return {t: self.pack_infos[t] for t in titles if t in self.pack_infos}

    inbox_dir = Path("/library/_Entrada")

    def manual_pending(self):
        return [
            {"title": "Hulk #2", "pack": "Pack A", "article_url": "https://getcomics.org/marvel/hulk-2/",
             "links": [{"label": "DOWNLOAD NOW", "url": "https://getcomics.org/dls/x"},
                       {"label": "TERABOX", "url": "https://1024terabox.com/s/y"}]},
            {"title": "Thor #5", "pack": "Pack A", "article_url": "https://getcomics.org/marvel/thor-5/", "links": []},
            {"title": "Solo #1", "pack": "", "article_url": "https://getcomics.org/marvel/solo-1/", "links": []},
        ]

    def unpack_packs(self, apply=False):
        self.unpack_applied = self.unpack_applied or apply
        entries = [
            UnpackEntry("Pack/Ant-Man 001 (2015).cbr", "moved" if apply else "move", "Ant-Man #001 (2015)",
                        Path("Ant-Man/Ant-Man #001 (2015).cbr")),
            UnpackEntry("Pack/Capa especial.cbr", "error", error="ficheiro corrompido dentro do zip (CRC inválido)"),
        ]
        return [UnpackItem("k", "2015.01.14 Marvel NOW", Path("x.zip"), entries)]

    def manual_import(self, apply=False):
        self.manual_applied = self.manual_applied or apply
        return [
            ManualImport(Path("a/Hulk 002.cbz"), "moved" if apply else "move", "Hulk #2", Path("Hulk/Hulk #002.cbz")),
            ManualImport(Path("a/outro.cbz"), "no_match"),
        ]

    def check_library_ready(self):
        return True, ""


class WebAppTests(unittest.TestCase):
    def make(self, password=None):
        self.service = FakeService()
        self.queue = DownloadQueue(self.service, autostart=False)
        app = create_app(self.service, self.queue, password=password, secret_key="test")
        return app.test_client()

    def enqueue(self, client, **data):
        return client.post("/enqueue", data={"url": PACK_URL, "title": "Pack A", **data})

    def pending_titles(self):
        return [[i["title"] for i in j.issues] for j in self.queue.snapshot()["pending"]]

    def test_pages_render(self):
        client = self.make()
        self.assertIn(b"Pack A", client.get("/").data)
        self.assertIn(b"Series #1", client.get("/pack", query_string={"url": PACK_URL, "title": "Pack A"}).data)
        self.assertEqual(client.get("/queue").status_code, 200)

    def symbols(self, client, query=None):
        soup = BeautifulSoup(client.get("/", query_string=query or {}).data, "html.parser")
        return {a.text: [s.text for s in a.parent.find_all("span")] for a in soup.select("tbody td a[href^='/pack']")}

    def test_index_shows_symbols_for_complete_partial_and_manual_packs(self):
        client = self.make()
        self.assertEqual(self.symbols(client), {"Pack A": [], "Pack B": []})
        self.service.pack_infos = {
            "Pack A": {"state": "complete", "manual": False},
            "Pack B": {"state": "partial", "manual": True},
        }
        self.assertEqual(self.symbols(client), {"Pack A": ["✓"], "Pack B": ["!", "✋"]})

    def test_index_filters_packs_by_state_and_keeps_the_filter_when_paging(self):
        client = self.make()
        self.service.pack_infos = {
            "Pack A": {"state": "complete", "manual": False},
            "Pack B": {"state": "none", "manual": True},
        }
        shown = lambda filtro: sorted(self.symbols(client, {"filtro": filtro}))
        self.assertEqual(shown("complete"), ["Pack A"])
        self.assertEqual(shown("partial"), [])
        self.assertEqual(shown("none"), ["Pack B"])
        self.assertEqual(shown("manual"), ["Pack B"])
        self.assertEqual(shown(""), ["Pack A", "Pack B"])
        self.assertEqual(shown("inventado"), ["Pack A", "Pack B"])

        page = client.get("/", query_string={"filtro": "manual"}).data.decode()
        self.assertIn("Com downloads manuais (1)", page)
        self.assertIn("Completos (1)", page)
        self.assertIn("filtro=manual", page)
        self.assertNotIn("Pack A</a>", page)

        page = client.get("/", query_string={"filtro": "partial"}).data.decode()
        self.assertIn("Nenhum pack desta página corresponde ao filtro.", page)

    def test_unopened_packs_count_as_nothing_transferred(self):
        client = self.make()
        self.assertEqual(sorted(self.symbols(client, {"filtro": "none"})), ["Pack A", "Pack B"])

    def test_manual_import_page_previews_then_imports_on_post(self):
        client = self.make()
        page = client.get("/manual").data.decode()
        self.assertIn("_Entrada", page)
        self.assertIn("Hulk/Hulk #002.cbz", page)
        self.assertIn("sem correspondência", page)
        self.assertFalse(self.service.manual_applied)

        response = client.post("/manual")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.service.manual_applied)
        self.assertIn("1 ficheiro(s) importado(s)", client.get("/manual").data.decode())

    def test_unpack_page_previews_then_extracts_on_post(self):
        client = self.make()
        page = client.get("/unpack").data.decode()
        self.assertIn("2015.01.14 Marvel NOW", page)
        self.assertIn("Ant-Man/Ant-Man #001 (2015).cbr", page)
        self.assertIn("Extrair 1 comic(s)", page)
        self.assertFalse(self.service.unpack_applied)

        self.assertEqual(client.post("/unpack").status_code, 302)
        self.assertTrue(self.service.unpack_applied)
        page = client.get("/unpack").data.decode()
        self.assertIn("1 comic(s) extraído(s)", page)
        self.assertIn("Erro ao extrair Capa especial.cbr: ficheiro corrompido", page)

    def test_enqueue_checked_packs_only_queues_what_is_missing(self):
        client = self.make()
        page = BeautifulSoup(client.get("/").data, "html.parser")
        self.assertIsNotNone(page.find("input", attrs={"name": "p", "value": "0"}))
        self.assertIsNotNone(page.find("input", attrs={"aria-label": "Marcar todos os packs"}))
        form = {"page": "1", "p": "0", "url_0": PACK_URL, "title_0": "Pack A"}

        self.service.statuses = {ISSUES[0]["article_url"]: "downloaded"}
        response = client.post("/enqueue-packs", data=form)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.pending_titles(), [["Series #2", "Series #3"]])
        self.assertIn("1 pack(s) em fila, com 2 edição(ões)", client.get("/queue").data.decode())

        # já em fila: não duplica
        client.post("/enqueue-packs", data=form)
        self.assertEqual(self.pending_titles(), [["Series #2", "Series #3"]])

    def test_enqueue_checked_packs_reports_complete_missing_and_invalid(self):
        client = self.make()
        self.service.statuses = {i["article_url"]: "downloaded" for i in ISSUES}
        client.post("/enqueue-packs", data={"p": "0", "url_0": PACK_URL, "title_0": "Pack A"})
        self.assertEqual(self.pending_titles(), [])
        self.assertIn("1 já estavam completos", client.get("/").data.decode())

        client.post("/enqueue-packs", data={"p": "0", "url_0": "http://evil.example/x", "title_0": "X"})
        self.assertEqual(self.pending_titles(), [])
        client.post("/enqueue-packs", data={"page": "1"})
        self.assertIn("Marca pelo menos um pack", client.get("/").data.decode())

        with mock.patch.object(self.service, "load_pack", side_effect=RuntimeError("falhou")):
            client.post("/enqueue-packs", data={"p": "0", "url_0": "https://getcomics.org/marvel/other-pack/", "title_0": "Pack Z"})
        self.assertIn("Não consegui ler: Pack Z", client.get("/").data.decode())

    def test_manual_pending_page_lists_issues_by_pack_with_links(self):
        client = self.make()
        page = client.get("/manual/pending").data.decode()
        self.assertIn("Por descarregar: <strong>3</strong>", page)
        self.assertIn("Pack A", page)
        self.assertIn("Sem pack", page)
        self.assertIn("Hulk #2", page)
        self.assertIn('href="https://getcomics.org/dls/x"', page)
        self.assertEqual(page.count(">download now<"), 1)
        self.assertLess(page.index(">download now<"), page.index(">terabox<"))
        self.assertIn('href="/manual/pending"', page)

    def test_pack_url_must_be_getcomics(self):
        client = self.make()
        self.assertEqual(client.get("/pack", query_string={"url": "http://evil.example/x"}).status_code, 400)
        self.assertEqual(client.get("/pack/status", query_string={"url": "http://evil.example/x"}).status_code, 400)
        self.assertEqual(self.enqueue(client, mode="all").status_code, 302)
        self.assertEqual(
            client.post("/enqueue", data={"url": "http://169.254.169.254/", "mode": "all"}).status_code, 400
        )

    def test_enqueue_modes(self):
        client = self.make()
        self.service.statuses = {ISSUES[0]["article_url"]: "downloaded"}

        self.enqueue(client, mode="pending")
        self.assertEqual(self.pending_titles(), [["Series #2", "Series #3"]])

        self.enqueue(client, mode="selected", i=["0", "99", "x"])
        self.assertEqual(self.pending_titles()[1], ["Series #1"])

        # a mesma escolha outra vez já não acrescenta nada, e não é um erro
        response = self.enqueue(client, mode="all")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.pending_titles()), 2)

    def test_selected_without_selection_adds_nothing(self):
        client = self.make()
        self.enqueue(client, mode="selected")
        self.assertEqual(self.pending_titles(), [])

    def test_pack_is_loaded_once_within_cache_window(self):
        client = self.make()
        client.get("/pack", query_string={"url": PACK_URL, "title": "Pack A"})
        self.enqueue(client, mode="all")
        self.assertEqual(self.service.loaded, [PACK_URL])

    def test_queued_issues_show_in_pack_page(self):
        client = self.make()
        self.enqueue(client, mode="selected", i=["1"])
        page = client.get("/pack", query_string={"url": PACK_URL, "title": "Pack A"}).data.decode()
        self.assertEqual(page.count("na fila"), 1)

    def test_pack_polling_updates_states_and_count_without_touching_the_form(self):
        client = self.make()
        query = {"url": PACK_URL, "title": "Pack A"}
        page = BeautifulSoup(client.get("/pack", query_string=query).data, "html.parser")
        poller = page.find(attrs={"hx-swap": "none"})
        self.assertIsNotNone(poller)
        self.assertEqual(poller["hx-trigger"], "every 2s")

        def poll():
            response = client.get(poller["hx-get"], headers={"HX-Request": "true"})
            self.assertEqual(response.status_code, 200)
            fragment = BeautifulSoup(response.data, "html.parser")
            self.assertIsNone(fragment.find("form"))
            self.assertIsNone(fragment.find("input"))
            for element in fragment.find_all(attrs={"hx-swap-oob": "true"}):
                self.assertIsNotNone(page.find(id=element["id"]))
            return fragment

        self.enqueue(client, mode="all")
        self.assertEqual(poll().get_text().count("na fila"), 3)

        def download(pack_title, issues, on_event, should_stop):
            for index, issue in enumerate(issues, 1):
                on_event(DownloadEvent("started", issue, index, len(issues)))
                fragment = poll()
                self.assertIn("a descarregar", fragment.find(id=f"issue-status-{index - 1}").text)
                self.assertEqual(fragment.find(id="pack-count").text, f"{index - 1}/3")
                self.service.statuses[issue["article_url"]] = "downloaded"
                on_event(DownloadEvent("saved", issue, index, len(issues)))
            return DownloadResult(succeeded=3, total=3)

        with mock.patch.object(self.service, "download", side_effect=download, create=True):
            self.queue.run_next(block=False)
        self.assertEqual(self.queue.snapshot()["finished"][0].error, "")
        final = poll()
        self.assertEqual(final.find(id="pack-count").text, "3/3")
        self.assertEqual(final.get_text().count("descarregada"), 3)
        self.assertEqual(self.service.loaded, [PACK_URL])

    def test_pack_polling_shows_history_states_after_cancellation(self):
        client = self.make()
        self.service.statuses = {
            issue["article_url"]: state for issue, state in zip(ISSUES, ["failed", "manual", "missing"])
        }
        self.enqueue(client, mode="all")
        self.queue.cancel(self.queue.snapshot()["pending"][0].id)

        response = client.get("/pack/status", query_string={"url": PACK_URL, "title": "Pack A"})
        fragment = BeautifulSoup(response.data, "html.parser")
        self.assertIn("falhou", fragment.find(id="issue-status-0").text)
        self.assertEqual(fragment.find(id="issue-status-1").text, "manual")
        self.assertIn("ficheiro em falta", fragment.find(id="issue-status-2").text)
        self.assertEqual(fragment.find(id="pack-count").text, "0/3")

    def test_pack_polling_load_error_redirects_instead_of_swapping_a_page(self):
        client = self.make()
        with mock.patch.object(self.service, "load_pack", side_effect=RuntimeError("indisponível")):
            response = client.get("/pack/status", query_string={"url": PACK_URL})
        self.assertEqual(response.headers["HX-Redirect"], "/")
        self.assertIn("Erro ao ler o artigo: indisponível", client.get("/").data.decode())

    def test_cancel_job(self):
        client = self.make()
        self.enqueue(client, mode="all")
        job_id = self.queue.snapshot()["pending"][0].id
        client.post(f"/queue/cancel/{job_id}")
        self.assertEqual(self.pending_titles(), [])

    def test_login_required_when_password_set(self):
        client = self.make(password="segredo")

        self.assertEqual(client.get("/").headers["Location"], "/login")
        # a página de login não pode ter pedidos automáticos, senão recarrega em ciclo
        self.assertNotIn(b"hx-get", client.get("/login").data)
        self.assertEqual(client.post("/enqueue", data={"url": PACK_URL, "mode": "all"}).status_code, 302)
        self.assertEqual(self.pending_titles(), [])
        htmx = client.get("/queue/summary", headers={"HX-Request": "true"})
        self.assertEqual((htmx.status_code, htmx.headers["HX-Redirect"]), (401, "/login"))
        htmx = client.get("/pack/status", query_string={"url": PACK_URL}, headers={"HX-Request": "true"})
        self.assertEqual((htmx.status_code, htmx.headers["HX-Redirect"]), (401, "/login"))
        client.get("/static/style.css").close()
        self.assertEqual(client.get("/login").status_code, 200)

        with mock.patch.object(webapp.time, "sleep"):
            client.post("/login", data={"password": "errada"})
        self.assertEqual(client.get("/").headers["Location"], "/login")

        client.post("/login", data={"password": "segredo"})
        self.assertEqual(client.get("/").status_code, 200)

        client.post("/logout")
        self.assertEqual(client.get("/").status_code, 302)


if __name__ == "__main__":
    unittest.main()
