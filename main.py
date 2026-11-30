import argparse
import asyncio
import logging
import math
import os
import re
import sqlite3
import sys
import webbrowser
from contextlib import closing
from datetime import datetime, time as dt_time, timedelta, timezone
from itertools import islice
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table
from rich.text import Text

from src.collectors.google_forms import read_form
from src.core.config import MAX_SEARCH_HOURS, Settings
from src.core.hunt import hunt, print_ai_usage, print_evidence
from src.core.models import REJECTION_STAGES, STATUS_LABELS, CandidacyProgress, JobDetails, JobPosting, normalized
from src.filters.profile import read_profile
from src.filters.rules import evaluate_fit
from src.panel import write_panel
from src.storage.repository import Repository

ROOT = Path(__file__).resolve().parent
STATUSES = tuple(STATUS_LABELS)
STAGE_DATE_LABELS = (
    ("entrevista_em", "Entrevista"),
    ("case_em", "Case"),
    ("segunda_entrevista_em", "Segunda entrevista"),
)


def format_candidacy(status: str, progress: CandidacyProgress) -> str:
    label = STATUS_LABELS.get(status, status)
    if status == "reprovada" and progress.etapa_reprovacao:
        stage = STATUS_LABELS.get(progress.etapa_reprovacao, progress.etapa_reprovacao)
        label = f"{label} ({stage})"
    lines = [label]
    for field, field_label in STAGE_DATE_LABELS:
        if day := getattr(progress, field):
            lines.append(f"{field_label}: {day:%d/%m/%Y}")
    if status == "reprovada" and progress.motivo_reprovacao:
        reason = progress.motivo_reprovacao
        if len(reason) > 80:
            reason = reason[:79].rstrip() + "…"
        lines.append(f"Motivo: {reason}")
    return "\n".join(lines)


def review_text(path: Path, settings: Settings, console: Console) -> None:
    lines = [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError("Informe o título na primeira linha do TXT e a descrição nas seguintes.")
    title, *body = lines
    location = ""
    for line in body[:2]:
        label = re.match(r"^(?:local(?:ização)?|modalidade|regime)\s*:\s*(.+)", line, re.I)
        if label:
            location = label[1]
            break
        if len(line) < 80 and (normalized(line) in {"remoto", "remota", "remote", "home office", "presencial", "hibrido"}
                               or (not settings.remote and "," in line)):
            location = line
            break
    job = JobDetails(title=title, description="\n".join(body), source="arquivo", location=location)
    print_fit(job, settings, console)


def print_fit(job: JobDetails, settings: Settings, console: Console) -> None:
    _, records = read_profile(settings.resume)
    decision = evaluate_fit(job, settings, records)
    console.print(Text(job.title, style="bold"))
    if decision.eligible and decision.score >= settings.min_score:
        console.print(Text(f"Aprovada pelas regras · {decision.score:.1f}/10"))
    elif decision.eligible:
        console.print(Text(f"Nota abaixo do mínimo · {decision.score:.1f}/10"))
    else:
        console.print(Text("Filtrada · " + decision.reason))
    if decision.evidence:
        print_evidence(console, decision)
    else:
        console.print("Nenhuma evidência específica encontrada no perfil para os termos da vaga.")


async def review_form(link: str, settings: Settings, console: Console) -> None:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FindJobsBR/0.1; public job listings)"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(18, connect=8), headers=headers) as client:
        form = await read_form(client, link, settings.roles)
    if job := form.posting():
        console.print("Google Forms aberto na consulta")
        print_fit(job, settings, console)
        return
    if form.details and form.details.title:
        console.print(Text(form.details.title, style="bold"))
    messages = {
        "closed": "Inscrições encerradas ou formulário removido.",
        "listed": "Leitura pública indisponível. O link pode exigir login ou estar temporariamente inacessível.",
        "unrelated": "O formulário não corresponde a uma candidatura para os cargos do perfil.",
        "auxiliary": "O link leva a um formulário auxiliar ou de outro assunto.",
        "open": "Formulário aberto. O título e a apresentação são insuficientes para confirmar uma vaga de desenvolvimento.",
    }
    console.print(messages[form.status])


