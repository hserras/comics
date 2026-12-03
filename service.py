"""Lógica de negócio da aplicação, sem terminal: usada pelo CLI e, mais tarde, pela UI web."""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Literal
from urllib.parse import urlparse

import requests

from comicinfo import build_comicinfo
from config import HISTORY_DB, LIBRARY_DIR, MARVEL_DIR_NAME, check_library_ready
from downloader import download_single_issue, is_aria2c_available
from history import STATUS_DOWNLOADED, STATUS_FAILED, STATUS_MANUAL, History
from library import (
    INBOX_DIR_NAME,
    ManualImport,
    adopt_existing_files,
    existing_file_for,
    import_manual,
    plan_destination,
    prune_empty_dirs,
)
from unpack import UnpackItem, unpack_packs
from scraper import (
    DEFAULT_TAG_PATH,
    extract_marvel_issues,
    fetch_weekly_packs,
    resolve_issue_download_links,
)

SelectionMode = Literal["pending", "all"]

EventKind = Literal["started", "saved", "read_failed", "no_links", "manual", "progress", "warning"]


@dataclass
class DownloadEvent:
    kind: EventKind
    issue: dict
    index: int  # 1-based, dentro desta execução
    total: int
    detail: str = ""  # caminho (saved), erro (read_failed), link (no_links/manual), aviso (warning)
    label: str = ""  # mirror usado (saved)
    bytes_done: int = 0  # só em "progress"
    bytes_total: int | None = None


