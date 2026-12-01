import asyncio
import json
import sys
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from io import StringIO

import httpx
import pytest
from rich.console import Console

import main
from src.collectors.base import BaseCollector
from src.core.hunt import hunt
from src.core.models import REJECTION_STAGES, CandidacyProgress, Decision
from src.storage.repository import Repository


def test_local_hunt_deduplicates_and_ignores_legacy_bot(monkeypatch, settings, job, tmp_path):
    class Board(BaseCollector):
        def queries(self):
            return ["termo"]

        async def fetch(self, query):
            if self.name == "github":
                raise RuntimeError("Fonte temporariamente indisponível")
            yield job.model_copy(update={"source":self.name, "published_at":datetime.now(timezone.utc),
                                         "url":"https://example.com/"+self.name})

    from src.core import hunt as module
    monkeypatch.setattr(module,"COLLECTORS",dict.fromkeys(["github","gupy","indeed"],Board))
    def unexpected_request(request):
        pytest.fail("Uma coleta local simulada tentou fazer um envio HTTP")
    client_type = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(unexpected_request), **kw))
    monkeypatch.setenv("TELEGRAM_TOKEN","teste")
    monkeypatch.setenv("TELEGRAM_CHAT_ID","123")
    settings.sources=["github","gupy","indeed"]
    settings.database=tmp_path/"jobs.db"
    console=Console(file=StringIO())
    def run(preview):
        repo=Repository(settings.database,preview=preview)
        with closing(repo.db):
            return asyncio.run(hunt(settings,repo,2,preview,True,console))

    assert run(True)==0 and not settings.database.exists()
    assert run(False)==0
    assert run(False)==0
    repo = Repository(settings.database)
    with closing(repo.db):
        assert len(list(repo.approved())) == 1
        assert repo.last_hunt()["sources_ok"] == 2 and repo.last_hunt()["errors"] == 1
    settings.sources=["github"]
    assert run(True)==1


def test_detail_can_recover_or_disqualify_a_summary_before_results_are_counted(monkeypatch, settings, job, tmp_path):
    from src.core import hunt as module
    settings.sources = ["vagascom"]
    settings.resume = tmp_path / "perfil.md"
    posted = datetime.now(timezone.utc)
    reads = []
    class Board(BaseCollector):
        def queries(self):
            return ["dev"]

        async def fetch(self, query):
            for code, summary in (("1", "Desenvolvimento de serviços."), ("2", "100% remoto com Python."),
                                  ("3", "100% remoto com Python."), ("3", "Inscrições encerradas.")):
                yield job.model_copy(update={"source": self.name, "company": "", "is_remote": False, "location": "",
                                             "url": "https://www.vagas.com.br/vagas/v" + code, "published_at": posted,
                                             "description": summary})

    async def detail(client, item):
        reads.append(item.url)
        if item.url.endswith("2"):
            return "Obrigatório: 4 anos de experiência em Python."
        return "Trabalho 100% remoto com Python."

    monkeypatch.setattr(module, "COLLECTORS", {"vagascom": Board})
    monkeypatch.setattr(module, "fetch_full_description", detail)
    with closing((repo := Repository(tmp_path / "anuncios.db")).db):
        assert asyncio.run(hunt(settings, repo, 24, False, True, Console(file=StringIO()), extend_forms=False)) == 0
        assert len(reads) == 3
        approved, = repo.visible_approved()
        assert approved["url"].endswith("v1")
        run = repo.last_hunt()
        assert json.loads(run["result_ids"]) == [approved["id"]]
        assert json.loads(run["source_stats"])[0]["approved"] == 1


def test_enrich_portal_description_handles_local_city_and_undated_form(monkeypatch, settings, job, tmp_path):
    from src.collectors.base import Context
    from src.core import hunt as module

    now = datetime.now(timezone.utc)
    calls = []

    async def fake_detail(client, item):
        calls.append(item.url)
        return "Descrição completa com Python e FastAPI."

    monkeypatch.setattr(module, "fetch_full_description", fake_detail)
    settings.remote = False
    settings.cities = ["Curitiba"]
    ctx = Context(settings, now, 24, None, set(), None)
    with closing((repo := Repository(tmp_path / "local.db")).db):
        local_job = job.model_copy(update={
            "source": "vagascom", "location": "", "is_remote": False, "workplace": "onsite",
            "url": "https://www.vagas.com.br/vagas/v10", "published_at": now, "description": "Atuação presencial.",
        })
        undated_form = job.model_copy(update={
            "source": "infojobs", "location": "Curitiba", "is_remote": False, "workplace": "onsite",
            "url": "https://www.infojobs.com.br/vaga-dev__20.aspx", "published_at": None, "precision": "unknown",
            "description": "Candidate-se via https://forms.gle/abc123",
        })
        pages = {}
        asyncio.run(module.enrich_portal_description(local_job, ctx, repo, pages, dry=False))
        asyncio.run(module.enrich_portal_description(undated_form, ctx, repo, pages, dry=False))
        assert calls == [local_job.url, undated_form.url]
        assert "FastAPI" in local_job.full_description and "FastAPI" in undated_form.full_description


