"""Interface web (Flask). Corre num único processo: a fila de downloads vive em memória."""
import hmac
import os
import secrets
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from config import DATA_DIR
from history import (
    GETCOMICS_DOMAINS,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_MANUAL,
    STATUS_MISSING,
    issue_key,
)
from jobs import QUEUED, RUNNING, DownloadQueue
from service import ComicService

PACK_CACHE_SECONDS = 600
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# estado -> (texto, classe CSS)
STATUS_LABELS = {
    STATUS_DOWNLOADED: ("✓ descarregada", "ok"),
    STATUS_FAILED: ("✗ falhou", "bad"),
    STATUS_MANUAL: ("manual", "warn"),
    STATUS_MISSING: ("✗ ficheiro em falta", "warn"),
    QUEUED: ("⏳ na fila", "info"),
    RUNNING: ("⬇ a descarregar", "info"),
}

# resultado da importação manual -> (texto, classe CSS)
MANUAL_RESULTS = {
    "move": ("vai para", "ok"),
    "moved": ("importado para", "ok"),
    "no_match": ("sem correspondência com uma edição manual", "warn"),
    "ambiguous": ("ambíguo, pode ser", "warn"),
    "duplicate": ("há mais de um ficheiro para esta edição", "warn"),
    "conflict": ("já existe um ficheiro no destino", "bad"),
}

# resultado ao descompactar um pack -> (texto, classe CSS)
UNPACK_RESULTS = {
    "move": ("vai para", "ok"),
    "moved": ("extraído para", "ok"),
    "no_match": ("nome não reconhecido, fica no zip", "warn"),
    "duplicate": ("outro ficheiro vai para o mesmo destino", "warn"),
    "conflict": ("já existe na biblioteca", "dim"),
    "error": ("erro ao extrair", "bad"),
}


def _manual_row(item) -> dict:
    text, css = MANUAL_RESULTS[item.result]
    if item.target is not None:
        detail = f"{item.target.parent.name}/{item.target.name}"
    else:
        detail = item.title
    return {
        "name": item.file.name,
        "text": text,
        "css": css,
        "detail": detail,
        "movable": item.result == "move",
    }


def _unpack_view(item) -> dict:
    rows = []
    for entry in item.entries:
        text, css = UNPACK_RESULTS[entry.result]
        detail = f"{entry.target.parent.name}/{entry.target.name}" if entry.target else ""
        rows.append({"name": PurePosixPath(entry.name).name, "text": text, "css": css, "detail": detail})
    movable = sum(1 for e in item.entries if e.result == "move")
    return {"title": item.title, "rows": rows, "movable": movable}


# filtros da página inicial: chave -> texto
PACK_FILTERS = {
    "": "Todos",
    "complete": "Completos",
    "partial": "Parciais",
    "none": "Nada transferido",
    "manual": "Com downloads manuais",
}


def _pack_matches(filtro: str, info: dict | None) -> bool:
    """Packs ainda não abertos não têm registo e contam como «nada transferido»."""
    state = info["state"] if info else "none"
    if filtro == "complete":
        return state == "complete"
    if filtro == "partial":
        return state == "partial"
    if filtro == "none":
        return state == "none"
    if filtro == "manual":
        return bool(info and info["manual"])
    return True


def _is_getcomics_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and any(
        host == d or host.endswith(f".{d}") for d in GETCOMICS_DOMAINS
    )


def _load_secret_key(data_dir: Path) -> str:
    """Chave das sessões, guardada em disco para os logins sobreviverem a um reinício."""
    path = data_dir / "secret_key"
    try:
        return path.read_text().strip()
    except OSError:
        key = secrets.token_hex(32)
        data_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(key)
        return key