@dataclass
class DownloadResult:
    succeeded: int
    total: int
    manual_links: list[tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False


EventCallback = Callable[[DownloadEvent], None]


def _manual_links(note: str, article_url: str) -> list[dict]:
    """
    Links de download guardados numa edição manual: [{'label', 'url'}], pela ordem de preferência.
    As notas novas são JSON; as antigas guardavam só um URL (por vezes seguido de um erro).
    """
    if note.startswith("["):
        try:
            return [
                {"label": str(item["label"]), "url": str(item["url"])}
                for item in json.loads(note)
                if str(item.get("url", "")).startswith("http")
            ]
        except (ValueError, TypeError, KeyError, AttributeError):
            return []
    match = re.match(r"https?://\S+", note)
    if match and match.group(0) != article_url:
        url = match.group(0)
        return [{"label": (urlparse(url).hostname or "link").removeprefix("www."), "url": url}]
    return []


class ComicService:
    def __init__(
        self,
        history: History | None = None,
        base_dir: Path | None = None,
        use_aria2c: bool | None = None,
        delay_range: tuple[float, float] = (1.8, 3.5),
    ) -> None:
        self.history = history or History(HISTORY_DB, LIBRARY_DIR)
        self.base_dir = base_dir or LIBRARY_DIR / MARVEL_DIR_NAME
        self.use_aria2c = is_aria2c_available() if use_aria2c is None else use_aria2c
        self.delay_range = delay_range

    def reconcile(self) -> dict:
        """Marca como em falta as edições do histórico que já não existem no disco."""
        return self.history.reconcile()

    def list_packs(self, page: int, tag_path: str = DEFAULT_TAG_PATH) -> list[dict]:
        return fetch_weekly_packs(page=page, tag_path=tag_path)

    def load_pack(self, pack: dict) -> list[dict]:
        return extract_marvel_issues(pack["url"])

    def issue_statuses(self, pack_title: str, issues: list[dict]) -> dict[str, str]:
        """Estado de cada edição; adota primeiro os ficheiros que já existem na biblioteca."""
        self.history.remember_pack(pack_title, (issue["article_url"] for issue in issues))
        statuses = self.history.statuses(issue["article_url"] for issue in issues)
        adopt_existing_files(self.history, self.base_dir, issues, statuses, pack_title)
        return statuses

    def pack_states(self, pack_titles: Iterable[str]) -> dict[str, dict]:
        """Packs já abertos: estado ('complete', 'partial' ou 'none') e se têm downloads manuais."""
        return self.history.pack_states(pack_titles)

    @property
    def inbox_dir(self) -> Path:
        return self.history.library_dir / INBOX_DIR_NAME

    def unpack_packs(self, apply: bool = False) -> list[UnpackItem]:
        """Packs descarregados como um único .zip: com apply, extrai e arruma os comics lá dentro."""
        ready, _ = check_library_ready(self.history.library_dir)
        if not ready:
            return []
        return unpack_packs(self.history, self.base_dir, apply)

    def manual_pending(self) -> list[dict]:
        """Edições que têm de ser descarregadas à mão, com o link do artigo e os de download."""
        return [
            {
                "title": row["title"],
                "pack": row["pack_title"] or "",
                "article_url": row["article_url"],
                "links": _manual_links(row["note"] or "", row["article_url"]),
            }
            for row in self.history.manual_rows()
        ]

    def manual_import(self, apply: bool = False) -> list[ManualImport]:
        """Reconhece os downloads manuais largados na pasta de entrada e, com apply, arruma-os."""
        ready, _ = check_library_ready(self.history.library_dir)
        if not ready:
            return []
        self.inbox_dir.mkdir(exist_ok=True)
        return import_manual(self.history, self.base_dir, self.inbox_dir, apply)

    @staticmethod
    def select_issues(
        issues: list[dict],
        statuses: dict[str, str],
        selection: SelectionMode | Iterable[int],
    ) -> list[dict]:
        """selection: "pending", "all" ou índices (base 0) das edições escolhidas."""
        if selection == "all":
            return list(issues)
        if selection == "pending":
            return [i for i in issues if statuses.get(i["article_url"]) != STATUS_DOWNLOADED]
        return [issues[i] for i in selection]

    @staticmethod
    def check_library_ready() -> tuple[bool, str]:
        return check_library_ready()

    def download(
        self,
        pack_title: str,
        issues: list[dict],
        on_event: EventCallback | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> DownloadResult:
        """should_stop é verificado entre edições: a edição em curso termina sempre."""
        emit = on_event or (lambda event: None)
        total = len(issues)
        result = DownloadResult(succeeded=0, total=total)

        with requests.Session() as session:
            for idx, issue in enumerate(issues, 1):
                if should_stop is not None and should_stop():
                    result.cancelled = True
                    break
                emit(DownloadEvent("started", issue, idx, total))
                if self._download_issue(session, pack_title, issue, idx, total, emit, result):
                    result.succeeded += 1

        prune_empty_dirs(self.base_dir)  # downloads falhados podem deixar pastas de série vazias
        return result

    def _download_issue(
        self,
        session: requests.Session,
        pack_title: str,
        issue: dict,
        idx: int,
        total: int,
        emit: EventCallback,
        result: DownloadResult,
    ) -> bool:
        article_url = issue["article_url"]
        title = issue["title"]

        try:
            candidates = resolve_issue_download_links(
                article_url, session=session, delay_range=self.delay_range
            )
        except Exception as exc:
            result.manual_links.append((title, f"{article_url} ({exc})"))
            self.history.record(
                article_url, title, STATUS_FAILED, pack_title=pack_title, note=str(exc)
            )
            emit(DownloadEvent("read_failed", issue, idx, total, detail=str(exc)))
            return False

        if not candidates:
            result.manual_links.append((title, article_url))
            self.history.record(
                article_url, title, STATUS_MANUAL, pack_title=pack_title, note=article_url
            )
            emit(DownloadEvent("no_links", issue, idx, total, detail=article_url))
            return False

        def on_progress(done: int, size: int | None) -> None:
            emit(DownloadEvent("progress", issue, idx, total, bytes_done=done, bytes_total=size))

        for cand in candidates:
            target_dir, target_stem = plan_destination(self.base_dir, title)
            # Em downloads forçados substitui o ficheiro desta edição em vez de duplicar
            overwrite = existing_file_for(self.history, self.base_dir, title, article_url) is not None
            ok, outcome = download_single_issue(
                title=title,
                url=cand["url"],
                target_dir=target_dir,
                session=session,
                use_aria2c=self.use_aria2c,
                target_stem=target_stem,
                overwrite=overwrite,
                comicinfo=build_comicinfo(title, article_url),
                on_progress=on_progress,
                log=lambda message: emit(DownloadEvent("warning", issue, idx, total, detail=message)),
            )
            if ok:
                self.history.record(
                    article_url, title, STATUS_DOWNLOADED,
                    pack_title=pack_title, file_path=Path(outcome),
                )
                emit(DownloadEvent("saved", issue, idx, total, detail=outcome, label=cand["label"]))
                return True

        # O link manual é o preferido (DOWNLOAD NOW, que num browser funciona), não o do último host tentado
        preferred = candidates[0]["url"]
        result.manual_links.append((title, preferred))
        self.history.record(
            article_url, title, STATUS_MANUAL, pack_title=pack_title,
            note=json.dumps([{"label": c["label"], "url": c["url"]} for c in candidates]),
        )
        emit(DownloadEvent("manual", issue, idx, total, detail=preferred))
        return False
