import asyncio
import json
import logging
import os
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx
from rich.console import Console
from rich.table import Table
from rich.text import Text

from src.collectors.base import Context
from src.collectors.careers import Amazon, Ashby, Greenhouse, Himalayas, ProgramaThor, WeWorkRemotely
from src.collectors.community import Communities
from src.collectors.github import Github
from src.collectors.google_forms import different_form_role, read_form, resolve_application_form
from src.collectors.gupy import Gupy
from src.collectors.hackernews import HackerNews
from src.collectors.jobspy import JobSpy
from src.collectors.portals import HtmlBoard, Nube, fetch_full_description
from src.collectors.web import WebSearch
from src.core.config import Settings
from src.core.forms import AUXILIARY_FORM, application_form, google_form_url
from src.core.models import FORM_SECTION, Decision, JobPosting, normalized, plain
from src.filters.ai import PRIORITY, assess
from src.filters.profile import read_profile
from src.filters.rules import TIME_FILTERS, contains_any, evaluate, evaluate_application, evaluate_fit, publication_rejection
from src.storage.repository import Repository

COLLECTORS = {"gupy": Gupy, "github": Github, "linkedin": JobSpy, "indeed": JobSpy,
              "infojobs": HtmlBoard, "vagascom": HtmlBoard, "nube": Nube, "programathor": ProgramaThor, "amazon": Amazon,
              "greenhouse": Greenhouse, "ashby": Ashby, "himalayas": Himalayas,
              "comunidades": Communities, "web": WebSearch, "hackernews": HackerNews, "weworkremotely": WeWorkRemotely}
log = logging.getLogger("busca")
FORM_LABELS = {
    "listed": "Formulário não verificado",
    "closed": "Formulário ou prazo encerrado",
    "unrelated": "Vaga de desenvolvimento não confirmada no formulário",
    "auxiliary": "Formulário auxiliar",
}


def print_evidence(console: Console, decision: Decision):
    for item in decision.evidence:
        console.print(Text(f"  {item.kind} · {', '.join(item.terms)}", style="bold"))
        console.print(Text(f"    {item.fact}"))
        console.print(Text(f"    Fonte: {item.source}", style="dim"))


def print_ai_usage(console: Console, repo: Repository, settings: Settings):
    calls, tokens = repo.ai_usage()
    console.print(f"IA remota · últimas 24 h neste banco · {calls}/{settings.ai_budget.requests_per_24h} chamadas "
                  f"e {tokens}/{settings.ai_budget.tokens_per_24h} tokens contabilizados.")


async def verify_form(job, ctx, checks, repo):
    link = job.form_url
    if job.ad_closed(ctx.now):
        job.form_status, job.form_checked_at = "closed", ctx.now
        return
    previous_details = job.form_details
    if link not in checks:
        checks[link] = asyncio.create_task(read_form(ctx.client, link, ctx.settings.roles))
    form = await checks[link]
    checks.setdefault(form.url, checks[link])
    job.form_listed_url = job.form_listed_url or link
    job.form_url, job.form_status, job.form_details = form.url, form.status, form.details
    job.form_checked_at = datetime.now(timezone.utc)
    direct = bool(google_form_url(job.url))
    if not direct and form.job_opening and form.details and different_form_role(job.title, form.details.title):
        job.form_status = "unrelated"
    if form.status == "open" and form.details and not (form.job_opening or form.recruitment):
        job.form_status = "unrelated" if direct else "listed"
    if (form.status in ("listed", "closed") and previous_details
            and AUXILIARY_FORM.search(plain(previous_details.title))):
        job.form_status = "auxiliary"
    if job.form_status == "listed":
        for row in repo.lookup(job):
            previous = JobPosting.model_validate_json(row["posting"])
            if previous.form_url and link in (previous.form_url, previous.form_listed_url or application_form(previous.ad_description)):
                job.form_url, job.form_details = previous.form_url, previous.form_details
                if previous.form_status in ("closed", "unrelated", "auxiliary"):
                    job.form_status = previous.form_status
                elif previous.form_details and AUXILIARY_FORM.search(plain(previous.form_details.title)):
                    job.form_status = "auxiliary"
                break
    if direct and form.status == "open":
        if form.job_opening and form.details:
            job.title, job.description = form.details.title, form.details.description
            if form.full_description:
                job.full_description = form.full_description
        else:
            job.form_status = "unrelated"
    elif not direct:
        if job.form_status == "open" and form.full_description:
            base = (job.full_description or job.description).split(FORM_SECTION, 1)[0].strip()
            key = normalized(form.full_description)
            if key and f" {key} " not in f" {normalized(base)} ":
                job.full_description = f"{base}{FORM_SECTION}{form.full_description}" if base else form.full_description
        elif job.form_status == "unrelated" and FORM_SECTION in job.full_description:
            cleaned = job.full_description.split(FORM_SECTION, 1)[0].strip()
            job.full_description = "" if cleaned == job.description.strip() else cleaned


