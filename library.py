"""Destinos na biblioteca: onde cada edição fica, e deteção de ficheiros que já existem."""
import re
import shutil
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from comicinfo import build_comicinfo, can_tag, tag_existing
from downloader import COMIC_EXTENSIONS
from history import STATUS_DOWNLOADED, History, issue_key
from titles import ParsedTitle, parse_title, plan_names

INBOX_DIR_NAME = "_Entrada"  # pasta, dentro da biblioteca, onde se largam os downloads manuais


def resolve_dir(base_dir: Path, folder: str) -> Path:
    """Reutiliza uma pasta existente que só difira nas maiúsculas (NAS Linux distingue-as)."""
    if base_dir.is_dir():
        wanted = folder.casefold()
        for child in base_dir.iterdir():
            if child.is_dir() and child.name.casefold() == wanted:
                return child
    return base_dir / folder


def plan_destination(base_dir: Path, title: str) -> tuple[Path, str]:
    """(pasta de destino, nome do ficheiro sem extensão) para uma edição."""
    folder, stem = plan_names(title)
    return resolve_dir(base_dir, folder), stem


def find_existing(target_dir: Path, stem: str) -> Path | None:
    """Procura um ficheiro de comic com este nome (qualquer extensão) na pasta."""
    if not target_dir.is_dir():
        return None
    wanted = stem.casefold()
    for child in target_dir.iterdir():
        if (
            child.is_file()
            and not child.name.startswith(".")
            and child.suffix.lower() in COMIC_EXTENSIONS
            and child.stem.casefold() == wanted
        ):
            return child
    return None


def existing_file_for(history: History, base_dir: Path, title: str, article_url: str) -> Path | None:
    """
    Ficheiro já existente no destino desta edição. Ignora-o se estiver registado para outra
    edição (dois artigos podem dar o mesmo nome, por exemplo sem ano), para não os misturar.
    """
    target_dir, stem = plan_destination(base_dir, title)
    existing = find_existing(target_dir, stem)
    if existing is None:
        return None
    owner = history.owner_of(existing)
    return existing if owner in (None, issue_key(article_url)) else None


def adopt_existing_files(
    history: History,
    base_dir: Path,
    issues: list[dict],
    statuses: dict[str, str],
    pack_title: str,
) -> int:
    """Regista como descarregadas as edições cujo ficheiro já está na biblioteca (ex.: copiado à mão)."""
    adopted = 0
    for issue in issues:
        url = issue["article_url"]
        if statuses.get(url) == STATUS_DOWNLOADED:
            continue
        existing = existing_file_for(history, base_dir, issue["title"], url)
        if existing is not None:
            history.record(
                url, issue["title"], STATUS_DOWNLOADED, pack_title=pack_title, file_path=existing,
                note="já existia na biblioteca",
            )
            statuses[url] = STATUS_DOWNLOADED
            adopted += 1
    return adopted


def migrate_library(history: History, base_dir: Path, apply: bool) -> list[tuple[str, str, str]]:
    """
    Reorganiza os ficheiros já descarregados (uma pasta por pack) para <Série>/<nome>.
    Sem apply, só simula. Devolve [(resultado, caminho_atual, caminho_novo)], com resultado em
    'move', 'ok' (já no sítio), 'conflict' (destino ocupado) ou 'missing' (ficheiro não existe).
    """
    results: list[tuple[str, str, str]] = []
    planned: set[str] = set()

    for row in history.downloaded_rows():
        old = history.library_dir / row["rel_path"]
        if not old.is_file():
            results.append(("missing", row["rel_path"], ""))
            continue

        target_dir, stem = plan_destination(base_dir, row["title"])
        new = target_dir / f"{stem}{old.suffix.lower()}"
        if old.parent == new.parent and old.name == new.name:
            results.append(("ok", row["rel_path"], row["rel_path"]))
            continue

        new_rel = new.relative_to(history.library_dir).as_posix()
        taken = new.exists() or new_rel.casefold() in planned
        if taken and not (old.parent == new.parent and old.name.casefold() == new.name.casefold()):
            results.append(("conflict", row["rel_path"], new_rel))
            continue

        planned.add(new_rel.casefold())
        results.append(("move", row["rel_path"], new_rel))
        if apply:
            new.parent.mkdir(parents=True, exist_ok=True)
            old.replace(new)
            history.update_path(row["key"], new)

    if apply:
        prune_empty_dirs(base_dir)
    return results


