import json
import os
import re
from collections.abc import AsyncIterator
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup

from src.collectors.base import (BaseCollector, content, full_posting_text, log, meta, names, parse_time,
                                   safe_error, schema_job_text, schema_jobs)
from src.collectors.careers import expired
from src.collectors.google_forms import NON_JOB, inspect_page, inspect_response
from src.collectors.public_page import public_page
from src.core.forms import (CALENDAR_DATE, CLOSED_APPLICATION, application_deadline, application_forms, calendar_date,
                            form_alias_pair, google_form_url)
from src.core.models import JobPosting, canonical_url, plain
from src.filters.rules import contains_any


SKIP_HOSTS = {
    "wikipedia.org", "pt.wikipedia.org", "en.wikipedia.org", "en.m.wikipedia.org",
    "youtube.com", "www.youtube.com", "music.youtube.com",
    "dicio.com.br", "www.dicio.com.br", "significados.com.br", "www.significados.com.br",
    "querobolsa.com.br", "www.alura.com.br", "alura.com.br", "desenvolvedor.io",
    "horadecodar.com.br", "www.orientacarreira.com.br", "dictionary.cambridge.org",
    "forms.office.com", "forms.cloud.microsoft", "workspace.google.com", "developer.microsoft.com",
}
VISIBLE_PUBLICATION = re.compile(
    rf"^\s*(?:(?:vaga aberta )?publicad[oa](?: em)?|data de publicacao|date posted|posted(?: on)?)"
    rf"\s*:?\s*({CALENDAR_DATE})\b", re.M
)
APPLY_LABEL = re.compile(r"\b(?:candidate-se|candidatar|inscreva-se|apply now|apply for (?:this|the) (?:job|position))\b")
APPLY_SUBMIT = re.compile(r"\b(?:send (?:your |an? )?application|submit (?:your |an? )?application|enviar (?:a |sua |o |seu )?(?:candidatura|inscricao|curriculo))\b")
APPLY_ACTION = re.compile(r"(?:^|[/_-])(?:apply|applications?|candidate-se|candidatura|inscricao)(?=$|[/_.-])")


def linked_application(url, container) -> str | None:
    if not container:
        return None
    posting_url = canonical_url(url)
    for anchor in container.select("a[href]"):
        if not APPLY_LABEL.search(plain(anchor.get_text(" ", strip=True))):
            continue
        try:
            link = canonical_url(urljoin(url, anchor["href"]))
        except ValueError:
            continue
        if link != posting_url and not google_form_url(link):
            return link
    return None


def embedded_application(url, container) -> str | None:
    for form in container.select("form"):
        if form.has_attr("hidden") or form.find_parent(("nav", "footer", "aside")):
            continue
        if not form.select_one('input:not([type=hidden], [type=submit], [disabled]), textarea:not([disabled]), select:not([disabled])'):
            continue
        try:
            action = urlsplit(canonical_url(urljoin(url, form.get("action") or url)))
        except ValueError:
            continue
        if action.hostname in {"forms.gle", "docs.google.com"}:
            continue
        controls = [node.get("value", "") or node.get_text(" ", strip=True)
                    for node in form.select('button:not([disabled]), input[type=submit]:not([disabled])')]
        labels = plain(" ".join([form.get("aria-label", ""), *controls]))
        if APPLY_ACTION.search(plain(action.path)) or APPLY_LABEL.search(labels) or APPLY_SUBMIT.search(labels):
            # O navegador precisa abrir a página que contém o formulário, e não o destino do envio.
            return canonical_url(url)
    return None


def web_publication(soup, container):
    element = container.select_one('[itemprop="datePublished"], time.published[datetime]') if container else None
    value = element and (element.get("datetime") or element.get("content"))
    stamp, precision = parse_time(meta(soup, "article:published_time") or value)
    if stamp:
        return stamp, precision
    main = soup.select_one("main") or container or soup
    match = VISIBLE_PUBLICATION.search(plain(main.get_text("\n", strip=True)))
    if match and (day := calendar_date(match[1])):
        return parse_time(day.isoformat())
    return None, "unknown"