def choose_hours() -> int | None:
    print("Período da busca em horas. Use 24 para um dia, 168 para uma semana ou 720 para 30 dias.")
    while True:
        try:
            value = input("Horas (Enter para usar a busca padrão) ").strip()
        except EOFError:
            return None
        if not value:
            return None
        try:
            hours = int(value)
            if 1 <= hours <= MAX_SEARCH_HOURS:
                return hours
        except ValueError:
            pass
        print(f"Informe um número inteiro de 1 a {MAX_SEARCH_HOURS}.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Encontre vagas de entrada em desenvolvimento.")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml", help="Arquivo YAML de perfil")
    period = parser.add_mutually_exclusive_group()
    period.add_argument("--hours", type=int, metavar="HORAS", help="Buscar nas últimas 1 a 720 horas, inclusive para Forms")
    period.add_argument("--escolher-periodo", action="store_true", help="Escolher no terminal quantas horas buscar")
    parser.add_argument("--skip-ai", action="store_true", help="Usar somente regras e stack")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Simular a coleta em memória")
    mode.add_argument("--diaria", action="store_true", help="Coletar se ainda não houve uma busca bem-sucedida hoje")
    mode.add_argument("--alarme", choices=("manha", "noite"), help="Executar janela automática da manhã (dia anterior) ou noite (dia atual)")
    mode.add_argument("--painel", action="store_true", help="Gerar o painel com o histórico já salvo")
    parser.add_argument("--abrir", action="store_true", help="Abrir o painel no navegador ao concluir")
    mode.add_argument("--list", action="store_true", help="Mostrar as últimas 50 oportunidades aprovadas ou acompanhadas")
    mode.add_argument("--uso-ia", action="store_true", help="Mostrar chamadas e tokens das últimas 24 horas neste computador")
    mode.add_argument("--avaliar-arquivo", type=Path, metavar="VAGA.txt", help="Conferir perfil e evidências para um anúncio em texto, localmente")
    mode.add_argument("--avaliar-formulario", metavar="URL", help="Conferir pelo link público o cargo e a compatibilidade com o perfil")
    mode.add_argument("--status", nargs=2, metavar=("ID", "STATUS"), help="Atualizar a candidatura pelo ID numérico")
    parser.add_argument("--entrevista-em", metavar="AAAA-MM-DD", help="Data da entrevista com --status")
    parser.add_argument("--case-em", metavar="AAAA-MM-DD", help="Data do case com --status")
    parser.add_argument("--segunda-entrevista-em", metavar="AAAA-MM-DD", help="Data da segunda entrevista com --status")
    parser.add_argument("--etapa-reprovacao", choices=REJECTION_STAGES,
                        help="Etapa em que a candidatura foi reprovada, com --status")
    parser.add_argument("--motivo-reprovacao", help="Motivo da reprovação com --status")
    args = parser.parse_args()
    changes = {field: value or None for field in CandidacyProgress.model_fields
               if (value := getattr(args, field)) is not None}
    if changes and not args.status:
        parser.error("Os detalhes da candidatura acompanham --status.")
    if (args.hours is not None or args.escolher_periodo) and (
            args.alarme or args.painel or args.list or args.uso_ia or args.avaliar_arquivo or args.avaliar_formulario or args.status):
        parser.error("A escolha do período acompanha uma coleta manual, --diaria ou --dry-run.")
    if args.hours is not None and not 1 <= args.hours <= MAX_SEARCH_HOURS:
        parser.error(f"--hours deve estar entre 1 e {MAX_SEARCH_HOURS}")
    if args.status and (not args.status[0].isdecimal() or len(args.status[0]) > 19
                        or not 1 <= int(args.status[0]) <= 2**63 - 1 or args.status[1] not in STATUSES):
        parser.error("--status requer ID numérico e um dos valores: " + ", ".join(STATUSES))
    if args.abrir and (args.dry_run or args.list or args.uso_ia or args.avaliar_arquivo or args.avaliar_formulario or args.status):
        parser.error("--abrir acompanha a coleta, --diaria ou --painel")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s · %(name)s · %(message)s")
    load_dotenv(ROOT / ".env", override=False)
    console = Console(highlight=False)
    repo = None
    try:
        settings = Settings.read(args.config.resolve())
        if args.avaliar_formulario:
            asyncio.run(review_form(args.avaliar_formulario, settings, console))
            return 0
        if args.avaliar_arquivo:
            review_text(args.avaliar_arquivo, settings, console)
            return 0
        progress_changes = CandidacyProgress.model_validate(changes) if args.status else None
        repo = Repository.for_settings(settings, preview=args.dry_run or args.list or args.uso_ia or args.painel)
        if args.uso_ia:
            print_ai_usage(console, repo, settings)
            return 0
        if args.list:
            table = Table("ID", "Vaga", "Fonte", "Candidatura", "Anúncio / Google Forms", header_style="cyan")
            for row in islice(repo.panel_jobs(settings.remote), 50):
                job = JobPosting.model_validate_json(row["posting"])
                progress = CandidacyProgress.model_validate_json(row["progress"] or "{}")
                links = job.url + ("\nGoogle Forms · " + job.active_form if job.active_form and job.active_form != job.url else "")
                table.add_row(str(row["id"]), Text(job.title), job.source, Text(format_candidacy(row["status"], progress)), Text(links))
            console.print(table)
            return 0
        if args.status:
            ok = repo.update_status(int(args.status[0]), args.status[1], progress_changes) is not None
            if ok:
                write_panel(repo, settings.database.parent, settings)
            console.print("Registro atualizado." if ok else "Nenhum registro aplicável para esse ID.")
            return 0 if ok else 1
        chosen_hours = choose_hours() if args.escolher_periodo else args.hours
        hours = chosen_hours or settings.hours
        if args.dry_run:
            return asyncio.run(hunt(settings, repo, hours, True, args.skip_ai, console, extend_forms=chosen_hours is None))
        code = 0
        if args.painel:
            panel = write_panel(repo, settings.database.parent, settings)
        else:
            # A tarefa do Windows e a abertura manual podem chegar no mesmo minuto.
            # Um banco separado mantém a leitura das vagas livre durante a coleta.
            gate = settings.database.with_name(settings.database.name + ".lock")
            with closing(sqlite3.connect(gate, timeout=1800)) as lock:
                lock.execute("BEGIN EXCLUSIVE")
                if args.alarme:
                    br = ZoneInfo("America/Sao_Paulo")
                    now_br = datetime.now(br)
                    slot_key = f"alarme_{args.alarme}"
                    cp = repo.checkpoint(slot_key)
                    slot_done = bool(cp and cp.astimezone(br).date() == now_br.date())
                    if not slot_done:
                        cp_m = repo.checkpoint("alarme_manha")
                        morning_done = bool(cp_m and cp_m.astimezone(br).date() == now_br.date())
                        if args.alarme == "manha" or not morning_done:
                            y_mid = datetime.combine(now_br.date() - timedelta(days=1), dt_time(0, 0), tzinfo=br)
                            hours = max(26, min(72, math.ceil((now_br - y_mid).total_seconds() / 3600) + 2))
                        else:
                            t_mid = datetime.combine(now_br.date(), dt_time(0, 0), tzinfo=br)
                            hours = max(12, min(30, math.ceil((now_br - t_mid).total_seconds() / 3600) + 1))
                        code = asyncio.run(hunt(settings, repo, hours, False, args.skip_ai, console))
                        if code == 0 and repo.hunt_complete(repo.last_hunt()):
                            repo.complete(slot_key, datetime.now(timezone.utc))
                        elif code == 0:
                            console.print("Coleta parcial. O horário permanece pendente.")
                            code = 2
                else:
                    last = repo.last_hunt()
                    br = ZoneInfo("America/Sao_Paulo")
                    done_today = (repo.hunt_complete(last) and
                                  datetime.fromisoformat(last["finished"]).astimezone(br).date() == datetime.now(br).date())
                    if chosen_hours is not None or not args.diaria or not done_today:
                        code = asyncio.run(hunt(settings, repo, hours, False, args.skip_ai, console, extend_forms=chosen_hours is None))
                panel = write_panel(repo, settings.database.parent, settings)
        console.print(Text(f"Painel local · {panel}"))
        if args.abrir:
            webbrowser.open(panel.resolve().as_uri())
        return code
    except (OSError, ValueError, sqlite3.Error, yaml.YAMLError) as error:
        console.print(Text(f"Falha: {error}", style="red"))
        return 1
    finally:
        if repo:
            repo.db.close()


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = sys.stdout
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