def prune_empty_dirs(base_dir: Path) -> list[Path]:
    """Remove as subpastas vazias de base_dir (nunca a própria base_dir nem pastas com ficheiros)."""
    removed: list[Path] = []
    if not base_dir.is_dir():
        return removed
    for folder in sorted((p for p in base_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        if folder.name == INBOX_DIR_NAME:
            continue
        try:
            folder.rmdir()  # falha se tiver conteúdo, incluindo .part de downloads em curso
            removed.append(folder)
        except OSError:
            pass
    return removed


def tag_library(history: History, apply: bool) -> list[tuple[str, str]]:
    """
    Acrescenta ComicInfo.xml aos .cbz já descarregados que ainda não o têm. Sem apply, só simula.
    Devolve [(resultado, caminho)], com resultado em 'tag' (a etiquetar/etiquetado), 'skip' (não é
    .cbz/zip, já tem metadados ou o título não é reconhecido) ou 'missing'.
    """
    results: list[tuple[str, str]] = []
    for row in history.downloaded_rows():
        path = history.library_dir / row["rel_path"]
        if not path.is_file():
            results.append(("missing", row["rel_path"]))
            continue

        xml = build_comicinfo(row["title"], row["article_url"])
        if xml is None or path.suffix.lower() != ".cbz" or not can_tag(path):
            results.append(("skip", row["rel_path"]))
            continue

        if apply:
            tag_existing(path, xml)
        results.append(("tag", row["rel_path"]))
    return results


@dataclass
class ManualImport:
    """Um ficheiro da pasta de entrada e o que lhe acontece ao importar."""

    file: Path
    result: str  # 'move', 'no_match', 'ambiguous', 'duplicate', 'conflict' ou 'moved'
    title: str = ""
    target: Path | None = None
    key: str = ""

def _tokens(text: str) -> list[str]:
    """Palavras em minúsculas, sem acentos nem pontuação; números sem zeros à esquerda."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return [str(int(t)) if t.isdigit() else t for t in re.findall(r"[a-z0-9]+", text.casefold())]


_FILE_YEAR_RE = re.compile(r"\(\s*((?:19|20)\d{2})\s*\)")


def _file_matches(stem: str, parsed: ParsedTitle) -> bool:
    """O nome do ficheiro começa pela série, seguida do número (e do ano, se ambos o tiverem)."""
    series = _tokens(parsed.series)
    tokens = _tokens(stem)
    if tokens[:1] == ["the"] and series[:1] != ["the"]:
        tokens = tokens[1:]
    if tokens[: len(series)] != series:
        return False

    number = _tokens(parsed.number)
    if tokens[len(series) : len(series) + len(number)] != number:
        return False

    # Não confundir 12.1 com 12
    if "." not in parsed.number and re.search(rf"(?<!\d)0*{number[0]}\.\d", stem):
        return False

    year = _FILE_YEAR_RE.search(stem)
    return not (parsed.year and year and year.group(1) != parsed.year)


def plan_manual_import(history: History, base_dir: Path, inbox: Path) -> list[ManualImport]:
    """
    Associa cada ficheiro de comic da pasta de entrada a uma edição marcada como 'manual' no
    histórico, pelo nome. Só se move quando a correspondência é única e o destino está livre.
    """
    if not inbox.is_dir():
        return []

    manual = []
    for row in history.manual_rows():
        parsed = parse_title(row["title"])
        if parsed is not None:
            manual.append((row, parsed))

    items: list[ManualImport] = []
    matches: dict[str, list[ManualImport]] = {}
    files = sorted(
        (f for f in inbox.rglob("*") if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in COMIC_EXTENSIONS),
        key=lambda f: f.as_posix().casefold(),
    )
    for file in files:
        candidates = [row for row, parsed in manual if _file_matches(file.stem, parsed)]
        if not candidates:
            item = ManualImport(file, "no_match")
        elif len(candidates) > 1:
            item = ManualImport(file, "ambiguous", title=" / ".join(r["title"] for r in candidates))
        else:
            row = candidates[0]
            target_dir, stem = plan_destination(base_dir, row["title"])
            item = ManualImport(
                file, "move", title=row["title"], key=row["key"],
                target=target_dir / f"{stem}{file.suffix.lower()}",
            )
            if find_existing(target_dir, stem) is not None:
                item.result = "conflict"
            matches.setdefault(row["key"], []).append(item)
        items.append(item)

    for group in matches.values():
        if len(group) > 1:
            for item in group:
                item.result = "duplicate"
    return items


def import_manual(history: History, base_dir: Path, inbox: Path, apply: bool) -> list[ManualImport]:
    """Move os ficheiros reconhecidos para a pasta certa e regista-os como descarregados."""
    items = plan_manual_import(history, base_dir, inbox)
    if not apply:
        return items

    rows = {row["key"]: row for row in history.manual_rows()}
    for item in items:
        if item.result != "move" or item.target is None:
            continue
        row = rows[item.key]
        item.target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item.file), str(item.target))
        xml = build_comicinfo(row["title"], row["article_url"])
        if xml is not None:
            try:
                tag_existing(item.target, xml)
            except OSError:
                pass  # sem metadados, mas o ficheiro está no sítio certo
        history.record(
            row["article_url"], row["title"], STATUS_DOWNLOADED, pack_title=row["pack_title"],
            file_path=item.target, note="importado manualmente",
        )
        item.result = "moved"
    return items

