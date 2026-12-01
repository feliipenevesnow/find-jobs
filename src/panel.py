import json
from collections import Counter
from datetime import date as calendar_day, datetime, time, timedelta
from html import escape
from pathlib import Path
from string import Template
from tempfile import NamedTemporaryFile

from src.core.config import Settings
from src.core.forms import BR, application_deadline, google_form_url
from src.core.models import FORM_VERIFICATION_AGE, STATUS_LABELS, Decision, JobPosting
from src.filters.workplace import workplace
from src.filters.rules import has_independent_application
from src.storage.repository import Repository

SOURCE_NAMES = {"amazon": "Amazon Careers", "ashby": "Ashby", "greenhouse": "Greenhouse", "himalayas": "Himalayas",
                "weworkremotely": "We Work Remotely", "comunidades": "Comunidades no Telegram", "hackernews": "Hacker News",
                "web": "Busca na web", "programathor": "ProgramaThor", "gupy": "Gupy", "github": "GitHub", "linkedin": "LinkedIn",
                "indeed": "Indeed", "infojobs": "InfoJobs", "vagascom": "Vagas.com", "nube": "Nube"}
TRACK_STAGES = ("nova", "candidatado", "entrevista", "case", "segunda_entrevista", "contratado")
STAGE_DATES = {"entrevista_em": "Entrevista", "case_em": "Case", "segunda_entrevista_em": "Segunda entrevista"}


def process_summary(progress: dict, status: str) -> str:
    items = []
    for field, label in STAGE_DATES.items():
        if value := progress.get(field):
            try:
                day = calendar_day.fromisoformat(value)
            except (TypeError, ValueError):
                continue
            items.append(f'<li><strong>{escape(label)}</strong> <time datetime="{day.isoformat()}">{day:%d/%m/%Y}</time></li>')
    if status == "reprovada":
        stage = STATUS_LABELS.get(progress.get("etapa_reprovacao"), "")
        if stage:
            items.append(f'<li class="rejection-stage"><strong>Reprovação</strong> {escape(stage)}</li>')
        if reason := progress.get("motivo_reprovacao"):
            items.append(f'<li class="rejection-reason"><strong>Motivo</strong> {escape(reason)}</li>')
    return "".join(items)


def deadline_timestamp(description: str) -> int:
    day = application_deadline(description)
    if day is None or day == calendar_day.max:
        return 0
    return int(datetime.combine(day + timedelta(days=1), time.min, BR).timestamp())


