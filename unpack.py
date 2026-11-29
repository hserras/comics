"""
Descompacta os packs que foram descarregados como um único .zip com vários comics lá dentro
(títulos sem número ficam em _Por classificar) e arruma cada comic em <Série>/<nome>.

A série, o número e o ano vêm do nome de cada ficheiro dentro do zip, por exemplo
"Ant-Man 001 (2015) (Digital) (Zone-Empire).cbr". O que não se reconhece fica no zip.
"""
import contextlib
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from comicinfo import build_comicinfo, tag_existing
from history import History
from library import find_existing, plan_destination, resolve_dir
from titles import parse_title

UNPACK_EXTENSIONS = {".cbz", ".cbr", ".pdf", ".epub"}

_HEAD_RE = re.compile(r"^(?P<series>.+?)\s+#?(?P<number>\d+(?:\.\w+)?)$")
_YEAR_RE = re.compile(r"\(\s*((?:19|20)\d{2})\s*\)")


@dataclass
class UnpackEntry:
    name: str  # caminho dentro do zip
    result: str  # 'move', 'moved', 'no_match', 'conflict', 'duplicate' ou 'error'
    title: str = ""
    target: Path | None = None
    info: zipfile.ZipInfo | None = None
    error: str = ""


@dataclass
class UnpackItem:
    key: str
    title: str
    archive: Path
    entries: list[UnpackEntry] = field(default_factory=list)

    @property
    def finished(self) -> bool:
        """Todos os comics ficaram na biblioteca (ou já lá estavam)."""
        return all(e.result in ("moved", "conflict") for e in self.entries)


def title_from_filename(filename: str) -> str | None:
    """'Hulk 010(2015)(Digital).cbr' -> 'Hulk #010 (2015)'; None se não se reconhecer."""
    stem = PurePosixPath(filename).stem
    year = _YEAR_RE.search(stem)
    head = stem.split("(", 1)[0].strip()
    match = _HEAD_RE.match(head)
    if not match:
        return None
    title = f"{match.group('series')} #{match.group('number')}"
    if year:
        title += f" ({year.group(1)})"
    return title if parse_title(title) is not None else None


def plan_unpack(history: History, base_dir: Path) -> list[UnpackItem]:
    """Lê os zips (sem os alterar) e planeia o destino de cada comic lá dentro."""
    items: list[UnpackItem] = []
    planned: dict[str, list[UnpackEntry]] = {}

    for row in history.zip_rows():
        archive = history.library_dir / row["rel_path"]
        if not archive.is_file():
            continue
        try:
            with zipfile.ZipFile(archive) as zf:
                infos = [
                    i for i in zf.infolist()
                    if not i.is_dir() and PurePosixPath(i.filename).suffix.lower() in UNPACK_EXTENSIONS
                ]
        except (zipfile.BadZipFile, OSError):
            continue
        if not infos:
            continue  # não é um pack de comics

        item = UnpackItem(row["key"], row["title"], archive)
        for info in sorted(infos, key=lambda i: i.filename.casefold()):
            name = PurePosixPath(info.filename).name
            title = title_from_filename(name)
            if title is None:
                item.entries.append(UnpackEntry(info.filename, "no_match", info=info))
                continue
            target_dir, stem = plan_destination(base_dir, title)
            target = target_dir / f"{stem}{PurePosixPath(name).suffix.lower()}"
            entry = UnpackEntry(info.filename, "move", title=title, target=target, info=info)
            if find_existing(target_dir, stem) is not None:
                entry.result = "conflict"
            planned.setdefault(target.as_posix().casefold(), []).append(entry)
            item.entries.append(entry)
        items.append(item)

    for group in planned.values():
        if len(group) > 1:
            for entry in group:
                if entry.result == "move":
                    entry.result = "duplicate"
    return items


def unpack_packs(history: History, base_dir: Path, apply: bool) -> list[UnpackItem]:
    """Extrai os comics reconhecidos. Nunca sobrescreve nem apaga o zip."""
    items = plan_unpack(history, base_dir)
    if not apply:
        return items

    for item in items:
        with zipfile.ZipFile(item.archive) as zf:
            for entry in item.entries:
                if entry.result != "move" or entry.target is None or entry.info is None:
                    continue
                # Reaproveita a pasta criada há instantes por um nome que só difere nas maiúsculas
                entry.target = resolve_dir(base_dir, entry.target.parent.name) / entry.target.name
                try:
                    _extract(zf, entry)
                except zipfile.BadZipFile:
                    entry.result = "error"
                    entry.error = "ficheiro corrompido dentro do zip (CRC inválido)"
                    continue
                except OSError as exc:
                    entry.result = "error"
                    entry.error = str(exc)
                    continue
                entry.result = "moved"
        if item.finished:
            history.mark_extracted(item.key)
    return items


def _extract(zf: zipfile.ZipFile, entry: UnpackEntry) -> None:
    target = entry.target
    assert target is not None and entry.info is not None
    created = not target.parent.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}.part")
    try:
        with zf.open(entry.info) as source, open(partial, "wb") as out:
            shutil.copyfileobj(source, out)
        if partial.stat().st_size != entry.info.file_size:
            raise OSError("tamanho extraído diferente do esperado")
        if target.exists():
            raise OSError("o destino passou a existir")
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        if created:
            with contextlib.suppress(OSError):
                target.parent.rmdir()  # não deixa uma pasta de série vazia
        raise
    finally:
        partial.unlink(missing_ok=True)

    xml = build_comicinfo(entry.title)
    if xml is not None:
        try:
            tag_existing(target, xml)
        except OSError:
            pass  # sem metadados, mas o ficheiro está no sítio certo