def test_saved_unverified_forms_can_recover_within_selected_period(monkeypatch, settings, job, tmp_path):
    from src.collectors.google_forms import FormInspection
    from src.core import hunt as module
    from src.core.models import FormDetails

    class Board(BaseCollector):
        def queries(self):
            return ["dev"]

        async def fetch(self, query):
            for item in ():
                yield item

    async def opened(client, url, roles):
        return FormInspection(url, "open", FormDetails(title=job.title, description="100% remoto com Python."), job_opening=True)

    monkeypatch.setattr(module, "COLLECTORS", {"web": Board})
    monkeypatch.setattr(module, "read_form", opened)
    settings.sources = ["web"]
    settings.resume = tmp_path / "perfil.md"
    now = datetime.now(timezone.utc)
    seen = now - timedelta(hours=16)
    with closing((repo := Repository(tmp_path / "rechecagem.db")).db):
        ids = []
        for hours in (20, 72):
            link = f"https://forms.gle/form{hours}"
            item = job.model_copy(update={"company": "", "source": "web", "url": link, "form_url": link, "form_checked_at": seen,
                                          "published_at": now - timedelta(hours=hours)})
            ids.append(repo.record(item, Decision(eligible=False, reason="Formulário indisponível"), seen))
        assert asyncio.run(hunt(settings, repo, 24, False, True, Console(file=StringIO()), extend_forms=False)) == 0
        assert json.loads(repo.last_hunt()["result_ids"]) == ids[:1]
        assert [r["id"] for r in repo.visible_approved()] == ids[:1]


def test_remote_hunt_filters_before_ai_and_keeps_jobs_when_quota_ends(monkeypatch, settings, job, tmp_path):
    from src.core import hunt as module

    class Board(BaseCollector):
        def queries(self):
            return ["dev"]

        async def fetch(self, query):
            for index, title in enumerate(["Desenvolvedor Sênior", "Desenvolvedor Mobile Júnior", "Desenvolvedor Web Júnior"]):
                yield job.model_copy(update={"title": title, "url": f"https://example.test/{index}",
                                             "description": "Requisitos obrigatórios para desenvolver APIs com Python, Git e SQL.",
                                             "published_at": datetime.now(timezone.utc)})

    calls = []

    def respond(request):
        assert request.url.path == "/v1beta/decisions"
        body = json.loads(request.content)
        calls.append(json.loads(body["input"])["titulo"])
        answers = {"fit": {"type": "score", "score": 3.2}, "risk": {"type": "choice", "choice": "nenhum"},
                   "level": {"type": "choice", "choice": "junior"}}
        return httpx.Response(200, json={"answers": answers, "usage": {"total_tokens": 600}})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(module, "COLLECTORS", {"gupy": Board})
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    monkeypatch.setenv("AI_MODEL", "gemini-decision-1")
    monkeypatch.setenv("GEMINI_API_KEY", "teste")
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    settings.sources = ["gupy"]
    settings.resume = tmp_path / "perfil.md"
    settings.resume.write_text("Experiência com Python, Git e SQL.", encoding="utf-8")
    settings.ai_budget.requests_per_24h = 1
    path = tmp_path / "vagas.sqlite"

    def run(preview):
        repo = Repository(path, preview=preview)
        with closing(repo.db):
            assert asyncio.run(hunt(settings, repo, 2, preview, False, Console(file=StringIO()))) == 0
            return [json.loads(row["decision"]) for row in repo.latest() if row["delivery"] == "pending"]

    assert len(run(True)) == 2 and not calls and not path.exists()
    assert len(run(False)) == 2
    assert len(run(True)) == 2
    results = run(False)
    assert calls == ["Desenvolvedor Mobile Júnior"]
    assert sum(d["analysis"] is not None for d in results) == 1
    assert sum(d["ai_unavailable"] for d in results) == 1