def card(row, *, in_last_hunt: bool = False) -> str:
    job = JobPosting.model_validate_json(row["posting"])
    decision = Decision.model_validate_json(row["decision"])
    date = datetime.fromisoformat(row["eligible_at"]).astimezone()
    score = f"{decision.score:.1f}".replace(".", ",")
    company = escape(job.company or "Empresa não informada")
    mode, signal = workplace(job.profile_details)
    location = {"remote": "Remoto", "hybrid": "Híbrido", "onsite": "Presencial", "unknown": "Local a confirmar"}[mode]
    if job.location and job.location.casefold() not in (location.casefold(), "remote"):
        location += " (" + job.location + ")"
    tags = "".join(f'<li>{escape(s)}</li>' for s in decision.skills)
    facts = [f"Modalidade · {signal}", *(f"{e.kind} · {e.fact}" for e in decision.evidence)]
    if decision.analysis:
        facts.append(f"Parecer da IA · {decision.analysis.resumo_curto}")
        facts.append(f"Aderência estimada pela IA · {decision.analysis.score:g}/10 · nível {decision.analysis.senioridade_real}")
        facts.extend("A confirmar · " + s for s in decision.analysis.red_flags)
        if decision.analysis.skills_faltantes:
            facts.append("Lacunas identificadas · " + ", ".join(decision.analysis.skills_faltantes))
    facts.append("Nota do painel calculada pelas regras do perfil")
    details = "".join(f"<li>{escape(fact)}</li>" for fact in facts)
    link = escape(job.url, quote=True)
    now = datetime.now(BR)
    ad_deadline = min(filter(None, (deadline_timestamp(job.ad_description),
                                    int(job.expires_at.timestamp()) if job.expires_at else 0)), default=0)
    ad_closed = job.ad_closed(now)
    form_description = job.form_details.description if job.form_details else ""
    form_deadline = min(filter(None, (ad_deadline, deadline_timestamp(form_description))), default=0)
    form_closed = ad_closed or job.form_closed(now)
    form_only = bool(job.form_url) and not has_independent_application(job)
    selection_deadline = form_deadline if form_only else ad_deadline
    closed = ad_closed or (form_only and form_closed)
    form = 0 if form_closed else 2 if job.verified_form else int(bool(job.active_form))
    verified_until = int((job.form_checked_at + FORM_VERIFICATION_AGE).timestamp()) if form == 2 else 0
    if verified_until and form_deadline:
        verified_until = min(verified_until, form_deadline)
    form_link = ""
    application_link = ""
    if not ad_closed and job.application_url and job.application_url != job.url and has_independent_application(job):
        application_link = (f'<a class="form-link" data-portal-link href="{escape(job.application_url, quote=True)}" target="_blank" '
                            'rel="noopener noreferrer">Candidatar no portal ↗</a>')
    form_note = ""
    open_class, open_label = "open", "Abrir anúncio ↗"
    direct_form = bool(google_form_url(job.url))
    headline = escape(job.title)
    form_attr = " data-form-link" if direct_form else ""
    open_link = ""
    if not direct_form or form:
        headline = f'<a href="{link}"{form_attr} target="_blank" rel="noopener noreferrer">{headline}</a>'
    if form:
        if direct_form:
            open_class, open_label = "open form-link", "Abrir Google Forms ↗"
        else:
            form_link = (f'<a class="form-link" data-form-link href="{escape(job.form_url, quote=True)}" target="_blank" '
                         'rel="noopener noreferrer">Abrir Google Forms ↗</a>')
        label = "aberto na consulta" if job.form_status == "open" else "indicado no anúncio"
        if job.form_status == "open" and job.form_checked_at:
            label += f" de {job.form_checked_at.astimezone():%d/%m/%Y às %H:%M}"
        if job.form_status == "open" and form != 2:
            label += " · precisa ser reconfirmado"
        form_note = f'<p class="form-note">Google Forms · {label}</p>'
        if job.form_status == "open" and job.form_details and job.form_details.title and job.form_details.title != job.title:
            form_note += f'<p class="meta">No formulário · {escape(job.form_details.title)}</p>'
    elif form_closed and (job.form_url or direct_form):
        form_note = '<p class="form-note">Google Forms · inscrições encerradas</p>'
    if not direct_form or form:
        open_link = (f'<a class="{open_class}" href="{link}"{form_attr} target="_blank" '
                     f'rel="noopener noreferrer">{open_label}</a>')
    if job.precision == "first_seen":
        timing = " · Publicação sem data informada"
    elif job.precision == "updated" and job.updated_at:
        timing = f" · Atualização na fonte em {job.updated_at.astimezone():%d/%m/%Y}"
    elif job.published_at:
        timing = f" · Publicação em {job.published_at.astimezone():%d/%m/%Y}"
    else:
        timing = ""
    status = row["status"] if row["status"] in STATUS_LABELS else "nova"
    status_label = STATUS_LABELS[status]
    raw_progress = json.loads(row["progress"] or "{}") if "progress" in row.keys() else {}
    progress = raw_progress if isinstance(raw_progress, dict) else {}
    failure_stage = progress.get("etapa_reprovacao") if status == "reprovada" else None
    if failure_stage not in STATUS_LABELS:
        failure_stage = None
    stages = tuple(stage for stage in TRACK_STAGES if stage in STATUS_LABELS)
    current = failure_stage if status == "reprovada" else status
    step_index = stages.index(current) if current in stages else -1
    steps = "".join(
        f'<span data-stage="{stage}" title="{escape(STATUS_LABELS[stage], quote=True)}"'
        f'{(" data-filled" if i <= step_index else "")}'
        f'{(" data-failed" if stage == failure_stage else "")}></span>'
        for i, stage in enumerate(stages)
    )
    track_label = (f"Reprovação na etapa {STATUS_LABELS[failure_stage]}"
                   if failure_stage else f"Etapa: {status_label}")
    timeline = process_summary(progress, status)
    description = (job.full_description.strip() or job.description.strip()).replace("\r\n", "\n").replace("\r", "\n")
    description_class = "job-description" if description else "job-description job-description-empty"
    description_text = escape(description or "Descrição indisponível nesta fonte. Consulte o anúncio original.")
    return f"""<article class="job" data-url="{link}" data-status="{status}" data-time="{int(date.timestamp())}" data-score="{decision.score}" data-form="{form}" data-form-until="{verified_until}" data-form-deadline="{form_deadline}" data-application-deadline="{ad_deadline}" data-selection-deadline="{selection_deadline}" data-closed="{int(closed)}" data-has-progress="{int(any(progress.values()))}" data-last-hunt="{int(in_last_hunt)}">
      <div class="job-top"><p class="company">{company}</p><span class="score" aria-label="Aderência {score} de 10">{score}<small>/10</small></span></div>
      <h2>{headline}</h2>
      <p class="meta">{escape(location)} · {escape(SOURCE_NAMES.get(job.source, job.source))}
      <span class="status-label">{escape(status_label)}</span></p>
      <p class="application-state"{"" if closed else " hidden"}>Candidaturas encerradas</p>
      <div class="status-track" role="img" aria-label="{escape(track_label, quote=True)}">{steps}</div>
      <ul class="process-preview"{"" if timeline else " hidden"}>{timeline}</ul>
      {form_note}
      <ul class="tags">{tags}</ul>
      <p class="found">Encontrada em {date:%d/%m/%Y às %H:%M}{timing}</p>
      <div class="card-disclosures">
        <details><summary>Ver avaliação</summary><ul>{details}</ul></details>
        <details><summary>Ler descrição</summary><div class="{description_class}">{description_text}</div></details>
      </div>
      <div class="actions">
      {form_link}
      {application_link}
      {open_link}</div>
    </article>"""


