from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import repo
from .config import database_url, load_dotenv, load_ranking_profile, load_search_config
from .db import Database
from .models import STATUSES
from .pipeline import collect
from .sources import build_sources

log = logging.getLogger("jobbot")


def _wait_for_service(url: str, process: subprocess.Popen[bytes], name: str, timeout_seconds: float = 30) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error: OSError | None = None
    while time.monotonic() < deadline:
        return_code = process.poll()
        if return_code is not None:
            raise RuntimeError(f"{name} terminó durante el inicio (código {return_code}).")
        try:
            with urllib.request.urlopen(url, timeout=1):
                return_code = process.poll()
                if return_code is not None:
                    raise RuntimeError(f"{name} terminó durante el inicio (código {return_code}).")
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(
        f"{name} no respondió en {timeout_seconds:g} segundos ({last_error})."
    ) from last_error


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _ensure_port_available(port: int, service: str) -> None:
    """Fail before starting children instead of mistaking an existing server for ours."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            raise RuntimeError(
                f"El puerto {port} de {service} está ocupado o no está disponible. "
                "Si JobHunt ya está abierto, usa esa instancia. Para reiniciarlo, "
                "pulsa Ctrl+C en la terminal anterior antes de ejecutar serve de nuevo."
            ) from None


def _serve() -> int:
    project_root = Path(__file__).resolve().parents[2]
    frontend_dir = project_root / "frontend"
    vite_cli = frontend_dir / "node_modules" / "vite" / "bin" / "vite.js"
    node = shutil.which("node")

    if node is None:
        raise RuntimeError("No se encontró Node.js. Instala Node.js para ejecutar el frontend.")
    if not vite_cli.is_file():
        raise RuntimeError(
            "No se encontraron las dependencias del frontend. Ejecuta `npm ci --prefix frontend`."
        )

    api_url = "http://127.0.0.1:8000"
    frontend_url = "http://127.0.0.1:5173"
    _ensure_port_available(8000, "la API")
    _ensure_port_available(5173, "el frontend")
    processes: list[subprocess.Popen[bytes]] = []
    try:
        api_process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "jobbot.api:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
                "--reload",
                "--reload-dir",
                str(project_root / "src"),
            ],
            cwd=project_root,
        )
        processes.append(api_process)
        _wait_for_service(f"{api_url}/openapi.json", api_process, "La API")

        frontend_process = subprocess.Popen(
            [node, str(vite_cli), "--host", "127.0.0.1", "--port", "5173", "--strictPort"],
            cwd=frontend_dir,
        )
        processes.append(frontend_process)
        _wait_for_service(frontend_url, frontend_process, "El frontend", timeout_seconds=90)

        print(f"JobHunt está disponible en {frontend_url}", flush=True)
        if not webbrowser.open_new_tab(frontend_url):
            print(f"No se pudo abrir el navegador automáticamente. Visita {frontend_url}.")

        while True:
            for process, name in ((api_process, "La API"), (frontend_process, "El frontend")):
                return_code = process.poll()
                if return_code is not None:
                    raise RuntimeError(f"{name} terminó inesperadamente (código {return_code}).")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nCerrando JobHunt...", flush=True)
        return 0
    finally:
        for process in reversed(processes):
            _stop_process(process)


def _score_summary(db: Database) -> str:
    rows = db.query("select score from jobs")
    scores = [float(r["score"]) for r in rows]
    high = sum(s >= 70 for s in scores)
    mid = sum(40 <= s < 70 for s in scores)
    return f"puntaje >= 70: {high} | entre 40 y 69: {mid} | menos de 40: {len(scores) - high - mid}"


def _show(db: Database, job: dict) -> None:
    raw = json.loads(job["raw"] or "{}")
    print(f"{job['title']}")
    print(f"  Empresa:    {job['company'] or '-'}")
    print(f"  Ubicación:  {job['location'] or '-'} | modalidad: {raw.get('remote_modality') or '-'}")
    print(f"  Fuente:     {job['source']} | publicada: {job['posted_at'] or '-'}")
    print(f"  Estado:     {job['status']}")
    print(f"  URL:        {job['url']}")
    print(f"  Puntaje:    {int(job['score'])}")
    reasons = json.loads(job.get("score_detail") or "{}").get("reasons", [])
    if reasons:
        for reason in reasons:
            print(f"     {reason}")
    else:
        print("     (sin detalle: corre `python -m jobbot rank`)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobbot")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="Crea las tablas (y activa RLS si es Postgres)")
    sub.add_parser("serve", help="Inicia el API y el frontend, y abre el navegador")
    c = sub.add_parser("collect", help="Busca ofertas en las fuentes configuradas")
    c.add_argument("--sources", help="Lista separada por comas; por defecto, config/search.yml")
    c.add_argument("--strict", action="store_true", help="Devuelve error también ante cobertura parcial")
    c.add_argument("--resume-passes", type=int, choices=range(1, 6), default=2,
                   help="Máximo de pasadas de checkpoints pendientes por fuente (1–5; por defecto 2)")
    health = sub.add_parser("sources-health", help="Diagnóstico de fuentes y último ciclo completo comprobado")
    health.add_argument("--source", help="Fuente o plataforma, por ejemplo public_web")
    health.add_argument("--json", action="store_true", help="Devuelve el informe como JSON")
    sub.add_parser("rank", help="Recalcula el puntaje de todas las ofertas con config/ranking.yml")
    ls = sub.add_parser("list", help="Lista las ofertas guardadas")
    ls.add_argument("--status", choices=STATUSES)
    ls.add_argument("--limit", type=int, default=30)
    ls.add_argument("--sort", choices=("score", "recent"), default="score")
    ls.add_argument("--min-score", type=int, default=0)
    sh = sub.add_parser("show", help="Muestra una oferta y por qué tiene ese puntaje")
    sh.add_argument("job_id", help="Id completo o prefijo único")
    st = sub.add_parser("status", help="Cambia el estado de una oferta")
    st.add_argument("job_id", help="Id completo o prefijo único")
    st.add_argument("new_status", choices=STATUSES)
    args = parser.parse_args(argv)

    # En Windows la terminal puede usar una codificación que no soporta emojis ni
    # algunos símbolos de los títulos reales; así evitamos que el programa se caiga al imprimir.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    load_dotenv()
    if args.cmd == "serve":
        try:
            return _serve()
        except RuntimeError as exc:
            print(f"Error iniciando JobHunt: {exc}", file=sys.stderr)
            return 1

    db = Database(database_url())
    try:
        if args.cmd == "init-db":
            db.init_schema()
            print("Base de datos lista.")
            return 0
        if args.cmd == "sources-health":
            from .source_health import source_health
            rows = source_health(db, args.source)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, default=str, indent=2))
            else:
                for row in rows:
                    print(f"{row['source']} [{row['status']}] {row['health']['outcome']} | "
                          f"métricas: {row['metrics']} | último ciclo completo: {row['last_complete_cycle'] or 'sin evidencia'} | "
                          f"pendientes: {row['health'].get('pending_pages')} | causas: {row['failures']}")
            return 0
        db.migrate()  # agrega columnas nuevas si la base es de una versión anterior

        if args.cmd == "collect":
            query, configured = load_search_config()
            names = args.sources.split(",") if args.sources else configured
            profile = load_ranking_profile(query.keywords)
            if profile is None:
                log.warning("No se encontró config/ranking.yml: las ofertas nuevas quedan sin puntaje")
            summaries = collect(db, build_sources(names, db=db), query, profile, resume_passes=args.resume_passes)
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                from .source_health import github_summary
                github_summary(summaries, os.environ["GITHUB_STEP_SUMMARY"])
            failed = sum(s.status == "failed" or bool(s.error) for s in summaries)
            partial = sum(s.status == "partial" for s in summaries)
            log.info("Resumen: %d fuentes, %d parciales, %d con errores; %d ofertas nuevas",
                     len(summaries), partial, failed, sum(s.inserted for s in summaries))
            return 1 if failed or (args.strict and partial) else 0
        elif args.cmd == "rank":
            query, _ = load_search_config()
            profile = load_ranking_profile(query.keywords)
            if profile is None:
                print("Error: no existe config/ranking.yml", file=sys.stderr)
                return 1
            total = repo.rerank_all(db, profile)
            print(f"Ofertas recalculadas: {total}")
            print(_score_summary(db))
        elif args.cmd == "list":
            for j in repo.list_jobs(db, args.status, args.limit, args.sort, args.min_score):
                print(f"{j['id'][:8]}  {int(j['score']):>3}  {j['status']:<11} "
                      f"{j['company'][:22]:<22} {j['title'][:50]}")
        elif args.cmd == "show":
            try:
                job = repo.get_job(db, repo.resolve_job_id(db, args.job_id))
            except LookupError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            _show(db, job)
        elif args.cmd == "status":
            try:
                job_id = repo.resolve_job_id(db, args.job_id)
                repo.change_status(db, job_id, args.new_status)
            except (LookupError, ValueError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            print(f"{job_id[:8]} -> {args.new_status}")
    finally:
        db.close()
    return 0