@pytest.mark.parametrize(("hours", "extend", "approved"), [(24, False, 1), (168, False, 2), (24, True, 2)])
def test_user_window_applies_to_form_queries_checks_and_results(hours, extend, approved, monkeypatch, settings, job, tmp_path):
    from src.collectors.google_forms import FormInspection
    from src.core import hunt as runner

    calls = []
    class Board(BaseCollector):
        def queries(self):
            return ["forms"]

        async def fetch(self, query):
            assert self.ctx.form_hours == (settings.forms_lookback_days * 24 if extend else hours)
            for age in (1, 120):
                yield job.model_copy(update={"title": f"Dev Jr {age}h", "url": f"https://empresa.test/{age}",
                                             "published_at": self.ctx.now - timedelta(hours=age),
                                             "form_url": f"https://forms.gle/F{age}"})

    async def read(client, url, roles):
        calls.append(url)
        return FormInspection(url, "open")

    settings.sources = ["gupy"]
    monkeypatch.setattr(runner, "COLLECTORS", {"gupy": Board})
    monkeypatch.setattr(runner, "read_form", read)
    with closing((repo := Repository(tmp_path / "periodo.db")).db):
        assert asyncio.run(hunt(settings, repo, hours, False, True, Console(file=StringIO()), extend_forms=extend)) == 0
        assert len(list(repo.visible_approved())) == len(calls) == approved
        assert repo.last_hunt()["hours"] == hours


def test_cli_status_updates_dates_clears_fields_handles_rejections_and_validation_errors(
    tmp_path, monkeypatch, settings, job, now
):
    settings.database = tmp_path / "cli_status.db"
    settings.resume = tmp_path / "curriculo.md"
    settings.resume.write_text("Experiência com Python, Git e SQL.", encoding="utf-8")
    monkeypatch.setattr(main.Settings, "read", lambda _: settings)

    with closing((repo := Repository.for_settings(settings)).db):
        job_id = repo.record(job, Decision(eligible=True, reason="ok", score=8.5), now)

    def run_cli(*argv: str) -> tuple[int, str]:
        buf = StringIO()
        monkeypatch.setattr(main, "Console", lambda **kw: Console(file=buf, width=200, **kw))
        monkeypatch.setattr(sys, "argv", ["main.py", *argv])
        code = main.main()
        return code, buf.getvalue()

    # 1) Ciclo com datas acumuladas via atualizações parciais.
    code, out = run_cli("--status", str(job_id), "entrevista", "--entrevista-em", "2026-11-26")
    assert code == 0 and "Registro atualizado." in out
    code, _ = run_cli("--status", str(job_id), "case", "--case-em", "2026-11-28")
    assert code == 0
    code, _ = run_cli("--status", str(job_id), "segunda_entrevista", "--segunda-entrevista-em", "2026-12-01")
    assert code == 0

    with closing((repo := Repository(settings.database)).db):
        row = repo.latest()[0]
        assert row["status"] == "segunda_entrevista"
        saved = CandidacyProgress.model_validate_json(row["progress"])
        assert saved.entrevista_em == date(2026, 11, 26)
        assert saved.case_em == date(2026, 11, 28)
        assert saved.segunda_entrevista_em == date(2026, 12, 1)

    # 2) Limpar data com string vazia preserva as demais datas.
    code, _ = run_cli("--status", str(job_id), "segunda_entrevista", "--entrevista-em", "")
    assert code == 0
    with closing((repo := Repository(settings.database)).db):
        saved = CandidacyProgress.model_validate_json(repo.latest()[0]["progress"])
        assert saved.entrevista_em is None
        assert saved.case_em == date(2026, 11, 28)
        assert saved.segunda_entrevista_em == date(2026, 12, 1)

    # 3) Erro limpo (exit code 1, sem traceback) quando status='reprovada' não informa etapa.
    code, out = run_cli("--status", str(job_id), "reprovada")
    assert code == 1 and "Selecione a etapa da reprovação." in out

    # 4) Erro limpo quando a data é inválida.
    code, out = run_cli("--status", str(job_id), "entrevista", "--entrevista-em", "26/11/2026")
    assert code == 1 and "Falha:" in out
    code, out = run_cli("--status", str(job_id), "entrevista", "--entrevista-em", "2026-02-30")
    assert code == 1 and "Falha:" in out

    # 5) Reprovação válida em todas as etapas de REJECTION_STAGES (incluindo 'candidatado') e limpeza de motivo com "".
    for stage in REJECTION_STAGES:
        code, _ = run_cli(
            "--status", str(job_id), "reprovada",
            "--etapa-reprovacao", stage,
            "--motivo-reprovacao", f"Feedback na etapa {stage}",
        )
        assert code == 0
        with closing((repo := Repository(settings.database)).db):
            saved = CandidacyProgress.model_validate_json(repo.latest()[0]["progress"])
            assert saved.etapa_reprovacao == stage
            assert saved.motivo_reprovacao == f"Feedback na etapa {stage}"

    code, _ = run_cli("--status", str(job_id), "reprovada", "--motivo-reprovacao", "")
    assert code == 0
    with closing((repo := Repository(settings.database)).db):
        saved = CandidacyProgress.model_validate_json(repo.latest()[0]["progress"])
        assert saved.etapa_reprovacao == REJECTION_STAGES[-1]
        assert saved.motivo_reprovacao is None

    # 6) ID inexistente retorna 1; etapa fora de REJECTION_STAGES falha no parser com código não-zero.
    code, out = run_cli("--status", "99999", "candidatado")
    assert code == 1 and "Nenhum registro" in out

    monkeypatch.setattr(sys, "argv", ["main.py", "--status", str(job_id), "reprovada", "--etapa-reprovacao", "invalida"])
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code != 0