def _panel_sort_key(row):
    posting = JobPosting.model_validate_json(row["posting"])
    decision = Decision.model_validate_json(row["decision"])
    form_rank = 2 if posting.verified_form else int(bool(posting.active_form))
    return (row["status"] == "descartada", -form_rank, -decision.score)


def write_panel(repo: Repository, directory: Path, settings: Settings | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "painel.html"
    with repo.db:
        repo.db.execute("BEGIN")
        run = repo.last_hunt()
        rows = list(repo.panel_jobs(settings.remote if settings else True))
        rows.sort(key=_panel_sort_key)
        last_ids = set(json.loads(run["result_ids"])) if run and run["result_ids"] is not None else None
        cards = [card(row, in_last_hunt=last_ids is not None and row["id"] in last_ids) for row in rows]
    coverage = ""
    if run:
        date = datetime.fromisoformat(run["finished"]).astimezone()
        updated = f"Última busca em {date:%d/%m/%Y às %H:%M}"
        summary = (f'{run["listings"]} leituras de anúncios · janela principal de {run["hours"]} h · '
                   f'{run["sources_ok"]} de {run["sources_total"]} fontes responderam.')
        if run["errors"]:
            summary += f' Consultas com erro: {run["errors"]}.'
        if run["sources_ok"] and not repo.hunt_complete(run):
            summary += " Coleta parcial."
        stats = json.loads(run["source_stats"])
        if stats:
            body = "".join(f'<tr><th>{escape(SOURCE_NAMES.get(s["source"], s["source"]))}</th><td>{s["read"]}</td><td>{s["approved"]}</td>'
                           f'<td>{s.get("forms_found", "—")}</td><td>{s.get("forms_open", "—")}</td>'
                           f'<td>{s["forms"]}</td><td>{s["queries_ok"]}</td><td>{s["errors"]}</td></tr>' for s in stats)
            coverage = ('<details class="coverage"><summary>Fontes da última busca</summary><table><thead>'
                        '<tr><th>Fonte</th><th>Lidas</th><th>Aprovadas</th><th>Forms encontrados</th>'
                        '<th>Verificados abertos</th><th>Forms aprovados</th><th>Consultas OK</th>'
                        '<th>Erros</th></tr></thead><tbody>' + body + '</tbody></table>')
            reasons = Counter()
            for stat in stats:
                reasons.update(stat.get("form_reasons", {}))
                if "index_results" in stat:
                    coverage += f'<p>Busca na web · {stat["index_results"]} resultados no índice · {stat["pages_read"]} páginas lidas.</p>'
            if reasons:
                coverage += '<p>Motivos de descarte ou pendência de Forms</p><ul>' + "".join(
                    f"<li>{escape(reason)} · {count}</li>" for reason, count in reasons.most_common()
                ) + '</ul>'
            if settings:
                calls, tokens = repo.ai_usage()
                budget = settings.ai_budget
                coverage += (f'<p>IA nas últimas 24 h · {calls} chamadas e {tokens} tokens registrados neste computador. '
                             f'Limites atuais de {budget.finalists_per_run} novos pareceres por busca e '
                             f'{budget.requests_per_24h} chamadas em 24 h.</p>')
            coverage += '</details>'
        empty = ("Nenhuma oportunidade passou pelos filtros até agora." if run["sources_ok"] else
                 "A última busca não conseguiu consultar os portais. Confira a conexão e abra “Abrir vagas” para tentar novamente.")
    else:
        updated = "Aguardando a primeira busca"
        summary = "Abra “Abrir vagas” para consultar os portais e atualizar o seu histórico."
        empty = "Seu histórico de oportunidades começa com a primeira coleta."
    template = Template(Path(__file__).with_name("panel.html").read_text(encoding="utf-8"))
    last_option = f'<option value="last" selected>Última busca ({run["hours"]} h)</option>' if last_ids is not None else ""
    html = template.substitute(updated=updated, summary=summary, coverage=coverage, empty=empty,
                               last_option=last_option, cards="\n".join(cards),
                               status_options="".join(f'<option value="{key}">{escape(label)}</option>'
                                                      for key, label in STATUS_LABELS.items()),
                               count=len(cards), no_cards="" if not cards else "hidden")
    out = NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, suffix=".tmp", delete=False)
    tmp = Path(out.name)
    try:
        with out:
            out.write(html)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path