async def refresh_saved_forms(ctx, repo, checks, records=None):
    accepted = set()
    for row in repo.forms_due(ctx.form_cutoff, ctx.now - timedelta(hours=12), ctx.settings.results_per_search):
        job = JobPosting.model_validate_json(row["posting"])
        await verify_form(job, ctx, checks, repo)
        if row["eligible_at"] is None:
            decision = evaluate(job, ctx.settings, ctx.cutoff, ctx.now, ctx.last_nube, records,
                                first_seen=datetime.fromisoformat(row["collected_at"]), form_cutoff=ctx.form_cutoff)
        else:
            decision = evaluate_application(job, ctx.settings, records, now=ctx.now)
        repo.record(job, decision, ctx.now)
        if decision.eligible and job.verified_form:
            accepted.add(job.url)
    return accepted


async def enrich_portal_description(job: JobPosting, ctx: Context, repo: Repository, pages: dict, dry: bool) -> None:
    if job.full_description or job.ad_closed(ctx.now):
        return
    cached = repo.db.execute("SELECT posting FROM jobs WHERE url=?", (job.url,)).fetchone()
    previous = JobPosting.model_validate_json(cached["posting"]) if cached else None
    prior_text = previous.full_description.partition(FORM_SECTION)[0].strip() if previous else ""
    same_summary = previous and previous.description == job.description
    fresh = same_summary and prior_text and previous.detail_checked_at and previous.detail_checked_at >= ctx.now - timedelta(days=1)
    key = (job.url, job.description)
    if key not in pages:
        detail, checked_at = prior_text, previous.detail_checked_at if same_summary else None
        expiry = previous.expires_at if same_summary else None
        has_form = bool(job.form_url or application_form(job.description))
        cutoff = ctx.form_cutoff if has_form else ctx.cutoff
        in_window = bool(job.published_at and cutoff <= job.published_at <= ctx.now) or (not job.published_at and has_form)
        if not dry and not fresh and in_window and contains_any(job.title, ctx.settings.roles):
            fit = evaluate_fit(job, ctx.settings)
            if fit.eligible or fit.reason in (
                "Nível de entrada não identificado",
                "Trabalho remoto não confirmado no anúncio",
                "Desenvolvimento sem evidência de software",
                "Localização fora do perfil",
            ):
                if fetched := await fetch_full_description(ctx.client, job):
                    detail, checked_at, expiry = fetched, ctx.now, job.expires_at
                elif job.expires_at:
                    expiry = job.expires_at
        pages[key] = detail, checked_at, expiry
    job.full_description, job.detail_checked_at, expiry = pages[key]
    job.expires_at = job.expires_at or expiry


async def review_finalists(client, candidates, provider, resume, repo, settings, dry):
    remaining = settings.ai_budget.finalists_per_run
    for job, local in sorted(candidates, key=lambda pair: (not bool(pair[0].active_form), pair[0].form_status != "open",
                                                           -pair[1].score, pair[0].url)):
        options = dict(repo=repo, limits=settings.ai_budget)
        result = await assess(client, provider, resume, job, local, preview=True, **options)
        if not result.analysis and not dry:
            detail = plain(job.profile_details.description)
            if remaining == 0 or len(detail.split()) < 8 or not (local.skills or local.evidence or PRIORITY.search(detail)):
                continue
            remaining -= 1
            result = await assess(client, provider, resume, job, local, **options)
        repo.record(job, result, datetime.now(timezone.utc))


