import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from src.core.config import Settings
from src.core.forms import google_form_url
from src.core.models import Decision, Evidence, JobDetails, JobPosting, normalized, plain
from src.filters.profile import extra_credit, has_term, relevant_evidence
from src.filters.workplace import available_from_brazil, workplace


def contains_any(text: str, terms: list[str]) -> bool:
    return any(has_term(text, term) for term in terms)


YEARS = r"(?:[3-9]|\d{2,}|tres|quatro|cinco|seis|sete|oito|nove|dez|three|four|five|six|seven|eight|nine|ten)"
UNIT = r"\s*\+?\s*(?:anos?|years?)\b"
LONG_MONTHS = r"(?:3[6-9]|[4-9][0-9]|[0-9]{3,})\s*\+?\s*(?:meses|months?)\b"
EXPERIENCE = re.compile(
    rf"\b{YEARS}{UNIT}\s+(?:ou mais\s+)?(?:de\s+)?(?:experiencia|atuacao|vivencia|pratica|exp\b)"
    rf"|\b{YEARS}{UNIT}(?:\s+of)?\s+(?:professional\s+|relevant\s+|work\s+)?experience"
    rf"|\b(?:experiencia|experience|vivencia|atuacao|exigimos|exigencia|minimo|pelo menos|at least)"
    rf"[^.;!?\n]{{0,45}}?(?<!\d){YEARS}{UNIT}"
    rf"|\b{YEARS}\s*\+\s*(?:anos|years)\b"
    rf"|\b{YEARS}{UNIT}\s+(?:com|em|usando|with|using)\s+\w+"
    rf"|\b{YEARS}{UNIT}\s+de\s+(?:desenvolvimento|programacao|trabalho)\b"
    rf"|\b{LONG_MONTHS}\s+(?:de |of )?(?:experiencia|experience)\b"
    rf"|\b(?:experiencia|experience|minimum|at least|minimo)\s+(?:(?:minim[oa]|de|of|pelo menos)\s+)*{LONG_MONTHS}"
)
OPTIONAL = re.compile(r"\b(desejavel|diferencia(?:l|is)|opciona(?:l|is)|preferred|nice.to.have|bonus points)\b")
NOT_REQUIRED = re.compile(r"\b(?:nao (?:exigimos|e (?:necessari[oa]|obrigatori[oa]))|not required|no (?:minimum|prior experience))\b")
REQUIRED = re.compile(r"\b(?:obrigatori\w*|requisitos?|exigimos|minim[oa]|minimum|mandatory|required|must have|at least)\b")
EXPLICIT_REQUIREMENT = re.compile(r"\b(?:obrigatori\w*|exigimos|mandatory|required|must have)\b")
CLAUSE_BOUNDARY = re.compile(
    r"(?:,\s*|\s+)\b(?:mas|porem|contudo|entretanto|but|however)\b[,]?\s+"
    r"|,\s+(?=[\w+#./-]+\s+(?:e |is )?(?:desejavel|opcional|preferred|obrigatori\w*|required)\b)"
)
RANGE_SEPARATOR = r"(?:a|ate|to|[-–—])"
LOW_YEARS = r"(?:[012]|zero|one|two|um|uma|dois|duas)"
EMPLOYER_TENURE = re.compile(r"\b(?:somos|atuamos|operamos|fundad[ao]|desde|(?:empresa|companhia|startup|equipe) (?:atua|opera|existe)|we (?:operate|have been))\b")
NEGATED_SKILLS = re.compile(
    r"\b(?:nao (?:usamos|utilizamos|trabalhamos com|exigimos)|sem uso de|do not (?:use|require)|"
    r"don.t (?:use|require)|no (?:use of|experience (?:with|in)))\b[^.!?;\n]*"
)
EXCLUSIVE_FORM = re.compile(
    r"\b(?:(?:unicamente|exclusivamente|somente|apenas|only)\s+(?:por meio d[eo]|atraves d[eo]|pel[oa]|via|no|neste|through|via the|via this)\s+"
    r"(?:google\s+)?form(?:ulario)?\b|(?:sole|only) (?:application (?:channel|method)|way to apply)\b)"
)

DISCOVERY_WINDOW = "Inventário inicial ou intervalo de descoberta fora da janela"
OLD_DAY = "O dia informado pelo portal é anterior à janela"
OUTSIDE_WINDOW = "Publicação fora da janela ou sem data verificável"
APPLICATION_CLOSED = "Candidaturas encerradas no anúncio"
TIME_FILTERS = {DISCOVERY_WINDOW, OLD_DAY, OUTSIDE_WINDOW}
ENTRY_DESCRIPTION = re.compile(
    r"\b(?:sem experiencia (?:previa|profissional)|nao (?:e necessario ter|exigimos) experiencia|"
    r"primeir[oa] (?:emprego|oportunidade profissional)|aceitamos (?:iniciantes|recem.formados)|"
    r"no (?:prior|professional|previous) experience (?:is )?(?:required|necessary)|"
    r"recent graduates (?:are )?(?:welcome|encouraged)|entry.level (?:role|position)|"
    r"(?:vaga|nivel|senioridade|posicao)\s*[:=-]?\s*(?:junior|jr|trainee))\b"
)
LEVEL_FIELD = re.compile(r"(?:^|[\n.;|])\s*(?:nivel(?: da vaga| de experiencia)?|senioridade(?: da vaga)?|seniority(?: level)?)"
                        r"\s*[:=–-]\s*([^\n.;|!?]{1,60})", re.M)


