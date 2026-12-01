import base64
import hashlib
import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, computed_field, field_validator

Status = Literal["nova", "candidatado", "entrevista", "case", "segunda_entrevista", "contratado", "reprovada", "descartada"]
RejectionStage = Literal["candidatado", "entrevista", "case", "segunda_entrevista"]
REJECTION_STAGES: tuple[RejectionStage, ...] = ("candidatado", "entrevista", "case", "segunda_entrevista")
STATUS_LABELS = {
    "nova": "Nova",
    "candidatado": "Candidatura enviada",
    "entrevista": "Entrevista",
    "case": "Case",
    "segunda_entrevista": "Segunda entrevista",
    "contratado": "Contratado",
    "reprovada": "Reprovada",
    "descartada": "Descartada",
}
FORM_VERIFICATION_AGE = timedelta(hours=24)
FORM_SECTION = "\n\nInformações do formulário\n"
Precision = Literal["timestamp", "day", "native", "discovery", "first_seen", "updated", "unknown"]
Workplace = Literal["unknown", "remote", "hybrid", "onsite"]
FormStatus = Literal["listed", "open", "closed", "unrelated", "auxiliary"]


class CandidacyProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entrevista_em: date | None = None
    case_em: date | None = None
    segunda_entrevista_em: date | None = None
    etapa_reprovacao: RejectionStage | None = None
    motivo_reprovacao: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None

    @field_validator("entrevista_em", "case_em", "segunda_entrevista_em", mode="before")
    @classmethod
    def calendar_day(cls, value):
        if value is None or type(value) is date:
            return value
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
        raise ValueError("Informe uma data no formato AAAA-MM-DD.")

    @field_validator("motivo_reprovacao", mode="before")
    @classmethod
    def clean_reason(cls, value):
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            return text or None
        return value


def plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold())
                   if not unicodedata.combining(c))


def normalized(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", plain(text)))


def canonical_url(value: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Link de candidatura inválido")
    host = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in
             {"refid", "trackingid", "trk", "trkind", "jobboardsource", "fromjk", "from", "src"}]
    if parts.hostname.endswith(".gupy.io") and path.startswith("/job/"):
        try:
            token = path.split("/")[-1]
            data = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
            if isinstance(data, dict) and str(data.get("jobId", "")).isdigit():
                path = "/jobs/" + str(data["jobId"])
        except (ValueError, UnicodeError):
            pass
    return urlunsplit((parts.scheme.lower(), host, path, urlencode(sorted(query)), ""))


class JobDetails(BaseModel):
    title: str = Field(min_length=1)
    location: str = ""
    is_remote: bool = False
    workplace: Workplace = "unknown"
    applicant_regions: list[str] = Field(default_factory=list)
    source: str
    description: str = ""
    level: str = ""


class FormDetails(BaseModel):
    title: str
    description: str = ""


class JobPosting(JobDetails):
    company: str = ""
    full_description: str = ""
    url: str
    application_url: str | None = None
    published_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None
    detail_checked_at: AwareDatetime | None = None
    form_url: str | None = None
    form_listed_url: str | None = None
    form_status: FormStatus = "listed"
    form_checked_at: AwareDatetime | None = None
    form_details: FormDetails | None = None
    precision: Precision = "unknown"
    salary: str = ""
    status: Status = "nova"

    @field_validator("status", mode="before")
    @classmethod
    def normalize_legacy_status(cls, value):
        return "nova" if value == "salva" else value

    @field_validator("url")
    @classmethod
    def clean_url(cls, value: str) -> str:
        return canonical_url(value)

    @field_validator("application_url")
    @classmethod
    def clean_application_url(cls, value: str | None) -> str | None:
        return canonical_url(value) if value else None

    @field_validator("form_url", "form_listed_url")
    @classmethod
    def clean_form(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from src.core.forms import google_form_url
        if url := google_form_url(value):
            return url
        raise ValueError("Link público de Google Forms inválido")

    @property
    def ad_description(self) -> str:
        if self.source == "github" and "<!--" in self.description:
            return re.sub(r"<!--.*?(?:-->|$)", "", self.description, flags=re.S).strip()
        if self.source in ("infojobs", "vagascom"):
            detail = self.full_description.partition(FORM_SECTION)[0].strip()
            if detail and detail != self.description.strip():
                return self.description + "\n\n" + detail
        return self.description

    def ad_closed(self, now: datetime | None = None) -> bool:
        from src.core.forms import application_closed
        now = now or datetime.now(timezone.utc)
        return bool(self.expires_at and self.expires_at <= now) or application_closed(self.ad_description, now)

    def form_closed(self, now: datetime | None = None) -> bool:
        from src.core.forms import application_closed
        return self.form_status == "closed" or bool(self.form_details and application_closed(self.form_details.description, now))

    @property
    def active_form(self) -> str | None:
        return self.active_form_at()

    def active_form_at(self, now: datetime | None = None) -> str | None:
        from src.core.forms import AUXILIARY_FORM
        if not self.form_url or self.form_status not in ("listed", "open"):
            return None
        if self.form_details and AUXILIARY_FORM.search(plain(self.form_details.title)):
            return None
        return None if self.ad_closed(now) or self.form_closed(now) else self.form_url

    @property
    def verified_form(self) -> str | None:
        if self.form_status == "open" and self.form_checked_at:
            if timedelta(0) <= datetime.now(timezone.utc) - self.form_checked_at <= FORM_VERIFICATION_AGE:
                return self.active_form
        return None

    @property
    def profile_details(self) -> JobDetails:
        return self.profile_details_at()

    def profile_details_at(self, now: datetime | None = None) -> JobDetails:
        description = self.ad_description
        title = self.title
        if self.form_details and self.form_status == "open" and self.active_form_at(now):
            if self.form_details.title != title:
                title += "\n" + self.form_details.title
            if self.form_details.description and self.form_details.description != description:
                description += "\n" + self.form_details.description
        if title == self.title and description == self.description:
            return self
        return JobDetails(title=title, description=description, location=self.location, is_remote=self.is_remote,
                          workplace=self.workplace, applicant_regions=self.applicant_regions, source=self.source, level=self.level)

    @computed_field
    @property
    def id_hash(self) -> str:
        company = normalized(self.company)
        unknown = {"", "empresa confidencial", "confidencial", "confidential", "nao informada"}
        identity = self.url if company in unknown else company + "|" + normalized(self.title)
        return hashlib.sha256(identity.encode()).hexdigest()


class Analysis(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    score: float = Field(ge=0, le=10, allow_inf_nan=False)
    senioridade_real: Literal["estagio", "junior", "pleno", "senior", "indefinido"]
    skills_match: list[str] = Field(max_length=50)
    skills_faltantes: list[str] = Field(max_length=50)
    red_flags: list[str] = Field(max_length=20)
    resumo_curto: str = Field(min_length=1, max_length=600)

    @field_validator("resumo_curto")
    @classmethod
    def two_sentences(cls, value: str) -> str:
        if len(re.split(r"(?<=[.!?])\s+(?=\S)", value.strip())) > 2:
            raise ValueError("O resumo deve ter até duas frases.")
        return value.strip()


class Evidence(BaseModel):
    kind: Literal["Experiência", "Ensino", "Projeto", "Formação", "Certificação"]
    fact: str
    source: str
    terms: list[str]


class Decision(BaseModel):
    eligible: bool
    reason: str
    score: float = 0
    skills: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    analysis: Analysis | None = None
    ai_unavailable: bool = False