def web_posting(url, soup, ctx) -> JobPosting | None:
    if form := google_form_url(url):
        return inspect_page(form, soup, ctx.settings.roles, ctx.now).posting()
    jobs = {json.dumps(item, sort_keys=True): item for item in schema_jobs(soup)}
    container = soup.select_one("article") or soup.select_one("main") or soup.body
    if len(jobs) == 1:
        item = next(iter(jobs.values()))
        if not item.get("title"):
            return None
        description = content(item.get("description"))
        full_description = full_posting_text(container, schema_job_text(item))
        regions = names(item.get("applicantLocationRequirements"))
        places = item.get("jobLocation") or []
        locations = []
        for place in places if isinstance(places, list) else [places]:
            address = place.get("address") if isinstance(place, dict) else None
            if isinstance(address, dict):
                locations.extend(names(address.get("addressLocality")) + names(address.get("addressCountry")))
        stamp, precision = parse_time(item.get("datePosted"))
        if not stamp:
            stamp, precision = web_publication(soup, container)
        native_application = embedded_application(url, container) if container else None
        if container:
            for unrelated in container.select("nav, footer, aside, script, style, form"):
                unrelated.decompose()
        visible = content(str(container)) if container else ""
        candidates = application_forms(description)
        if not candidates:
            candidates = application_forms(visible)
            if form_alias_pair(candidates):
                description += "\nCandidatura: " + " ".join(sorted(candidates))
        form = next(iter(candidates)) if len(candidates) == 1 else None
        if expired(item.get("validThrough"), ctx.now) or CLOSED_APPLICATION.search(plain(visible)):
            description += "\nInscrições encerradas."
        elif deadline := application_deadline(visible):
            description = f"Prazo de candidatura: {deadline.isoformat()}\n{description}"
        return JobPosting(source="web", url=url, title=item["title"], description=description,
                          full_description=full_description,
                          company=", ".join(names(item.get("hiringOrganization"))), location=", ".join(regions or locations),
                          applicant_regions=regions, is_remote="TELECOMMUTE" in names(item.get("jobLocationType")),
                          application_url=linked_application(url, container) or native_application,
                          form_url=form, published_at=stamp,
                          precision="first_seen" if not stamp and (form or form_alias_pair(candidates) or native_application) else precision)
    if jobs or not container:
        return None
    # Sem dados estruturados, exige um anúncio individual com uma ação de candidatura.
    headings = container.select("h1") or soup.select("h1")
    if len(headings) != 1:
        return None
    title = headings[0].get_text(" ", strip=True)
    if NON_JOB.search(plain(title)):
        return None
    stamp, precision = web_publication(soup, container)
    native_application = embedded_application(url, container)
    full_description = full_posting_text(container)
    for unrelated in container.select("nav, footer, aside, script, style, form"):
        unrelated.decompose()
    description = content(str(container))
    candidates = application_forms(description)
    form = next(iter(candidates)) if len(candidates) == 1 else None
    if not (form or form_alias_pair(candidates)):
        if not contains_any(title, ctx.settings.roles):
            return None
        applies = any(APPLY_LABEL.search(plain(a.get_text(" ", strip=True))) for a in container.select("a[href]"))
        if not (CLOSED_APPLICATION.search(plain(description)) or native_application or (stamp and applies)):
            return None
    return JobPosting(source="web", title=title, url=url, description=description, form_url=form,
                      application_url=linked_application(url, container) or native_application,
                      full_description=full_description, published_at=stamp, precision=precision if stamp else "first_seen")


