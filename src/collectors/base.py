import asyncio
import json
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx
from bs4 import BeautifulSoup

from src.core.config import Settings
from src.core.forms import BR, google_form_url
from src.core.models import JobPosting, Precision, normalized

log = logging.getLogger("coleta")
NOISE_SELECTORS = 'nav, footer, script, style, noscript, template, svg, [hidden], [aria-hidden="true"]'
HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
BLOCK_TAGS = ("p", "br", "li", "div", "dt", "dd", "tr", "hr", "section", "blockquote")


def meta(soup: BeautifulSoup, key: str) -> str:
    element = soup.find("meta", property=key) or soup.find("meta", attrs={"name": key})
    return element.get("content", "").strip() if element else ""


def _extract_text(soup: BeautifulSoup) -> str:
    for anchor in soup.select("a[href]"):
        url = google_form_url(anchor["href"])
        if url and url not in anchor.get_text():
            anchor.append(" " + url)
    for tag in soup.find_all(HEADING_TAGS):
        tag.insert_before("\n")
        tag.append("\n")
    for tag in soup.find_all(BLOCK_TAGS):
        if tag.name == "br":
            tag.replace_with("\n")
        else:
            tag.append("\n")
    return "\n".join(
        re.sub(r"[ \t]+", " ", line).strip()
        for line in soup.get_text(" ").splitlines()
        if line.strip()
    )


def content(value: str | None) -> str:
    if not value:
        return ""
    soup = BeautifulSoup(value, "html.parser")
    for element in soup.select("script, style, noscript, template"):
        element.decompose()
    return _extract_text(soup)


def full_posting_text(container, structured: str = "") -> str:
    """Preserva texto público visível e trechos exclusivos da descrição estruturada."""
    if not container:
        return structured.strip()
    article = BeautifulSoup(str(container), "html.parser")
    for element in article.select(NOISE_SELECTORS):
        element.decompose()
    visible = _extract_text(article)
    if not visible:
        return structured.strip()
    seen = f" {normalized(visible)} "
    missing = [
        cleaned
        for line in structured.splitlines()
        if (cleaned := re.sub(r"[ \t]+", " ", line).strip())
        and (key := normalized(cleaned))
        and f" {key} " not in seen
    ]
    return "\n\n".join([visible, "\n".join(missing)]) if missing else visible


def _schema_text(value: Any) -> str:
    if isinstance(value, str):
        return content(value)
    if isinstance(value, list):
        return "\n".join(text for entry in value if (text := _schema_text(entry)))
    if isinstance(value, dict):
        parts = [text for key in ("name", "description", "credentialCategory") if (text := _schema_text(value.get(key)))]
        months = str(value.get("monthsOfExperience", "")).strip()
        if re.fullmatch(r"[0-9]{1,4}", months):
            parts.append(f"Experiência mínima de {int(months)} meses")
        return "\n".join(parts)
    return ""


def schema_job_text(item: dict[str, Any]) -> str:
    """Combina a descrição estruturada do JSON-LD com campos complementares do anúncio."""
    base = content(item.get("description")) if isinstance(item.get("description"), str) else _schema_text(item.get("description"))
    sections = [base] if base else []
    seen = f" {normalized(base)} " if base else " "
    for field in ("responsibilities", "qualifications", "skills", "experienceRequirements", "educationRequirements", "jobBenefits"):
        text = _schema_text(item.get(field))
        if not text:
            continue
        missing = [line for line in text.splitlines() if (key := normalized(line)) and f" {key} " not in seen]
        if missing:
            block = "\n".join(missing)
            if field == "experienceRequirements":
                heading = "Alternativa à formação (opcional)" if item.get("experienceInPlaceOfEducation") is True else "Requisitos"
                block = f"{heading}: {block}"
            sections.append(block)
            seen += normalized(block) + " "
    return "\n\n".join(sections)


def parse_time(value: str | None) -> tuple[datetime | None, Precision]:
    if not isinstance(value, str) or not value:
        return None, "unknown"
    try:
        if len(value) == 10:
            return datetime.combine(date.fromisoformat(value), time(), BR), "day"
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo:
            return stamp, "timestamp"
    except ValueError:
        pass
    return None, "unknown"


def closing_time(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        stamp = datetime.fromisoformat(value)
        if len(value) == 10:
            stamp += timedelta(days=1)
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=BR)
    except (ValueError, OverflowError):
        return None


@dataclass
class Context:
    settings: Settings
    now: datetime
    hours: int
    last_nube: datetime | None
    known_nube: set[str]
    client: httpx.AsyncClient
    extend_forms: bool = True

    @property
    def cutoff(self) -> datetime:
        return self.now - timedelta(hours=self.hours)

    @property
    def form_hours(self) -> int:
        return max(self.hours, self.settings.forms_lookback_days * 24) if self.extend_forms else self.hours

    @property
    def form_cutoff(self) -> datetime:
        return self.now - timedelta(hours=self.form_hours)


class BaseCollector(ABC):
    def __init__(self, name: str, ctx: Context):
        self.name = name
        self.ctx = ctx
        self.errors = 0
        self.successes = 0
        self.failed_queries = 0

    @abstractmethod
    def queries(self) -> Iterable[str]:
        """Cada consulta falha de forma independente."""

    @abstractmethod
    def fetch(self, query: str) -> AsyncIterator[JobPosting]:
        """Produz as vagas de uma consulta pública."""

    async def collect(self) -> AsyncIterator[JobPosting]:
        for query in self.queries():
            try:
                async for job in self.fetch(query):
                    yield job
                self.successes += 1
            except Exception as error:
                self.failed_queries += 1
                self.errors += 1
                log.warning("%s · %s · %s", self.name, query, safe_error(error))

    async def get(self, url: str, **options: Any) -> httpx.Response:
        for attempt in range(3):
            await asyncio.sleep(0.35 if attempt == 0 else 2 ** attempt)
            try:
                response = await self.ctx.client.get(url, **options)
            except httpx.TransportError:
                if attempt == 2:
                    raise
                continue
            # Um bloqueio ou limite de uso adia a fonte para a rodada seguinte.
            if response.status_code not in (502, 503, 504) or attempt == 2:
                response.raise_for_status()
                return response
        raise RuntimeError("Consulta sem resposta")


def safe_error(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, (RuntimeError, TimeoutError)):
        return str(error)[:180] or type(error).__name__
    return type(error).__name__


def schema_jobs(soup):
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            value = json.loads(tag.string or "")
        except ValueError:
            continue
        queue = value[:] if isinstance(value, list) else [value]
        while queue:
            item = queue.pop()
            if not isinstance(item, dict):
                continue
            for key in ("@graph", "mainEntity"):
                nested = item.get(key, [])
                queue.extend(nested if isinstance(nested, list) else [nested])
            types = item.get("@type", [])
            if "JobPosting" in (types if isinstance(types, list) else [types]):
                yield item


def names(value) -> list[str]:
    values = value if isinstance(value, list) else [value]
    result = []
    for item in values:
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name:
            result.append(name)
    return result
