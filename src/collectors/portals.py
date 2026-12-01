import asyncio
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup

from src.collectors import monitor_parsers as parsers
from src.collectors.base import (BaseCollector, closing_time, content, full_posting_text, log, parse_time, safe_error,
                                   schema_job_text, schema_jobs)
from src.collectors.public_page import public_page
from src.core.models import JobPosting, normalized
from src.filters.rules import contains_any

DETAIL_SELECTORS = (
    "article",
    "main",
    ".job-tab-content",
    ".job-description__text",
    ".js_vacancyDataPanels",
    ".js_vacancyData",
    '[itemprop="description"]:not(meta)',
)


def _title_matches(expected: str, candidate: str) -> bool:
    if not expected or not candidate:
        return False
    if expected == candidate:
        return True
    if f" {expected} " in f" {candidate} ":
        return True
    return len(candidate) >= 8 and len(candidate.split()) >= 2 and f" {candidate} " in f" {expected} "


async def fetch_full_description(client: httpx.AsyncClient, job: JobPosting) -> str:
    """Lê o anúncio individual de um portal que fornece resumos nas buscas."""
    host = {"infojobs": "infojobs.com.br", "vagascom": "vagas.com.br"}.get(job.source)
    if not host or urlsplit(job.url).hostname not in (host, "www." + host):
        return ""
    try:
        async with asyncio.timeout(10):
            final, soup = await public_page(client, job.url)
        if urlsplit(final).hostname not in (host, "www." + host):
            return ""
        title = normalized(job.title)
        items = list(schema_jobs(soup))
        matched = next((item for item in items if normalized(item.get("title") or "") == title), None)
        if matched is None:
            matched = next((item for item in items if _title_matches(title, normalized(item.get("title") or ""))), None)
        structured = schema_job_text(matched) if matched else ""
        headings = [normalized(h.get_text(" ", strip=True)) for h in soup.select("h1")]
        if not structured and not any(_title_matches(title, heading) for heading in headings):
            return ""
        if matched and (expires_at := closing_time(matched.get("validThrough"))):
            job.expires_at = expires_at
        details = next(
            (node for selector in DETAIL_SELECTORS
             if (node := soup.select_one(selector)) and node.get_text(" ", strip=True)),
            None,
        )
        return full_posting_text(details, structured)
    except (httpx.HTTPError, OSError, TypeError, ValueError) as error:
        log.info("%s · descrição individual indisponível · %s", job.source, safe_error(error))
        return ""


class HtmlBoard(BaseCollector):
    def queries(self):
        for term in self.ctx.settings.search_terms:
            if self.name == "infojobs":
                yield term.strip()
            else:
                yield normalized(term).replace(" ", "-")

    async def fetch(self, query: str) -> AsyncIterator[JobPosting]:
        if self.name == "infojobs":
            response = await self.get(
                f"{parsers.INFOJOBS_BASE}/empregos.aspx",
                params={"palabra": query, "campo": "griddate", "orden": "desc"},
            )
            soup = BeautifulSoup(response.text, "html.parser")
            rows = parsers._extrair_jsonld(soup) or parsers._extrair_cards(soup, "Brasil")
        else:
            response = await self.get(f"{parsers.VAGASCOM_BASE}/vagas-de-{query}", params={"ordenar_por": "mais_recentes"})
            rows = parsers._vc_extrair_cards(response.text)
        for row in rows[:self.ctx.settings.results_per_search]:
            stamp, precision = parse_time(row.get("date_posted"))
            yield JobPosting(source=self.name, title=row["title"], url=row["job_url"],
                             company=row["company"], location=row["location"], level=row.get("level", ""),
                             is_remote=row.get("remote", False), workplace=row.get("workplace", "unknown"),
                             description=row["description"], form_url=row.get("form_url"), published_at=stamp, precision=precision,
                             applicant_regions=row.get("applicant_regions", []), expires_at=closing_time(row.get("valid_through")))


def _nube_value(entry: Any) -> str:
    if isinstance(entry, str):
        return content(entry)
    if isinstance(entry, list):
        items = []
        for item in entry:
            if isinstance(item, dict):
                part = " - ".join(
                    text for key in ("titulo", "nome", "texto", "descricao", "valor")
                    if isinstance(item.get(key), str) and (text := content(item[key]))
                )
            elif isinstance(item, (str, int, float)):
                part = content(str(item))
            else:
                part = ""
            if part:
                items.append(part)
        return "\n".join(items)
    return ""


class Nube(BaseCollector):
    sitemap = "https://www.nube.com.br/sitemap-vagas.xml"
    detail = "https://www.nube.com.br/api/portal/buscar_vaga_encaminhamento"

    def queries(self):
        return ["sitemap"]

    async def fetch(self, query: str) -> AsyncIterator[JobPosting]:
        root = ElementTree.fromstring((await self.get(self.sitemap)).content)
        links = root.findall(".//{*}loc")
        if not links:
            raise RuntimeError("O sitemap do Nube veio sem links")
        for element in links:
            url = (element.text or "").strip()
            match = parsers._NUBE_URL.search(url)
            if not match or urlsplit(url).hostname != "www.nube.com.br":
                continue
            code, kind, slug = match.groups()
            suffix = parsers._NUBE_CAUDA.match(slug)
            if not suffix or url in self.ctx.known_nube:
                continue
            label = suffix["meio"].replace("-", " ")
            if not contains_any(label, self.ctx.settings.roles):
                continue
            title = ("Estágio" if kind.lower() == "estagio" else "Aprendiz") + " em " + label
            description = ""
            if self.ctx.last_nube and self.ctx.last_nube >= self.ctx.cutoff:
                # A primeira leitura serve só de inventário. Depois detalhamos as inclusões.
                try:
                    response = await self.get(self.detail, params={"id_vaga": code, "titulo": slug})
                    payload = response.json()["param"]
                    fields = payload["requisito"]["linhas"]
                    if not isinstance(fields, dict):
                        raise ValueError("Formato inesperado no detalhe")
                except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
                    self.errors += 1
                    log.warning("nube · detalhe %s indisponível · %s", code, safe_error(error))
                    continue
                sections = []
                for key, value in fields.items():
                    if not isinstance(value, dict) or not value.get("mostrar", True):
                        continue
                    heading = content(str(value.get("titulo") or value.get("label") or "")) or key.replace("_", " ").strip()
                    parts = []
                    for subkey in ("valor", "texto", "lista"):
                        part = _nube_value(value.get(subkey))
                        if part and part not in parts:
                            parts.append(part)
                    if parts:
                        body = "\n".join(parts)
                        sections.append(f"{heading}: {body}" if "\n" not in body else f"{heading}\n{body}")
                for extra_key in ("descricao", "observacao", "observacoes", "informacoes_adicionais"):
                    if isinstance(payload.get(extra_key), str) and (extra_text := content(payload[extra_key])):
                        sections.append(extra_text)
                description = "\n\n".join(sections)
            yield JobPosting(source=self.name, title=title, url=url, precision="discovery",
                             location=f"{label}, {suffix['uf'].upper()}", salary="R$ " + suffix["valor"],
                             description=description)