def location_rejection(job: JobDetails, settings: Settings) -> str | None:
    mode, _ = workplace(job)
    if settings.remote:
        if mode == "unknown":
            return "Trabalho remoto não confirmado no anúncio"
        if mode != "remote":
            return "A vaga exige ou prevê trabalho presencial"
        if not available_from_brazil(job):
            return "Vaga remota com restrição geográfica fora do Brasil"
    elif mode == "remote":
        return "Modalidade remota desativada"
    else:
        city_match = any(has_term(normalized(job.location), normalized(c)) for c in settings.cities)
        if settings.cities and not city_match:
            return "Localização fora do perfil"
        if job.source in ("linkedin", "indeed") and not city_match and not contains_any(job.location, ["Brasil", "Brazil"]):
            return "Localização presencial no Brasil não confirmada"
    return None


def application_rejection(job: JobPosting, now: datetime | None = None) -> str | None:
    if job.ad_closed(now):
        return APPLICATION_CLOSED
    if not has_independent_application(job):
        if job.form_closed(now):
            return "O formulário encerrou as inscrições"
        if job.form_status == "unrelated":
            return "O formulário não é uma candidatura para esta vaga"
        if job.precision == "first_seen" and job.form_status != "open":
            return "Formulário sem confirmação de inscrições abertas"
    return None