class WebSearch(BaseCollector):
    def __init__(self, name, ctx):
        super().__init__(name, ctx)
        self.seen = set()
        self.use_brave = True
        self.use_bing = False
        self.form_discards = {}
        self.closed_forms: set[str] = set()
        self.index_results = self.pages_read = 0

    def queries(self):
        return self.ctx.settings.web_queries

    async def results(self, query):
        if self.use_brave and (key := os.getenv("BRAVE_SEARCH_API_KEY", "").strip()):
            try:
                response = await self.get("https://api.search.brave.com/res/v1/web/search", follow_redirects=False,
                                          headers={"X-Subscription-Token": key},
                                          params={"q": query, "country": "BR", "count": 20})
                data = response.json()
                web = data.get("web", {}) if isinstance(data, dict) and "error" not in data else None
                rows = web.get("results", []) if isinstance(web, dict) else None
                if not isinstance(rows, list):
                    raise RuntimeError("Resposta de busca inválida")
                return [(i["url"], (i.get("title") or "") + " " + (i.get("description") or ""))
                        for i in rows if isinstance(i, dict) and i.get("url")]
            except (httpx.HTTPError, ValueError, RuntimeError) as error:
                self.errors += 1
                self.use_brave = False
                log.warning("web · Brave · %s. Consultando outro índice.", safe_error(error))
        if not self.use_bing:
            try:
                response = await self.get(
                    "https://br.search.yahoo.com/search",
                    params={"p": query, "ei": "UTF-8"},
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
                    },
                )
                if response.status_code != 200:
                    raise RuntimeError(f"HTTP {response.status_code}")
                soup = BeautifulSoup(response.content, "html.parser")
                if soup.select_one("form#challenge"):
                    raise RuntimeError("Índice HTML indisponível")
                results = []
                for card in soup.select("div.algo, div.Sr, .dd.algo"):
                    link = card.select_one("a[href]")
                    if not link:
                        continue
                    href = link["href"]
                    match = re.search(r"/RU=([^/]+)/", href)
                    target = unquote(match[1]) if match else href
                    host = (urlsplit(target).hostname or "").lower()
                    if target.startswith("http") and host and not (host == "yahoo.com" or host.endswith(".yahoo.com")):
                        results.append((target, card.get_text(" ", strip=True)))
                no_results = bool(soup.select_one(".compText, .no-results")) or "nao encontramos resultados" in plain(soup.get_text(" "))
                if results or no_results:
                    return results
                raise RuntimeError("Índice HTML indisponível")
            except (httpx.HTTPError, RuntimeError) as error:
                self.errors += 1
                self.use_bing = True
                log.warning("web · Yahoo · %s. Consultando o índice RSS do Bing.", safe_error(error))
        response = await self.get("https://www.bing.com/search", params={
            "q": query, "format": "rss", "setlang": "pt-br", "cc": "br"})
        root = ElementTree.fromstring(response.content)
        if root.find("channel") is None:
            raise RuntimeError("Índice RSS indisponível")
        return [(i.findtext("link") or "", (i.findtext("title") or "") + " " + (i.findtext("description") or ""))
                for i in root.findall("./channel/item")]

    async def fetch(self, query: str) -> AsyncIterator[JobPosting]:
        inspected = 0
        pages_before = self.pages_read
        results = await self.results(query)
        self.index_results += len(results)
        ranked = []
        for target, snippet in results:
            try:
                form = google_form_url(target)
                url = form or canonical_url(target)
            except ValueError:
                continue
            if url in self.seen or not url.startswith("https://"):
                continue
            host = (urlsplit(url).hostname or "").lower()
            if host in SKIP_HOSTS or (host == "docs.google.com" and not form):
                continue
            role = contains_any(snippet, self.ctx.settings.roles)
            mentions_form = bool(re.search(r"forms\.gle|docs\.google\.com/forms|google form", snippet, re.I))
            priority = (not (role or form or mentions_form), bool(form), not role, not mentions_form)
            ranked.append((priority, url, form))
        for _, url, form in sorted(ranked, key=lambda result: result[0]):
            if url in self.seen:
                continue
            inspected += 1
            try:
                final, soup = await public_page(self.ctx.client, url)
                self.pages_read += 1
                self.seen.add(url)
                if link := form or google_form_url(final):
                    inspection = inspect_response(link, final, soup, self.ctx.settings.roles, self.ctx.now)
                    self.seen.add(inspection.url)
                    self.form_discards.pop(link, None)
                    if job := inspection.posting():
                        job.form_listed_url = link
                        yield job
                    else:
                        status = "unrelated" if inspection.status == "open" else inspection.status
                        self.form_discards[inspection.url] = status
                        if status == "closed":
                            self.closed_forms.update((link, inspection.url))
                elif job := web_posting(final, soup, self.ctx):
                    yield job
            except (ValueError, OSError, httpx.HTTPError) as error:
                if form:
                    closed = isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (404, 410)
                    self.form_discards[form] = "closed" if closed else "listed"
                    if closed:
                        self.closed_forms.add(form)
                self.errors += 1
                log.warning("web · %s · %s", urlsplit(url).hostname, safe_error(error))
            if inspected >= min(self.ctx.settings.web_pages_per_query, self.ctx.settings.results_per_search):
                break
        if inspected and self.pages_read == pages_before:
            raise RuntimeError("Nenhuma página do índice pôde ser lida")
