import re
from datetime import date, datetime
from html import unescape
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

from src.core.models import plain

REDIRECT_HOSTS = {"www.linkedin.com", "linkedin.com", "www.google.com", "google.com", "l.facebook.com", "l.instagram.com"}
BR = ZoneInfo("America/Sao_Paulo")


def google_form_url(value: str, *, _unwrap: bool = True) -> str | None:
    """Retém só o link público do formulário, sem dados pré-preenchidos."""
    try:
        url = urlsplit(unescape(value.strip()))
        if url.scheme != "https" or url.username or url.password or url.port is not None:
            return None
        host = (url.hostname or "").lower()
        if _unwrap and host in REDIRECT_HOSTS:
            params = parse_qs(url.query)
            for key in ("url", "q", "u"):
                for target in params.get(key, ()):
                    if resolved := google_form_url(unquote(target), _unwrap=False):
                        return resolved
            return None
        if host == "forms.gle" and re.fullmatch(r"/[A-Za-z0-9_-]+/?", url.path):
            return "https://forms.gle" + url.path.rstrip("/")
        path = (
            re.fullmatch(r"/forms/(?:u/\d+/)?d/((?:e/)?[\w-]+)/viewform/?", url.path)
            or re.fullmatch(r"/forms/(?:u/\d+/)?d/(e/[\w-]+)/?", url.path)
        )
        if host == "docs.google.com" and path:
            return f"https://docs.google.com/forms/d/{path[1]}/viewform"
    except ValueError:
        pass
    return None


LINK = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.I)
APPLY = re.compile(r"candidat|inscric|inscrev|appli(?:cation|que)|\bapply\b|processo seletivo|como participar|preench|envie (?:seu|sua|as)|(?:atraves|por meio|pelo|neste|no link) (?:des[st]e |do )?formulario|interessad[oa]s?|cadastre|cadastro|concorrer|seletiva|trabalhe conosco|link de inscricao|formulario da vaga")
AUXILIARY_FORM = re.compile(
    r"\b(?:accommodations?|acessibilidade|accessibility|adaptacoes? razoaveis|ajustes? razoaveis|"
    r"denunci[ae]|report (?:a |an |this )?(?:job|problem|violation)|submit a report|non.compliant|"
    r"equal employment opportunity|demographic (?:form|survey|information))\b"
)
UNRELATED = re.compile(r"newsletter|pesquisa de satisfacao|feedback|evento|webinar|sorteio|survey|banco de talentos|lista de espera|"
                       r"questionario(?! (?:de |do |para )?(?:candidatura|processo seletivo|recrutamento))|encuesta|mentoria|briefing")

MONTHS = {
    name: number
    for number, names in enumerate((
        "janeiro january jan", "fevereiro february fev feb", "marco march mar", "abril april abr apr",
        "maio may mai", "junho june jun", "julho july jul", "agosto august ago aug",
        "setembro september set sep sept", "outubro october out oct", "novembro november nov",
        "dezembro december dez dec",
    ), 1)
    for name in names.split()
}
MONTH = "(?:" + "|".join(MONTHS) + ")"
CALENDAR_DATE = (rf"\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}/\d{{4}}|"
                 rf"\d{{1,2}}\s+(?:de\s+)?{MONTH}\.?\s+(?:de\s+)?\d{{4}}|"
                 rf"{MONTH}\.?\s+\d{{1,2}},?\s+\d{{4}}")
DEADLINE = re.compile(
    rf"\b(?:inscricoes|candidaturas|prazo|inscreva-se|candidate-se|applications?|apply|deadline)"
    rf"[^\n]{{0,100}}?\s+(?:ate|until|by)\s+({CALENDAR_DATE})\b"
    rf"|\b(?:prazo(?: (?:de|para) (?:inscricao|candidatura))?|inscricoes|candidaturas|deadline)\s*:\s*({CALENDAR_DATE})\b"
    rf"|\b(?:preencha|responda|envie)\b[^\n]{{0,180}}?\bformulario\b[^\n]{{0,180}}?\bate\s+({CALENDAR_DATE})\b"
)
CLOSED_APPLICATION = re.compile(
    r"\b(?:(?:inscricoes|candidaturas|applications) (?:ja |are )?(?:encerradas|closed)|"
    r"vaga (?:encerrada|preenchida)|(?:nao aceita mais|no longer accepting) (?:candidaturas|applications))\b"
)


def calendar_date(value: str) -> date | None:
    try:
        if "/" in value:
            day, month, year = map(int, value.split("/"))
            return date(year, month, day)
        if "-" in value:
            return date.fromisoformat(value)
        first, second, year = (word for word in value.replace(",", "").replace(".", "").split() if word != "de")
        month, day = (first, second) if first in MONTHS else (second, first)
        return date(int(year), MONTHS[month], int(day))
    except (KeyError, ValueError):
        return None


def application_deadline(text: str) -> date | None:
    for match in DEADLINE.finditer(plain(text)):
        if deadline := calendar_date(next(value for value in match.groups() if value)):
            return deadline
    return None


def application_closed(text: str, now: datetime | None = None) -> bool:
    if CLOSED_APPLICATION.search(plain(text)):
        return True
    deadline = application_deadline(text)
    return bool(deadline and deadline < (now or datetime.now(BR)).astimezone(BR).date())


def application_forms(text: str) -> set[str]:
    lowered = text.lower()
    if "forms.gle" not in lowered and "docs.google.com" not in lowered:
        return set()
    candidates = set()
    standalone = set()
    for match in LINK.finditer(text):
        url = google_form_url(match[0].rstrip(".,;:!?*"))
        if not url:
            continue
        # O contexto local impede que o formulário do rodapé vire candidatura.
        before = text[max(0, match.start() - 180):match.start()].strip().splitlines()
        label = plain(" ".join(before[-2:]))
        after = plain(text[match.end():match.end() + 90].partition("\n")[0])
        near = plain(before[-1]) if before else ""
        if (UNRELATED.search(label) or AUXILIARY_FORM.search(near)
                or (re.match(r"\W*(?:para|da|de|for|our)\b", after)
                    and (UNRELATED.search(after) or AUXILIARY_FORM.search(after)))):
            continue
        if APPLY.search(label):
            candidates.add(url)
        elif (not before or not before[-1].strip(" 🔗👉:*-[(") or
              re.search(r"\b(?:link da vaga|formulario|google forms|inscricao|link para aplicar)\s*[:(]*$", label)):
            standalone.add(url)
        elif not text[text.rfind("\n", 0, match.start()) + 1:match.start()].strip(" 🔗👉:-*"):
            standalone.add(url)
    if not candidates and re.search(r"\b(vaga|oportunidade|hiring|contratando|requisitos|requirements)\b", plain(text)):
        candidates = standalone
    return candidates


def application_form(text: str) -> str | None:
    candidates = application_forms(text)
    return next(iter(candidates)) if len(candidates) == 1 else None


def form_alias_pair(links: set[str]) -> tuple[str, str] | None:
    """Isola uma combinação que pode ser confirmada por um redirecionamento."""
    if len(links) != 2:
        return None
    canonical, short = sorted(links)
    if canonical.startswith("https://docs.google.com/forms/") and short.startswith("https://forms.gle/"):
        return canonical, short
    return None