async def hunt(settings: Settings, repo: Repository, hours: int, dry: bool, skip_ai: bool,
               console: Console, *, extend_forms: bool = True) -> int:
    now = datetime.now(timezone.utc)
    provider = "none" if skip_ai else (os.getenv("AI_PROVIDER") or "none").strip().lower()
    if provider not in {"none", "gemini", "groq", "openai", "ollama"}:
        raise ValueError("AI_PROVIDER inválido no .env")
    try:
        resume, records = read_profile(settings.resume)
    except OSError:
        resume, records = "", []
    if not resume and provider != "none":
        log.warning("Currículo indisponível. A rodada utilizará a nota por regras.")
    console.print(f"[bold cyan]Busca de vagas[/]  ·  {hours} h  ·  " +
                  ("prévia" if dry else "coleta") + f"  ·  IA {provider}")
    user_agent = "Mozilla/5.0 (compatible; FindJobsBR/0.1; public job listings)"
    async with httpx.AsyncClient(timeout=httpx.Timeout(18, connect=8), follow_redirects=True,
                                 headers={"User-Agent": user_agent}) as public, httpx.AsyncClient(timeout=35) as private:
        ctx = Context(settings, now, hours, repo.checkpoint("nube"), repo.seen_urls("nube"), public, extend_forms)
        sources = [COLLECTORS[name](name, ctx) for name in dict.fromkeys(settings.sources)]
        form_checks = {}
        description_pages = {}

        async def ingest(collector):
            count = 0
            accepted = set()
            forms = set()
            form_results = {}
            async for job in collector.collect():
                count += 1
                observed = datetime.now(timezone.utc)
                if job.source in ("infojobs", "vagascom"):
                    await enrich_portal_description(job, ctx, repo, description_pages, dry)
                if not job.form_url and job.source != "himalayas":
                    job.form_url = application_form(job.ad_description)
                    if not job.form_url:
                        job.form_url, job.form_listed_url = await resolve_application_form(job.ad_description, ctx, form_checks)
                if job.form_url and job.precision == "unknown" and not job.published_at:
                    job.precision = "first_seen"
                first_seen = observed
                if job.precision == "first_seen" and (matches := repo.lookup(job)):
                    first_seen = min(datetime.fromisoformat(row["collected_at"]) for row in matches)
                if job.form_url and job.form_status == "listed":
                    if not publication_rejection(job, ctx.cutoff, observed, ctx.last_nube, first_seen, ctx.form_cutoff):
                        await verify_form(job, ctx, form_checks, repo)
                elif job.form_status == "open":
                    job.form_checked_at = observed
                decision = evaluate(job, settings, ctx.cutoff, observed, ctx.last_nube, records,
                                    first_seen=first_seen, form_cutoff=ctx.form_cutoff)
                job_id = repo.record(job, decision, observed, keep_approved=decision.reason in TIME_FILTERS)
                if decision.eligible:
                    saved = repo.db.execute("SELECT posting,decision,collected_at FROM jobs WHERE id=?", (job_id,)).fetchone()
                    original = JobPosting.model_validate_json(saved["posting"])
                    if original.url != job.url:
                        job = original
                        decision = Decision.model_validate_json(saved["decision"])
                        if decision.eligible:
                            decision = evaluate(job, settings, ctx.cutoff, observed, ctx.last_nube, records,
                                                first_seen=datetime.fromisoformat(saved["collected_at"]), form_cutoff=ctx.form_cutoff)
                if decision.eligible:
                    accepted.add(job.url)
                    if job.verified_form:
                        forms.add(job.url)
                if job.form_url:
                    reason = "" if job.verified_form and decision.eligible else (
                        FORM_LABELS.get(job.form_status, "Formulário não verificado")
                        if decision.eligible or job.form_status == "auxiliary" else decision.reason
                    )
                    form_results[job.url] = (bool(job.verified_form), reason)
            if collector.name == "nube" and collector.successes and not collector.errors:
                repo.complete("nube", now)
            discarded = getattr(collector, "form_discards", {})
            reasons = Counter(FORM_LABELS[status] for status in discarded.values())
            reasons.update(reason for _, reason in form_results.values() if reason)
            stat = {"source": collector.name, "read": count, "approved": len(accepted), "forms": len(forms),
                    "forms_found": len(form_results) + len(discarded),
                    "forms_open": sum(verified for verified, _ in form_results.values()),
                    "form_reasons": dict(reasons), "queries_ok": collector.successes,
                    "queries_failed": collector.failed_queries, "errors": collector.errors}
            if isinstance(collector, WebSearch):
                stat.update(index_results=collector.index_results, pages_read=collector.pages_read)
            return stat, accepted, forms

        outcomes = await asyncio.gather(*(ingest(c) for c in sources))
        refreshed = await refresh_saved_forms(ctx, repo, form_checks, records)
        closed_forms = {link for collector in sources for link in getattr(collector, "closed_forms", ())}
        for link, check in form_checks.items():
            inspection = await check
            if inspection.status == "closed":
                closed_forms.update((link, inspection.url))
        finished = datetime.now(timezone.utc)
        repo.confirm_form_closures(closed_forms, settings, finished, records)
        urls = refreshed | {url for _, accepted, _ in outcomes for url in accepted}
        final_ids = {}
        verified_ids = set()
        candidates = {}
        for row in repo.db.execute(
            """SELECT a.alias, j.* FROM aliases a JOIN jobs j ON j.id=a.job_id
               WHERE a.alias IN (SELECT 'url:' || value FROM json_each(?))""", (json.dumps(sorted(urls)),)
        ):
            job_id = row["id"]
            if job_id not in candidates:
                job = JobPosting.model_validate_json(row["posting"])
                decision = Decision.model_validate_json(row["decision"])
                if not decision.eligible or not evaluate(job, settings, ctx.cutoff, finished, ctx.last_nube, records,
                                                        first_seen=datetime.fromisoformat(row["collected_at"]),
                                                        form_cutoff=ctx.form_cutoff).eligible:
                    continue
                candidates[job_id] = (job, decision)
                if job.verified_form:
                    verified_ids.add(job_id)
            final_ids[row["alias"][4:]] = job_id
        stats = []
        for stat, accepted, forms in outcomes:
            stat["approved"] = len({final_ids[url] for url in accepted if url in final_ids})
            stat["forms"] = len({final_ids[url] for url in forms if url in final_ids} & verified_ids)
            stats.append(stat)
        if provider != "none" and resume:
            await review_finalists(private, candidates.values(), provider, resume, repo, settings, dry)
        summary = Table("Fonte", "Lidas", "Aprovadas", "Forms encontrados", "Verificados abertos",
                        "Forms aprovados", "Erros", header_style="cyan", expand=False)
        for stat in stats:
            summary.add_row(stat["source"], *(str(stat[key]) for key in
                            ("read", "approved", "forms_found", "forms_open", "forms", "errors")))
        console.print(summary)
        form_reasons = Counter()
        for stat in stats:
            form_reasons.update(stat["form_reasons"])
        for reason, count in form_reasons.most_common():
            console.print(Text(f"  Forms · {reason} · {count}"))
        successful = sum(bool(source.successes) for source in sources)
        result_ids = None if extend_forms else set(candidates)
        if not dry:
            repo.finish_hunt(hours, sum(s["read"] for s in stats), successful, len(sources),
                             sum(source.errors for source in sources), stats, result_ids=result_ids)
        rows = repo.pending(ctx.cutoff, result_ids=result_ids, form_cutoff=ctx.form_cutoff)
        total = 0
        for row in rows:
            job = JobPosting.model_validate_json(row["posting"])
            decision = Decision.model_validate_json(row["decision"])
            if not decision.eligible or decision.score < settings.min_score:
                continue
            current = evaluate(job, settings, ctx.cutoff, datetime.now(timezone.utc), now if job.precision == "discovery" else None,
                               records, first_seen=datetime.fromisoformat(row["collected_at"]), form_cutoff=ctx.form_cutoff)
            if not current.eligible:
                continue
            total += 1
            console.print(Text(f"#{row['id']}  {decision.score:.1f}/10  {job.title}  ·  {job.company or job.source}", style="bold"))
            console.print(Text(f"  {job.source}  ·  {job.url}", style="cyan"))
            if job.active_form:
                label = "Candidatura verificada" if job.verified_form else "Formulário indicado no anúncio"
                console.print(Text(f"  {label} · {job.active_form}", style="green"))
            if decision.skills:
                console.print(Text("  Tecnologias em comum: " + ", ".join(decision.skills)))
            print_evidence(console, decision)
            if decision.ai_unavailable:
                console.print(Text("  [Análise IA indisponível]"))
        console.print(f"{total} oportunidade(s) ativa(s) na janela da busca.")
        if provider not in ("none", "ollama"):
            print_ai_usage(console, repo, settings)
            if dry:
                console.print("Na prévia, vagas já analisadas usam a avaliação salva e vagas novas usam as regras locais.")
            elif not (os.getenv(provider.upper() + "_API_KEY") or "").strip():
                console.print(Text(f"Para ativar novas análises, preencha {provider.upper()}_API_KEY no .env."))
        if not successful:
            log.error("Nenhuma consulta foi concluída com sucesso.")
            return 1
        return 0
