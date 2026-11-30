import json
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from src.collectors.base import BaseCollector, content, full_posting_text, log, parse_time, safe_error
from src.core.models import JobPosting
from src.filters.rules import contains_any


class Gupy(BaseCollector):
    endpoint = "https://portal.gupy.io/api/job-search/jobs"

    def queries(self):
        return self.ctx.settings.search_terms

    async def fetch(self, query: str) -> AsyncIterator[JobPosting]:
        limit = self.ctx.settings.results_per_search
        for offset in range(0, limit, 50):
            params = {"jobName": query, "offset": offset, "limit": min(50, limit - offset),
                      "sortBy": "publishedDate", "sortOrder": "desc"}
            if self.ctx.settings.remote:
                params["workplaceType"] = "remote"
            response = await self.get(self.endpoint, params=params)
            rows = response.json()["data"]
            if not isinstance(rows, list):
                raise RuntimeError("Formato inesperado na listagem da Gupy")
            for row in rows:
                if not row.get("name") or not row.get("jobUrl"):
                    continue
                url = row["jobUrl"]
                host = urlsplit(url).hostname or ""
                if not host.endswith(".gupy.io") or urlsplit(url).scheme != "https":
                    continue
                stamp, precision = parse_time(row.get("publishedDate"))
                if row.get("type") == "vacancy_type_talent_pool":
                    continue
                modes = {"remote": "remote", "hybrid": "hybrid", "on-site": "onsite", "on_site": "onsite",
                         "onsite": "onsite", "in-person": "onsite", "in_person": "onsite"}
                mode = modes.get((row.get("workplaceType") or "").lower(), "unknown")
                job = JobPosting(
                    source=self.name, title=row["name"], company=row.get("careerPageName") or "",
                    location=", ".join(filter(None, [row.get("city"), row.get("state")])),
                    is_remote=mode == "remote", workplace=mode,
                    url=url, published_at=stamp, precision=precision, description=content(row.get("description")),
                )
                if (stamp and stamp >= self.ctx.cutoff and contains_any(job.title, self.ctx.settings.roles)
                        and not (self.ctx.settings.remote and mode in ("onsite", "hybrid"))):
                    try:
                        detail = await self.get(url)
                        soup = BeautifulSoup(detail.text, "html.parser")
                        script = soup.find("script", id="__NEXT_DATA__")
                        info = {}
                        if script:
                            try:
                                payload = json.loads(script.get_text())
                                candidate = payload.get("props", {}).get("pageProps", {}).get("job")
                                if isinstance(candidate, dict):
                                    info = candidate
                            except (ValueError, AttributeError):
                                pass
                        parts = [
                            text
                            for key in ("description", "responsibilities", "prerequisites", "relevantExperiences")
                            if (text := content(info.get(key)))
                        ]
                        if parts:
                            job.description = "\n\n".join(parts)
                        extra = content(info.get("additionalInformation"))
                        structured = "\n\n".join(filter(None, (job.description, extra)))
                        container = soup.select_one("article") or soup.select_one("main")
                        if full := full_posting_text(container, structured):
                            job.full_description = full
                            if not job.description:
                                job.description = full
                        detail_mode = modes.get((info.get("workplaceType") or "").lower())
                        if detail_mode:
                            job.workplace = detail_mode
                            job.is_remote = detail_mode == "remote"
                        job.location = ", ".join(filter(None, [info.get("addressCity"), info.get("addressState")])) or job.location
                    except Exception as error:
                        log.warning("gupy · detalhe indisponível · %s", safe_error(error))
                yield job
            if len(rows) < params["limit"]:
                break