def test_cli_list_includes_tracked_jobs_after_closure_and_formats_progress(tmp_path, monkeypatch, settings, job, now):
    settings.database = tmp_path / "cli_list.db"
    settings.resume = tmp_path / "curriculo.md"
    settings.resume.write_text("Experiência com Python, Git e SQL.", encoding="utf-8")
    monkeypatch.setattr(main.Settings, "read", lambda _: settings)

    allowed = Decision(eligible=True, reason="ok", score=8.5)
    with closing((repo := Repository.for_settings(settings)).db):
        j_interview = job.model_copy(update={"url": "https://empresa.test/jobs/1", "title": "Dev Mobile Entrevista"})
        j_rejected = job.model_copy(update={"url": "https://empresa.test/jobs/2", "title": "Dev Backend Reprovada"})
        j_discarded = job.model_copy(update={"url": "https://empresa.test/jobs/3", "title": "Dev Front Descartada"})
        j_untracked = job.model_copy(update={"url": "https://empresa.test/jobs/4", "title": "Dev Encerrada Sem Acompanhamento"})

        id_interview = repo.record(j_interview, allowed, now)
        id_rejected = repo.record(j_rejected, allowed, now)
        id_discarded = repo.record(j_discarded, allowed, now)
        repo.record(j_untracked, allowed, now)

        repo.update_status(
            id_interview,
            "segunda_entrevista",
            CandidacyProgress(
                entrevista_em=date(2026, 11, 26),
                case_em=date(2026, 11, 28),
                segunda_entrevista_em=date(2026, 12, 1),
            ),
        )
        repo.update_status(
            id_rejected,
            "reprovada",
            CandidacyProgress(etapa_reprovacao="candidatado", motivo_reprovacao="Vaga congelada [interno]"),
        )
        repo.update_status(id_discarded, "descartada")

        # Reclassifica/encerra todas para garantir que --list usa panel_jobs() e mantém apenas as acompanhadas.
        closed = Decision(eligible=False, reason="Candidaturas encerradas no anúncio")
        repo.record(j_interview.model_copy(update={"workplace": "hybrid", "is_remote": False}), closed, now)
        repo.record(j_rejected, closed, now)
        repo.record(j_discarded, closed, now)
        repo.record(j_untracked, closed, now)

    buf = StringIO()
    monkeypatch.setattr(main, "Console", lambda **kw: Console(file=buf, width=220, **kw))
    monkeypatch.setattr(sys, "argv", ["main.py", "--list"])
    assert main.main() == 0
    output = buf.getvalue()

    assert "Dev Mobile Entrevista" in output
    assert "Segunda entrevista" in output
    assert "Entrevista: 26/11/2026" in output
    assert "Case: 28/11/2026" in output
    assert "Segunda entrevista: 01/12/2026" in output

    assert "Dev Backend Reprovada" in output
    assert "Reprovada (Candidatura enviada)" in output
    assert "Motivo: Vaga congelada [interno]" in output

    assert "Dev Front Descartada" in output
    assert "Descartada" in output

    assert "Dev Encerrada Sem Acompanhamento" not in output
