import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from src.core.config import AiBudget, Settings
from src.core.forms import application_form, google_form_url
from src.core.models import FORM_SECTION, STATUS_LABELS, Analysis, CandidacyProgress, Decision, JobPosting, Status, canonical_url, normalized
from src.filters.profile import read_profile
from src.filters.rules import APPLICATION_CLOSED, TIME_FILTERS, application_rejection, evaluate, evaluate_application
from src.filters.workplace import available_from_brazil, workplace

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    url TEXT UNIQUE,
    posting TEXT NOT NULL,
    decision TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'nova',
    progress TEXT NOT NULL DEFAULT '{}',
    collected_at TEXT NOT NULL,
    eligible_at TEXT,
    delivery TEXT NOT NULL DEFAULT 'filtered',
    notified_at TEXT
);
CREATE TABLE IF NOT EXISTS aliases (
    alias TEXT PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS aliases_by_job ON aliases(job_id);
CREATE INDEX IF NOT EXISTS jobs_by_identity ON jobs(json_extract(posting,'$.id_hash'));
CREATE TABLE IF NOT EXISTS checkpoints (source TEXT PRIMARY KEY, completed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS profile_state (id INTEGER PRIMARY KEY CHECK(id=1), signature TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hunts (
    id INTEGER PRIMARY KEY, finished TEXT NOT NULL, hours INTEGER NOT NULL,
    listings INTEGER NOT NULL, sources_ok INTEGER NOT NULL, sources_total INTEGER NOT NULL, errors INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_calls (
    id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, started REAL NOT NULL,
    tokens INTEGER NOT NULL, outcome TEXT NOT NULL DEFAULT 'reserved', analysis TEXT
);
CREATE INDEX IF NOT EXISTS ai_calls_fingerprint ON ai_calls(fingerprint, started);
CREATE INDEX IF NOT EXISTS ai_calls_started ON ai_calls(started);
CREATE TABLE IF NOT EXISTS ai_cooldown (provider TEXT PRIMARY KEY, until REAL NOT NULL);
"""
LEGACY_AI_REASONS = {"Senioridade acima do perfil pela IA", "Vaga de estágio bloqueada pelo perfil"}
SYNDICATED_SOURCES = {"linkedin", "indeed", "infojobs", "vagascom", "programathor", "weworkremotely",
                      "himalayas", "comunidades", "hackernews"}
SYNDICATED_DOMAINS = {"linkedin.com", "indeed.com", "infojobs.com.br", "vagas.com.br", "programathor.com.br",
                      "weworkremotely.com", "himalayas.app", "news.ycombinator.com", "t.me"}


def announcement_priority(job: JobPosting) -> int:
    if google_form_url(job.url):
        return 0
    host = urlsplit(job.url).hostname or ""
    if job.source in SYNDICATED_SOURCES or any(host == domain or host.endswith("." + domain) for domain in SYNDICATED_DOMAINS):
        return 1
    return 2


class Repository:
    def __init__(self, path: Path, preview: bool = False):
        if preview:
            self.db = sqlite3.connect(":memory:")
            if path.is_file():
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                    source.backup(self.db)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            cols = {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}
            hunt_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(hunts)")}
            if "source_stats" not in hunt_cols:
                self.db.execute("ALTER TABLE hunts ADD COLUMN source_stats TEXT NOT NULL DEFAULT '[]'")
            if "result_ids" not in hunt_cols:
                self.db.execute("ALTER TABLE hunts ADD COLUMN result_ids TEXT")
            if "url" not in cols:
                self.db.execute("ALTER TABLE jobs ADD COLUMN url TEXT")
            if "progress" not in cols:
                self.db.execute("ALTER TABLE jobs ADD COLUMN progress TEXT NOT NULL DEFAULT '{}'")
            missing = self.db.execute("SELECT * FROM jobs WHERE url IS NULL ORDER BY id").fetchall()
            for row in missing:
                dup_posting = JobPosting.model_validate_json(row["posting"])
                url = dup_posting.url
                owner = self.db.execute(
                    "SELECT id, posting, eligible_at, delivery FROM jobs WHERE url=? AND id!=?",
                    (url, row["id"]),
                ).fetchone()
                if owner:
                    owner_posting = JobPosting.model_validate_json(owner["posting"])
                    preserved_full = self._preserve_full_description(owner_posting, dup_posting)
                    if preserved_full != owner_posting.full_description:
                        owner_posting = owner_posting.model_copy(update={"full_description": preserved_full})
                        self.db.execute("UPDATE jobs SET posting=? WHERE id=?", (owner_posting.model_dump_json(), owner["id"]))
                    self._merge_candidacy(owner["id"], row["id"])
                    self._merge_history(owner["id"], owner["delivery"], row)
                    if owner["eligible_at"] is None and row["eligible_at"] is not None:
                        self.db.execute("UPDATE jobs SET decision=? WHERE id=?", (row["decision"], owner["id"]))
                    self.db.execute("UPDATE OR IGNORE aliases SET job_id=? WHERE job_id=?", (owner["id"], row["id"]))
                    self.db.execute("DELETE FROM aliases WHERE job_id=?", (row["id"],))
                    self.db.execute("DELETE FROM jobs WHERE id=?", (row["id"],))
                else:
                    self.db.execute("UPDATE jobs SET url=? WHERE id=?", (url, row["id"]))
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_url_unique ON jobs(url)")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                self.db.execute("UPDATE jobs SET status='nova' WHERE status='salva'")
            if version < 3:
                rows = self.db.execute("SELECT id,posting FROM jobs WHERE json_extract(posting,'$.form_url') IS NOT NULL")
                postings = [(row["id"], JobPosting.model_validate_json(row["posting"])) for row in rows]
                for job_id, job in sorted(postings, key=lambda item: bool(google_form_url(item[1].url))):
                    self.db.executemany("INSERT OR IGNORE INTO aliases VALUES(?,?,?)",
                                        [(key, job_id, job.source) for key in self.form_aliases(job, include_location=True)])
                self.db.execute("PRAGMA user_version=3")

    @classmethod
    def for_settings(cls, settings: Settings, preview: bool = False) -> "Repository":
        repo = cls(settings.database, preview)
        try:
            _, records = read_profile(settings.resume)
        except OSError:
            records = []
        # Também restaura aprovações que versões anteriores revogaram apenas pelo parecer da IA.
        fields = {"roles", "positive", "blocked", "excluded_areas", "remote", "cities", "stack", "min_score",
                  "hours", "forms_lookback_days"}
        policy = ["remote-forms-v5", settings.model_dump(include=fields), [e.model_dump() for e in records]]
        signature = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
        try:
            with repo.db:
                repo.db.execute("BEGIN IMMEDIATE")
                previous = repo.db.execute("SELECT signature FROM profile_state WHERE id=1").fetchone()
                if previous and previous[0] == signature:
                    return repo
                now = datetime.now(timezone.utc)
                cutoff = now - timedelta(hours=settings.hours)
                checkpoint = repo.checkpoint("nube")
                rows = repo.db.execute("SELECT * FROM jobs").fetchall()
                for row in rows:
                    job = JobPosting.model_validate_json(row["posting"])
                    old = Decision.model_validate_json(row["decision"])
                    if not job.form_url and job.source != "himalayas":
                        job.form_url = application_form(job.ad_description)
                    if google_form_url(job.url) and any(
                        not google_form_url(JobPosting.model_validate_json(match["posting"]).url)
                        for match in repo.lookup(job)
                    ):
                        local = Decision(eligible=False, reason="Existe um anúncio para este formulário")
                    elif old.reason in LEGACY_AI_REASONS or (row["eligible_at"] and old.reason not in TIME_FILTERS):
                        local = evaluate_application(job, settings, records, now=now)
                    else:
                        local = evaluate(job, settings, cutoff, now, checkpoint, records,
                                         first_seen=datetime.fromisoformat(row["collected_at"]))
                        if local.reason in TIME_FILTERS:
                            continue
                    local = local.model_copy(update={"analysis": old.analysis})
                    repo.db.execute("""UPDATE jobs SET posting=?, decision=?,
                                       eligible_at=CASE WHEN ? THEN coalesce(eligible_at,collected_at) ELSE eligible_at END,
                                       delivery=CASE WHEN ? AND delivery='filtered' THEN 'pending' ELSE delivery END WHERE id=?""",
                                    (job.model_dump_json(), local.model_dump_json(), local.eligible, local.eligible, row["id"]))
                repo.db.execute("INSERT OR REPLACE INTO profile_state VALUES(1,?)", (signature,))
        except Exception:
            repo.db.close()
            raise
        return repo

    def reserve_ai(self, fingerprint: str, provider: str, tokens: int, limits: AiBudget, preview: bool):
        """Reserva antes do HTTP. Outra execução vê a reserva mesmo após uma queda."""
        now = time.time()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            cached = self.db.execute("SELECT analysis FROM ai_calls WHERE fingerprint=? AND analysis IS NOT NULL LIMIT 1",
                                     (fingerprint,)).fetchone()
            if cached:
                return "cache", Analysis.model_validate_json(cached[0])
            if preview:
                return "preview", None
            cooldown = self.db.execute("SELECT until FROM ai_cooldown WHERE provider=?", (provider,)).fetchone()
            if cooldown and cooldown[0] > now:
                return "cooldown", None
            recent = self.db.execute("SELECT outcome FROM ai_calls WHERE fingerprint=? AND started>? ORDER BY id DESC LIMIT 1",
                                     (fingerprint, now - 120)).fetchone()
            if recent:
                return "busy" if recent[0] == "reserved" else "recent_failure", None
            count, used = self.db.execute("SELECT count(*), coalesce(sum(tokens),0) FROM ai_calls WHERE started>?",
                                          (now - 86400,)).fetchone()
            if count >= limits.requests_per_24h or used + tokens > limits.tokens_per_24h or tokens > limits.tokens_per_minute:
                return "budget", None
            minute, oldest = self.db.execute("SELECT coalesce(sum(tokens),0), min(started) FROM ai_calls WHERE started>?",
                                             (now - 60,)).fetchone()
            if minute + tokens > limits.tokens_per_minute:
                return "wait", max(0.1, oldest + 60 - now)
            call = self.db.execute("INSERT INTO ai_calls(fingerprint,started,tokens) VALUES(?,?,?)",
                                   (fingerprint, now, tokens))
            return "reserved", call.lastrowid

    def finish_ai(self, call_id: int, analysis: Analysis | None, tokens: int | None):
        with self.db:
            self.db.execute("UPDATE ai_calls SET outcome=?, analysis=?, tokens=coalesce(?,tokens) WHERE id=?",
                            ("ok" if analysis else "failed", analysis.model_dump_json() if analysis else None,
                             tokens, call_id))

    def pause_ai(self, provider: str, seconds: float):
        with self.db:
            self.db.execute("""INSERT INTO ai_cooldown VALUES(?,?) ON CONFLICT(provider)
                               DO UPDATE SET until=max(until,excluded.until)""", (provider, time.time() + seconds))

    def ai_usage(self):
        return self.db.execute("SELECT count(*), coalesce(sum(tokens),0) FROM ai_calls WHERE started>?",
                               (time.time() - 86400,)).fetchone()

    @staticmethod
    def form_aliases(job: JobPosting, *, include_location: bool = False) -> list[str]:
        title = re.sub(r"^(?:(?:formulario de |processo seletivo |candidatura |inscricao |para |vaga |de |application for )+)", "",
                       normalized(job.title))
        title = re.sub(r"\bpessoa (?=desenvolvedor)", "", title)
        title = re.sub(r"\b(?:desenvolvedora?|developer)\b", "dev", title)
        title = re.sub(r"\b(front|back) end\b", r"\1end", title)
        title = re.sub(r"\bfull stack\b", "fullstack", title)
        title = re.sub(r"\bjr\b", "junior", title)
        keys = ["form-v2:" + link + "|" + title for link in dict.fromkeys((job.form_url, job.form_listed_url)) if link]
        location = normalized(job.location)
        if include_location and location:
            return keys + [key + "|" + location for key in keys]
        return keys

    @staticmethod
    def aliases(job: JobPosting) -> list[str]:
        keys = ["url:" + job.url, "id:" + job.id_hash]
        if job.location:
            keys.append("location:" + job.id_hash + "|" + normalized(job.location))
        keys.extend(Repository.form_aliases(job, include_location=True))
        return keys

    def lookup(self, job: JobPosting):
        keys = self.aliases(job)
        placeholders = ",".join("?" for _ in keys)
        rows = self.db.execute(
            f"""SELECT j.*, EXISTS(SELECT 1 FROM aliases WHERE job_id=j.id AND alias=?) AS exact_url,
                      EXISTS(SELECT 1 FROM aliases WHERE job_id=j.id AND source=? AND alias LIKE 'url:%') AS known_source
               FROM jobs j WHERE j.url=? OR json_extract(j.posting,'$.id_hash')=?
                  OR j.id IN (SELECT job_id FROM aliases WHERE alias IN ({placeholders}))
               ORDER BY (j.eligible_at IS NOT NULL) DESC, (j.delivery='sent') DESC,
               (j.delivery='uncertain') DESC, (j.delivery='pending') DESC, j.id""",
            (keys[0], job.source, job.url, job.id_hash, *keys),
        ).fetchall()
        matches = []
        possible = []
        ambiguous = False
        target = urlsplit(job.url)
        for row in rows:
            if row["exact_url"] or row["url"] == job.url:
                matches.append(row)
                continue
            other = JobPosting.model_validate_json(row["posting"])
            # Duas requisições da mesma empresa podem ter título idêntico em locais diferentes.
            locations_match = not other.location or not job.location or normalized(other.location) == normalized(job.location)
            same_form = set(self.form_aliases(job)).intersection(self.form_aliases(other)) and (
                not job.company or not other.company or normalized(job.company) == normalized(other.company))
            if not locations_match:
                continue
            same_source = row["known_source"] or other.source == job.source
            original = urlsplit(other.url)
            distinct_postings = (target.hostname == original.hostname and target.path != original.path and
                                 target.hostname.endswith((".gupy.io", ".ashbyhq.com", ".greenhouse.io", "amazon.jobs")))
            if same_form and not distinct_postings and (not same_source or google_form_url(job.url) or google_form_url(other.url)):
                matches.append(row)
            elif job.id_hash == other.id_hash:
                if job.published_at and other.published_at and abs(job.published_at - other.published_at) > timedelta(days=7):
                    continue
                if same_source or distinct_postings:
                    ambiguous = True
                else:
                    possible.append(row)
        if not ambiguous and len(possible) == 1:
            matches.extend(possible)
        return matches

    @staticmethod
    def _preserve_full_description(target: JobPosting, fallback: JobPosting) -> str:
        fallback_full = fallback.full_description
        if FORM_SECTION in fallback_full and (target.form_status != "open" or target.form_details != fallback.form_details):
            fallback_full = fallback_full.partition(FORM_SECTION)[0]
        fallback_text = fallback_full.strip()
        if not fallback_text:
            return target.full_description
        target_text = target.full_description.strip()
        if not target_text:
            return fallback_full
        if target.detail_checked_at and (not fallback.detail_checked_at or target.detail_checked_at >= fallback.detail_checked_at):
            return target.full_description
        same_context = (
            target.url == fallback.url
            or (bool(target.description.strip()) and target.description.strip() == fallback.description.strip())
        )
        if same_context and len(target_text) < len(fallback_text):
            return fallback_full
        return target.full_description

    def _merge_history(self, job_id: int, delivery: str, duplicate: sqlite3.Row) -> str:
        states = {"filtered": 0, "pending": 1, "uncertain": 2, "sent": 3}
        if states.get(duplicate["delivery"], -1) > states.get(delivery, -1):
            delivery = duplicate["delivery"]
        self.db.execute(
            """UPDATE jobs SET collected_at=min(collected_at,?), delivery=?,
                   eligible_at=coalesce(min(eligible_at,?),eligible_at,?), notified_at=coalesce(notified_at,?)
               WHERE id=?""",
            (duplicate["collected_at"], delivery, duplicate["eligible_at"], duplicate["eligible_at"],
             duplicate["notified_at"], job_id),
        )
        return delivery

    def _merge_candidacy(self, job_id: int, duplicate_id: int) -> None:
        current = self.db.execute("SELECT status,progress FROM jobs WHERE id=?", (job_id,)).fetchone()
        duplicate = self.db.execute("SELECT status,progress FROM jobs WHERE id=?", (duplicate_id,)).fetchone()
        current_status = "nova" if current["status"] == "salva" else current["status"]
        duplicate_status = "nova" if duplicate["status"] == "salva" else duplicate["status"]
        status = current_status if current_status != "nova" else duplicate_status
        current_progress = CandidacyProgress.model_validate_json(current["progress"] or "{}")
        duplicate_progress = CandidacyProgress.model_validate_json(duplicate["progress"] or "{}")
        merged = duplicate_progress.model_dump(exclude_none=True) | current_progress.model_dump(exclude_none=True)
        if current_status != "reprovada" and status == "reprovada":
            primary, secondary = duplicate_progress, current_progress
        elif current_status == "reprovada" or current_progress.etapa_reprovacao:
            primary, secondary = current_progress, duplicate_progress
        else:
            primary, secondary = duplicate_progress, current_progress
        if primary.etapa_reprovacao:
            merged["etapa_reprovacao"] = primary.etapa_reprovacao
            if primary.motivo_reprovacao is not None:
                merged["motivo_reprovacao"] = primary.motivo_reprovacao
            elif secondary.etapa_reprovacao == primary.etapa_reprovacao and secondary.motivo_reprovacao is not None:
                merged["motivo_reprovacao"] = secondary.motivo_reprovacao
            else:
                merged.pop("motivo_reprovacao", None)
        elif secondary.etapa_reprovacao:
            merged["etapa_reprovacao"] = secondary.etapa_reprovacao
            if secondary.motivo_reprovacao is not None:
                merged["motivo_reprovacao"] = secondary.motivo_reprovacao
            else:
                merged.pop("motivo_reprovacao", None)
        progress = CandidacyProgress.model_validate(merged)
        self.db.execute("UPDATE jobs SET status=?,progress=? WHERE id=?",
                        (status, progress.model_dump_json(exclude_none=True), job_id))

    def record(self, job: JobPosting, decision: Decision, now: datetime, *, keep_approved: bool = False) -> int:
        if (url := canonical_url(job.url)) != job.url:
            job = job.model_copy(update={"url": url})
        stamp = now.astimezone(timezone.utc).isoformat()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            matches = self.lookup(job)
            if not matches:
                row = self.db.execute(
                    "INSERT INTO jobs(url,posting,decision,collected_at) VALUES(?,?,?,?)",
                    (job.url, job.model_dump_json(), decision.model_dump_json(), stamp),
                )
                job_id = row.lastrowid
                delivery = "filtered"
                was_approved = False
            else:
                # A cópia conserva o vínculo com o anúncio de origem.
                matches.sort(key=lambda row: announcement_priority(JobPosting.model_validate_json(row["posting"])), reverse=True)
                keep = matches[0]
                previous = JobPosting.model_validate_json(keep["posting"])
                previous_decision = Decision.model_validate_json(keep["decision"])
                if decision.reason == APPLICATION_CLOSED and not job.form_url and previous.form_url:
                    job = job.model_copy(update={"form_url": previous.form_url, "form_listed_url": previous.form_listed_url,
                                                 "form_status": "closed"})
                prefer_ad = announcement_priority(job) > announcement_priority(previous)
                job_id, delivery = keep["id"], keep["delivery"]
                was_approved = keep["eligible_at"] is not None
                previous_posting_updated = False
                had_full_description = bool(previous.full_description.strip())
                best_dup_full = ""
                # Uma URL antes anônima pode ganhar empresa e unir dois registros sem duplicar links.
                for duplicate in matches[1:]:
                    dup_posting = JobPosting.model_validate_json(duplicate["posting"])
                    if not had_full_description:
                        if len(dup_posting.full_description.strip()) > len(best_dup_full.strip()):
                            best_dup_full = dup_posting.full_description
                    else:
                        preserved_dup = self._preserve_full_description(previous, dup_posting)
                        if preserved_dup != previous.full_description:
                            previous = previous.model_copy(update={"full_description": preserved_dup})
                            previous_posting_updated = True
                    self._merge_candidacy(job_id, duplicate["id"])
                    self.db.execute("UPDATE OR IGNORE aliases SET job_id=? WHERE job_id=?", (job_id, duplicate["id"]))
                    self.db.execute("DELETE FROM aliases WHERE job_id=?", (duplicate["id"],))
                    delivery = self._merge_history(job_id, delivery, duplicate)
                    was_approved = was_approved or duplicate["eligible_at"] is not None
                    self.db.execute("DELETE FROM jobs WHERE id=?", (duplicate["id"],))
                if not had_full_description and best_dup_full:
                    previous = previous.model_copy(update={"full_description": best_dup_full})
                    previous_posting_updated = True
                if previous_posting_updated:
                    self.db.execute("UPDATE jobs SET posting=? WHERE id=?", (previous.model_dump_json(), job_id))
                if not keep["url"]:
                    self.db.execute("UPDATE OR IGNORE jobs SET url=? WHERE id=?", (job.url, job_id))
                if previous.url != job.url:
                    self.db.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?)", ("url:" + previous.url, job_id, previous.source))
                preserved = self._preserve_full_description(job, previous)
                if preserved != job.full_description:
                    job = job.model_copy(update={"full_description": preserved})
            self.db.executemany(
                "INSERT OR IGNORE INTO aliases VALUES(?,?,?)",
                [(key, job_id, job.source) for key in self.aliases(job)],
            )

            def persist_previous_full_description() -> None:
                if not matches:
                    return
                updated_full = self._preserve_full_description(previous, job)
                if updated_full != previous.full_description:
                    self.db.execute(
                        "UPDATE jobs SET posting=? WHERE id=?",
                        (previous.model_copy(update={"full_description": updated_full}).model_dump_json(), job_id),
                    )

            if matches and job.url != previous.url:
                if announcement_priority(job) < announcement_priority(previous):
                    persist_previous_full_description()
                    return job_id
                if previous_decision.reason == APPLICATION_CLOSED and not prefer_ad:
                    persist_previous_full_description()
                    return job_id
            posting_written = False
            if was_approved:
                # Vaga já aprovada e salva nunca é apagada do histórico em buscas futuras.
                if decision.eligible:
                    if (not prefer_ad and previous.url != job.url and previous.active_form and not job.active_form
                            and previous_decision.eligible):
                        persist_previous_full_description()
                        return job_id
                    inputs = {"title", "level", "description", "location", "workplace", "is_remote", "form_details"}
                    if (previous_decision.analysis and not decision.analysis and not decision.ai_unavailable
                            and previous.model_dump(include=inputs) == job.model_dump(include=inputs)
                            and previous_decision.skills == decision.skills and previous_decision.evidence == decision.evidence):
                        decision = decision.model_copy(update={"analysis": previous_decision.analysis})
                    approved_state = delivery if delivery in ("sent", "uncertain") else "pending"
                    self.db.execute(
                        "UPDATE jobs SET url=?, posting=?, decision=?, delivery=? WHERE id=?",
                        (job.url, job.model_dump_json(), decision.model_dump_json(), approved_state, job_id),
                    )
                    posting_written = True
                elif (prefer_ad or previous.url == job.url or decision.reason == APPLICATION_CLOSED) and (
                    not keep_approved or decision.reason not in TIME_FILTERS
                ):
                    # Uma nova leitura pode mudar a modalidade, o nível ou o destino da candidatura.
                    self.db.execute("UPDATE jobs SET url=?, posting=?, decision=? WHERE id=?",
                                    (job.url, job.model_dump_json(), decision.model_dump_json(), job_id))
                    posting_written = True
            elif delivery == "filtered" or (not keep_approved and decision.eligible):
                approved_state = delivery if delivery in ("sent", "uncertain") else "pending"
                self.db.execute(
                    """UPDATE jobs SET url=?, posting=?, decision=?, delivery=?,
                       eligible_at=CASE WHEN ? THEN COALESCE(eligible_at, ?) ELSE NULL END WHERE id=?""",
                    (
                        job.url,
                        job.model_dump_json(),
                        decision.model_dump_json(),
                        approved_state if decision.eligible else "filtered",
                        decision.eligible,
                        stamp,
                        job_id,
                    ),
                )
                posting_written = True
            if not posting_written:
                persist_previous_full_description()
        return job_id

    def confirm_form_closures(self, links: set[str], settings: Settings, now: datetime, records=None) -> dict[int, bool]:
        if not links:
            return {}
        found = {}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute(
                """SELECT id,posting,decision FROM jobs WHERE EXISTS (
                     SELECT 1 FROM json_each(?) WHERE value IN (
                         json_extract(posting,'$.form_url'), json_extract(posting,'$.form_listed_url')))
                   AND coalesce(json_extract(posting,'$.form_status'),'listed') IN ('listed','open')""",
                (json.dumps(sorted(links)),),
            ).fetchall()
            for row in rows:
                job = JobPosting.model_validate_json(row["posting"])
                previous = Decision.model_validate_json(row["decision"])
                job.form_status, job.form_checked_at = "closed", now
                decision = evaluate_application(job, settings, records, now=now) if previous.eligible else previous
                self.db.execute("UPDATE jobs SET posting=?,decision=? WHERE id=?",
                                (job.model_dump_json(), decision.model_dump_json(), row["id"]))
                found[row["id"]] = decision.eligible
        return found

    def approved(self):
        return self.db.execute("SELECT * FROM jobs WHERE eligible_at IS NOT NULL ORDER BY eligible_at DESC, id DESC")

    def visible_approved(self, remote: bool = True, *, include_tracked: bool = False):
        for row in self.approved():
            if include_tracked and (row["status"] not in ("nova", "salva") or (row["progress"] or "{}").strip() != "{}"):
                yield row
                continue
            job = JobPosting.model_validate_json(row["posting"])
            if not Decision.model_validate_json(row["decision"]).eligible or application_rejection(job):
                continue
            if remote and (workplace(job.profile_details)[0] != "remote" or not available_from_brazil(job.profile_details)):
                continue
            yield row

    def panel_jobs(self, remote: bool = True):
        """Mantém o acompanhamento quando o anúncio muda ou encerra."""
        return self.visible_approved(remote, include_tracked=True)

    def finish_hunt(self, hours: int, listings: int, sources_ok: int, sources_total: int, errors: int, source_stats=(),
                    *, result_ids: set[int] | None = None):
        with self.db:
            self.db.execute("""INSERT INTO hunts(finished,hours,listings,sources_ok,sources_total,errors,source_stats,result_ids)
                               VALUES(?,?,?,?,?,?,?,?)""",
                            (datetime.now(timezone.utc).isoformat(), hours, listings, sources_ok, sources_total, errors,
                             json.dumps(source_stats, ensure_ascii=False), json.dumps(sorted(result_ids)) if result_ids is not None else None))

    def last_hunt(self):
        return self.db.execute("SELECT * FROM hunts ORDER BY id DESC LIMIT 1").fetchone()

    @staticmethod
    def hunt_complete(run) -> bool:
        return bool(run and run["sources_ok"] and run["sources_ok"] == run["sources_total"]
                    and not any(s.get("queries_failed") for s in json.loads(run["source_stats"])))

    def checkpoint(self, source: str) -> datetime | None:
        row = self.db.execute("SELECT completed_at FROM checkpoints WHERE source=?", (source,)).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def complete(self, source: str, now: datetime):
        with self.db:
            self.db.execute("""INSERT INTO checkpoints VALUES(?,?) ON CONFLICT(source)
                               DO UPDATE SET completed_at=max(completed_at,excluded.completed_at)""",
                            (source, now.astimezone(timezone.utc).isoformat()))

    def seen_urls(self, source: str) -> set[str]:
        return {r[0][4:] for r in self.db.execute(
            "SELECT alias FROM aliases WHERE source=? AND alias LIKE 'url:%'", (source,))}

    def pending(self, cutoff: datetime, *, result_ids: set[int] | None = None, form_cutoff: datetime | None = None):
        period, params = "eligible_at>=?", [cutoff.astimezone(timezone.utc).isoformat()]
        if result_ids is not None:
            period, params = "id IN (SELECT value FROM json_each(?))", [json.dumps(sorted(result_ids))]
        elif form_cutoff is not None and form_cutoff < cutoff:
            period = """(eligible_at>=? OR (eligible_at>=? AND json_extract(posting,'$.form_url') IS NOT NULL
                                            AND json_extract(posting,'$.form_status')='open'))"""
            params.append(form_cutoff.astimezone(timezone.utc).isoformat())
        return self.db.execute(f"""SELECT * FROM jobs WHERE delivery='pending' AND {period}
                                  AND status='nova'
                                  ORDER BY (json_extract(posting,'$.form_url') IS NOT NULL
                                            AND coalesce(json_extract(posting,'$.form_status'),'listed') IN ('open','listed')) DESC,
                                  json_extract(decision,'$.score') DESC, eligible_at DESC, id""",
                               params).fetchall()

    def forms_due(self, cutoff: datetime, checked_before: datetime, limit: int):
        return self.db.execute("""SELECT * FROM jobs WHERE status!='descartada'
                                  AND (eligible_at>=? OR (eligible_at IS NULL AND collected_at>=?
                                       AND json_extract(posting,'$.form_status')='listed'
                                       AND json_extract(posting,'$.form_checked_at') IS NOT NULL))
                                  AND json_extract(posting,'$.form_url') IS NOT NULL
                                  AND coalesce(json_extract(posting,'$.form_status'),'listed') IN ('open','listed')
                                  AND coalesce(julianday(json_extract(posting,'$.form_checked_at')),0) < julianday(?)
                                  ORDER BY julianday(json_extract(posting,'$.form_checked_at')), id LIMIT ?""",
                               (cutoff.isoformat(), cutoff.isoformat(), checked_before.isoformat(), limit)).fetchall()

    def claim(self, job_id: int) -> bool:
        # Se o processo cair após a requisição, a próxima rodada evita um segundo envio.
        with self.db:
            return self.db.execute("""UPDATE jobs SET delivery='uncertain' WHERE id=?
                                      AND delivery='pending' AND status='nova'""", (job_id,)).rowcount == 1

    def delivered(self, job_id: int):
        with self.db:
            self.db.execute("UPDATE jobs SET delivery='sent', notified_at=? WHERE id=?",
                            (datetime.now(timezone.utc).isoformat(), job_id))

    def retry(self, job_id: int) -> bool:
        with self.db:
            return self.db.execute("UPDATE jobs SET delivery='pending' WHERE id=? AND delivery='uncertain'",
                                   (job_id,)).rowcount == 1

    def set_status(self, job_id: int, status: Status) -> bool:
        return self.update_status(job_id, status) is not None

    def update_status(self, job_id: int, status: Status, changes: CandidacyProgress | None = None) -> CandidacyProgress | None:
        if status not in STATUS_LABELS:
            return None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT progress FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return None
            progress = CandidacyProgress.model_validate_json(row["progress"] or "{}")
            if changes is not None:
                progress = CandidacyProgress.model_validate(progress.model_dump() | changes.model_dump(exclude_unset=True))
            if status == "reprovada" and not progress.etapa_reprovacao:
                raise ValueError("Selecione a etapa da reprovação.")
            self.db.execute("UPDATE jobs SET status=?, progress=? WHERE id=?",
                            (status, progress.model_dump_json(exclude_none=True), job_id))
            return progress

    def latest(self):
        return self.db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 50").fetchall()
