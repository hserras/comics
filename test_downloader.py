import tempfile
import unittest
from pathlib import Path

import downloader
from downloader import download_single_issue, pixeldrain_api_url


class FakeResponse:
    def __init__(self, url, status=200, content_type="text/html", body=b"", headers=None):
        self.url = url
        self.status_code = status
        self.headers = {"content-type": content_type, "content-length": str(len(body)), **(headers or {})}
        self._body = body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise downloader.requests.HTTPError(f"{self.status_code} error", response=self)

    def iter_content(self, chunk_size=1):
        yield self._body

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.requested = []

    def get(self, url, **kwargs):
        self.requested.append(url)
        return self.responses[url]


class PixeldrainTests(unittest.TestCase):
    def test_api_url_only_for_pixeldrain_file_pages(self):
        self.assertEqual(pixeldrain_api_url("https://pixeldrain.com/u/t56ZuY7f"), "https://pixeldrain.com/api/file/t56ZuY7f")
        self.assertEqual(pixeldrain_api_url("https://pixeldrain.com/u/t56ZuY7f/"), "https://pixeldrain.com/api/file/t56ZuY7f")
        self.assertIsNone(pixeldrain_api_url("https://pixeldrain.com/l/abc123"))
        self.assertIsNone(pixeldrain_api_url("https://evilpixeldrain.com/u/abc"))
        self.assertIsNone(pixeldrain_api_url("https://mega.nz/file/abc"))

    def test_button_link_that_ends_on_a_pixeldrain_page_is_downloaded_through_the_api(self):
        button = "https://getcomics.org/dls/token"
        page = "https://pixeldrain.com/u/t56ZuY7f"
        api = "https://pixeldrain.com/api/file/t56ZuY7f"
        session = FakeSession({
            button: FakeResponse(page, content_type="text/html; charset=utf-8", body=b"<html>pixeldrain</html>"),
            api: FakeResponse(
                api, content_type="application/vnd.comicbook+zip", body=b"PK\x03\x04comic",
                headers={"content-disposition": 'inline; filename="Amazing Spider-Man 001 (2025) (Digital).cbz"'},
            ),
        })
        with tempfile.TemporaryDirectory() as tmp:
            ok, outcome = download_single_issue(
                "Amazing Spider-Man #1", button, Path(tmp), session=session, use_aria2c=False,
                target_stem="Amazing Spider-Man #001 (2025)", log=lambda message: None,
            )
            self.assertTrue(ok, outcome)
            self.assertEqual(Path(outcome).name, "Amazing Spider-Man #001 (2025).cbz")
            self.assertEqual(Path(outcome).read_bytes(), b"PK\x03\x04comic")
            self.assertEqual(session.requested, [button, api])
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["Amazing Spider-Man #001 (2025).cbz"])

    def test_other_html_pages_still_fail_so_the_next_host_is_tried(self):
        url = "https://getcomics.org/dls/other"
        session = FakeSession({url: FakeResponse("https://mega.nz/file/abc", body=b"<html>mega</html>")})
        with tempfile.TemporaryDirectory() as tmp:
            ok, outcome = download_single_issue(
                "X #1", url, Path(tmp), session=session, use_aria2c=False, log=lambda message: None
            )
        self.assertFalse(ok)
        self.assertEqual(outcome, "https://mega.nz/file/abc")

    def test_a_blocked_api_download_fails_instead_of_saving_a_page(self):
        button = "https://getcomics.org/dls/token"
        api = "https://pixeldrain.com/api/file/abc"
        session = FakeSession({
            button: FakeResponse("https://pixeldrain.com/u/abc", body=b"<html></html>"),
            api: FakeResponse(api, status=403, body=b"blocked"),
        })
        with tempfile.TemporaryDirectory() as tmp:
            ok, outcome = download_single_issue(
                "X #1", button, Path(tmp), session=session, use_aria2c=False, log=lambda message: None
            )
            self.assertFalse(ok)
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