def create_app(
    service: ComicService,
    queue: DownloadQueue,
    password: str | None = None,
    secret_key: str | None = None,
) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = secret_key or _load_secret_key(DATA_DIR)
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_HTTPONLY"] = True

    pack_cache: dict[str, tuple[float, list[dict]]] = {}

    def load_pack(url: str, title: str) -> list[dict]:
        cached = pack_cache.get(url)
        if cached and time.monotonic() - cached[0] < PACK_CACHE_SECONDS:
            return cached[1]
        issues = service.load_pack({"url": url, "title": title})
        pack_cache[url] = (time.monotonic(), issues)
        return issues

    @app.context_processor
    def auth_state():
        return {
            "auth_required": password is not None,
            "logged_in": password is None or bool(session.get("auth")),
        }

    @app.before_request
    def require_login():
        if password is None or request.endpoint in ("login", "static"):
            return None
        if session.get("auth"):
            return None
        if request.headers.get("HX-Request"):
            return Response(status=401, headers={"HX-Redirect": url_for("login")})
        return redirect(url_for("login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            given = request.form.get("password", "")
            if password is not None and hmac.compare_digest(given.encode(), password.encode()):
                session["auth"] = True
                return redirect(url_for("index"))
            time.sleep(1)  # trava tentativas de adivinhar a palavra-passe
            flash("Palavra-passe errada.", "bad")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    def index():
        page = max(1, request.args.get("page", 1, type=int))
        filtro = request.args.get("filtro", "")
        if filtro not in PACK_FILTERS:
            filtro = ""
        packs, error, notice, pack_states = [], None, None, {}
        try:
            packs = service.list_packs(page)
            if not packs:
                error = f"A página {page} não tem artigos ou não existe."
            else:
                pack_states = service.pack_states([p["title"] for p in packs])
        except Exception as exc:
            error = f"Erro ao carregar a página {page}: {exc}"

        filters = [
            (key, label, sum(1 for p in packs if _pack_matches(key, pack_states.get(p["title"]))))
            for key, label in PACK_FILTERS.items()
        ]
        shown = [p for p in packs if _pack_matches(filtro, pack_states.get(p["title"]))]
        if packs and not shown:
            notice = "Nenhum pack desta página corresponde ao filtro."
        return render_template(
            "packs.html", packs=shown, page=page, error=error, notice=notice, pack_states=pack_states,
            filtro=filtro, filters=filters,
        )

    def pack_rows(url: str, title: str):
        issues = load_pack(url, title)
        statuses = service.issue_statuses(title, issues)
        in_queue = queue.states()
        rows = []
        for n, issue in enumerate(issues):
            state = in_queue.get(issue_key(issue["article_url"])) or statuses.get(issue["article_url"])
            text, css = STATUS_LABELS.get(state, ("-", ""))
            rows.append({"n": n, "title": issue["title"], "status": text, "css": css})
        done = sum(1 for s in statuses.values() if s == STATUS_DOWNLOADED)
        return rows, done

    @app.route("/pack")
    def pack():
        url = request.args.get("url", "")
        title = request.args.get("title", "") or url
        if not _is_getcomics_url(url):
            abort(400)
        try:
            rows, done = pack_rows(url, title)
        except Exception as exc:
            flash(f"Erro ao ler o artigo: {exc}", "bad")
            return redirect(url_for("index"))
        return render_template(
            "pack.html", url=url, title=title, rows=rows, done=done, base_dir=service.base_dir
        )

    @app.route("/pack/status")
    def pack_status():
        url = request.args.get("url", "")
        title = request.args.get("title", "") or url
        if not _is_getcomics_url(url):
            abort(400)
        try:
            rows, done = pack_rows(url, title)
        except Exception as exc:
            flash(f"Erro ao ler o artigo: {exc}", "bad")
            return Response(status=200, headers={"HX-Redirect": url_for("index")})
        return render_template("_pack_status.html", rows=rows, done=done)

    @app.post("/enqueue")
    def enqueue():
        url = request.form.get("url", "")
        title = request.form.get("title", "") or url
        mode = request.form.get("mode", "")
        if not _is_getcomics_url(url):
            abort(400)

        try:
            issues = load_pack(url, title)
        except Exception as exc:
            flash(f"Erro ao ler o artigo: {exc}", "bad")
            return redirect(url_for("index"))

        if mode in ("pending", "all"):
            statuses = service.issue_statuses(title, issues)
            chosen = service.select_issues(issues, statuses, mode)
        elif mode == "selected":
            indices = {
                int(v) for v in request.form.getlist("i") if v.isdigit() and int(v) < len(issues)
            }
            chosen = [issues[i] for i in sorted(indices)]
        else:
            abort(400)

        if not chosen:
            flash("Não há edições para descarregar com esta escolha.", "warn")
        else:
            result = queue.enqueue(title, chosen)
            added = len(chosen) - result.skipped
            note = f" ({result.skipped} já estavam na fila)" if result.skipped else ""
            if result.job is None:
                flash("Todas as edições escolhidas já estão na fila.", "warn")
            elif result.ahead:
                flash(f"{added} edição(ões) em fila{note}. Há {result.ahead} trabalho(s) à frente.", "ok")
            else:
                flash(f"{added} edição(ões) adicionada(s){note}. O download começa já.", "ok")
        return redirect(url_for("pack", url=url, title=title))

    @app.route("/unpack")
    def unpack_page():
        items = service.unpack_packs(apply=False)
        return render_template("unpack.html", items=[_unpack_view(item) for item in items])

    @app.post("/unpack")
    def unpack_apply():
        items = service.unpack_packs(apply=True)
        moved = sum(1 for item in items for e in item.entries if e.result == "moved")
        left = sum(1 for item in items for e in item.entries if e.result in ("no_match", "duplicate", "error"))
        errors = [
            f"{PurePosixPath(e.name).name}: {e.error}"
            for item in items for e in item.entries if e.result == "error"
        ]
        if not items:
            flash("Não há packs em .zip por descompactar.", "warn")
        elif moved:
            note = f" {left} ficheiro(s) ficaram por arrumar." if left else ""
            flash(f"{moved} comic(s) extraído(s) e arrumado(s).{note}", "ok" if not left else "warn")
        else:
            flash("Nenhum comic foi extraído.", "warn")
        for message in errors[:5]:
            flash(f"Erro ao extrair {message}", "bad")
        return redirect(url_for("unpack_page"))

    @app.route("/manual/pending")
    def manual_pending():
        groups: dict[str, list[dict]] = {}
        for item in service.manual_pending():
            groups.setdefault(item["pack"] or "Sem pack", []).append(item)
        total = sum(len(items) for items in groups.values())
        return render_template("manual_pending.html", groups=groups, total=total)

    @app.route("/manual")
    def manual():
        rows = [_manual_row(item) for item in service.manual_import(apply=False)]
        return render_template("manual.html", rows=rows, inbox=service.inbox_dir.name)

    @app.post("/manual")
    def manual_apply():
        items = service.manual_import(apply=True)
        moved = sum(1 for item in items if item.result == "moved")
        left = len(items) - moved
        if not items:
            flash("Não há ficheiros na pasta de entrada.", "warn")
        elif moved:
            note = f" {left} ficheiro(s) ficaram por importar." if left else ""
            flash(f"{moved} ficheiro(s) importado(s).{note}", "ok" if not left else "warn")
        else:
            flash("Nenhum ficheiro foi importado.", "warn")
        return redirect(url_for("manual"))

    @app.post("/enqueue-packs")
    def enqueue_packs():
        page = max(1, request.form.get("page", 1, type=int))
        selected = sorted({int(v) for v in request.form.getlist("p") if v.isdigit()})
        if not selected:
            flash("Marca pelo menos um pack.", "warn")
            return redirect(url_for("index", page=page))

        queued = edicoes = complete = 0
        errors: list[str] = []
        for n in selected:
            url = request.form.get(f"url_{n}", "")
            title = request.form.get(f"title_{n}", "") or url
            if not _is_getcomics_url(url):
                continue
            try:
                issues = load_pack(url, title)
            except Exception:
                errors.append(title)
                continue
            statuses = service.issue_statuses(title, issues)
            chosen = service.select_issues(issues, statuses, "pending")
            if not chosen:
                complete += 1
                continue
            result = queue.enqueue(title, chosen)
            if result.job is not None:
                queued += 1
                edicoes += len(chosen) - result.skipped

        parts = []
        if queued:
            parts.append(f"{queued} pack(s) em fila, com {edicoes} edição(ões) por descarregar")
        if complete:
            parts.append(f"{complete} já estavam completos")
        if errors:
            parts.append(f"não consegui ler: {', '.join(errors)}")
        message = "; ".join(parts)
        flash(f"{message[0].upper()}{message[1:]}." if parts else "Nada para descarregar.", "ok" if queued and not errors else "warn")
        return redirect(url_for("queue_page" if queued else "index", **({} if queued else {"page": page})))

    @app.route("/queue")
    def queue_page():
        return render_template("queue.html", **queue.snapshot())

    @app.route("/queue/panel")
    def queue_panel():
        return render_template("_queue_panel.html", **queue.snapshot())

    @app.route("/queue/summary")
    def queue_summary():
        return render_template("_summary.html", **queue.snapshot())

    @app.post("/queue/cancel/<int:job_id>")
    def queue_cancel(job_id: int):
        if not queue.cancel(job_id):
            flash("Esse trabalho já terminou.", "warn")
        return redirect(url_for("queue_page"))

    return app


def main() -> None:
    from waitress import serve

    host = os.environ.get("WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("WEB_PORT", "8080"))
    password = os.environ.get("WEB_PASSWORD") or None

    if password is None and host not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"WEB_HOST={host} expõe a aplicação na rede. Define WEB_PASSWORD para a proteger, "
            "ou usa WEB_HOST=127.0.0.1."
        )

    service = ComicService()
    queue = DownloadQueue(service)
    app = create_app(service, queue, password)
    print(f"A servir em http://{host}:{port}  (biblioteca: {service.base_dir})")
    serve(app, host=host, port=port, threads=8)


if __name__ == "__main__":
    main()