def has_independent_application(job: JobPosting) -> bool:
    if google_form_url(job.url) or EXCLUSIVE_FORM.search(plain(job.ad_description)):
        return False
    if job.application_url and not google_form_url(job.application_url):
        return True
    url = urlsplit(job.url)
    host, path = url.hostname or "", url.path
    return bool(
        (host.endswith(".gupy.io") and path.startswith(("/jobs/", "/job/")))
        or (host in {"boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
            and re.search(r"/jobs/\d+", path))
        or (host == "jobs.ashbyhq.com" and len(path.strip("/").split("/")) >= 2)
        or (host in {"amazon.jobs", "www.amazon.jobs"} and "/jobs/" in path)
    )


def requires_experience(description: str) -> bool:
    optional_section = False
    for part in re.split(r"[.!?;\n•]+", CLAUSE_BOUNDARY.sub("; ", plain(description))):
        section = part.strip(" #*-:\t")
        if re.match(r"^(diferenciais|desejaveis|nice.to.have|preferred qualifications|bonus points)\b", section):
            optional_section = True
        if re.match(r"^(requisitos|obrigatorios|minimum qualifications|basic qualifications|required|requirements)\b", section):
            optional_section = False
        required = bool(EXPLICIT_REQUIREMENT.search(part))
        if NOT_REQUIRED.search(part) or (not required and (optional_section or OPTIONAL.search(part))):
            continue
        for match in EXPERIENCE.finditer(part):
            # Limites superiores de faixas (1 a 3 anos) não são o mínimo exigido.
            prefix = part[max(0, match.start()-25):match.start()]
            if EMPLOYER_TENURE.search(part[:match.start()]) and not required:
                continue
            lower = r"(?:[0-9]|[12][0-9]|3[0-5])" if re.search(r"\b(?:meses|months?)\b", match[0]) else LOW_YEARS
            low_range = rf"\b{lower}\s*{RANGE_SEPARATOR}|\b(?:entre|between)\s+{lower}\s+(?:e|and)"
            if re.search(rf"(?:{low_range}|\bate|\bup to)\s*$", prefix) or re.search(
                    rf"(?:{low_range})\s*(?:{YEARS}{UNIT}|{LONG_MONTHS})", match[0]):
                continue
            return True
    return False


def publication_rejection(job: JobPosting, cutoff: datetime, now: datetime, previous_nube: datetime | None,
                          first_seen: datetime | None, form_cutoff: datetime | None) -> str | None:
    if form_cutoff is not None and job.precision in ("timestamp", "day"):
        cutoff = form_cutoff
    if job.precision in ("first_seen", "updated"):
        when = first_seen if job.precision == "first_seen" else job.updated_at
        if not when or not cutoff <= when <= now:
            return OUTSIDE_WINDOW
    elif job.precision == "discovery":
        if previous_nube is None or previous_nube < cutoff:
            return DISCOVERY_WINDOW
    elif job.precision == "native":
        if job.published_at and job.published_at > now:
            return OUTSIDE_WINDOW
        if job.published_at and job.published_at + timedelta(days=1) <= cutoff:
            return OLD_DAY
    else:
        if not job.published_at or job.published_at < cutoff or job.published_at > now:
            return OUTSIDE_WINDOW
    return None


def evaluate(job: JobPosting, settings: Settings, cutoff: datetime, now: datetime,
             previous_nube: datetime | None = None, records: list[Evidence] | None = None,
             *, first_seen: datetime | None = None, form_cutoff: datetime | None = None) -> Decision:
    if job.ad_closed(now):
        return Decision(eligible=False, reason=APPLICATION_CLOSED)
    if job.form_status != "open" or not job.active_form_at(now):
        form_cutoff = None
    elif form_cutoff is None:
        form_cutoff = min(cutoff, now - timedelta(days=settings.forms_lookback_days))
    if reason := publication_rejection(job, cutoff, now, previous_nube, first_seen, form_cutoff):
        return Decision(eligible=False, reason=reason)
    return evaluate_application(job, settings, records, now=now)


def evaluate_application(job: JobPosting, settings: Settings, records: list[Evidence] | None = None,
                         *, now: datetime | None = None) -> Decision:
    if reason := application_rejection(job, now):
        return Decision(eligible=False, reason=reason)
    fit = evaluate_fit(job, settings, records, now=now)
    # Uma falha de leitura não desfaz uma incompatibilidade já confirmada no mesmo formulário.
    if fit.eligible and job.form_status == "listed" and job.form_details:
        last_verified = evaluate_fit(job.model_copy(update={"form_status": "open"}), settings, records, now=now)
        if not last_verified.eligible:
            return last_verified
    if fit.eligible and fit.score < settings.min_score:
        return fit.model_copy(update={"eligible": False, "reason": "Nota abaixo do mínimo"})
    return fit


def evaluate_fit(job: JobDetails, settings: Settings, records: list[Evidence] | None = None,
                 *, now: datetime | None = None) -> Decision:
    if isinstance(job, JobPosting):
        job = job.profile_details_at(now)
    text = NEGATED_SKILLS.sub("", CLAUSE_BOUNDARY.sub("; ", plain(job.title + "\n" + job.description)))
    evidence = relevant_evidence(text, records or [])

    def reject(reason: str) -> Decision:
        return Decision(eligible=False, reason=reason, evidence=evidence)

    title = re.sub(r"\bpl/sql\b", "", plain(job.title))
    level = " ".join([title, job.level, *LEVEL_FIELD.findall(plain(job.description))])
    if contains_any(level, settings.blocked) or re.search(
        r"\b(?:engineer|developer|desenvolvedor[a]?|engenheir[oa])\s+(?:ii|iii|iv|[2-4])\b", title
    ):
        if contains_any(title, ["jr", "júnior"]) and any(
            plain(term) in {"pl", "pleno"} and has_term(title, term) for term in settings.blocked
        ):
            return reject("Título misto júnior/pleno. O perfil bloqueia pleno.")
        return reject("Senioridade acima do perfil")
    if not contains_any(level, settings.positive) and not ENTRY_DESCRIPTION.search(plain(job.description)):
        return reject("Nível de entrada não identificado")
    if not contains_any(job.title, settings.roles):
        return reject("Cargo fora do perfil")
    # “Desenvolvimento” também nomeia áreas como negócios, produto e embalagens.
    specific_roles = [term for term in settings.roles if normalized(term) != "desenvolvimento"]
    if not contains_any(title, specific_roles):
        software_context = ["software", "sistemas", "programação", "web", "mobile", "aplicativos"]
        if not contains_any(title, software_context) and not contains_any(job.description, settings.stack):
            return reject("Desenvolvimento sem evidência de software")
    if contains_any(title, settings.excluded_areas):
        return reject("Área de desenvolvimento fora de software")
    if requires_experience(job.description):
        return reject("Exige três ou mais anos de experiência")
    if reason := location_rejection(job, settings):
        return reject(reason)
    contributions = {}
    section_weight = 0.75
    for part in re.split(r"[\n;•]+|(?<=[.!?])\s+", text):
        line = part.strip(" #*-:\t")
        if re.match(r"^(?:requisitos|qualificacoes|requirements|minimum qualifications)\b", line):
            section_weight = 1.3
        elif OPTIONAL.match(line):
            section_weight = 0.45
        elif re.match(r"^(?:sobre|responsabilidades|beneficios|about|responsibilities|benefits)\b", line):
            section_weight = 0.75
        weight = 1.3 if REQUIRED.search(line) else 0.45 if OPTIONAL.search(line) else section_weight
        for skill in settings.stack:
            if has_term(line, skill):
                contributions[skill] = max(weight, contributions.get(skill, 0))
    skills = [skill for skill in dict.fromkeys(settings.stack) if skill in contributions]
    score = min(10, 2.5 + sum(contributions.values()) + extra_credit(evidence, skills))
    return Decision(eligible=True, reason="Aprovada pelas regras", score=round(score, 1), skills=skills, evidence=evidence)
