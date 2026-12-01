import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest

from src.core.models import REJECTION_STAGES, CandidacyProgress, Decision, JobPosting
from src.storage.repository import Repository


def test_cross_source_delivery_and_application(tmp_path, job, now):
    path = tmp_path / "jobs.db"
    allowed = Decision(eligible=True, reason="perfil", score=8)
    repo = Repository(path)
    first = repo.record(job, allowed, now)
    second = job.model_copy(update={"source":"linkedin", "company":"ACAO digital", "title":"DESENVOLVEDOR MOBILE JUNIOR!",
                                     "url":"https://linkedin.com/jobs/view/11"})
    assert repo.record(second, allowed, now) == first
    assert len(repo.pending(now)) == 1
    assert repo.claim(first)
    assert not repo.claim(first)
    repo.delivered(first)
    repo.set_status(first,"entrevista")
    repo.db.close()
    repo = Repository(path)
    with closing(repo.db):
        renamed = second.model_copy(update={"title":"Novo título"})
        assert repo.record(renamed, allowed, now) == first
        row = repo.latest()[0]
        assert row["status"] == "entrevista" and row["notified_at"]
        assert not repo.pending(now)


def test_preview_preserves_database_and_checkpoints(tmp_path, job, now):
    path = tmp_path / "jobs.sqlite3"
    repo = Repository(path, preview=True)
    with closing(repo.db):
        repo.record(job, Decision(eligible=True,reason="ok"), now)
        repo.complete("nube",now)
    assert not path.exists()
    real = Repository(path)
    with closing(real.db):
        real.record(job, Decision(eligible=True,reason="ok"), now)
    preview = Repository(path, preview=True)
    with closing(preview.db):
        assert len(preview.pending(now)) == 1
        preview.claim(1)
        preview.complete("nube", now)
    real = Repository(path)
    with closing(real.db):
        assert len(real.pending(now)) == 1
        assert real.checkpoint("nube") is None


def test_unknown_companies_keep_distinct_jobs(tmp_path, job, now):
    repo = Repository(tmp_path/"test", preview=True)
    with closing(repo.db):
        for suffix in ("01","02"):
            repo.record(job.model_copy(update={"company":"","url":"https://example.com/"+suffix}),
                        Decision(eligible=True,reason="ok"),now)
        assert len(repo.pending(now)) == 2


def test_uncertain_requires_explicit_release(tmp_path, job, now):
    repo = Repository(tmp_path/"test")
    with closing(repo.db):
        key = repo.record(job,Decision(eligible=True,reason="ok"),now)
        assert repo.claim(key)
        repo.record(job,Decision(eligible=True,reason="ok"),now)
        assert not repo.pending(now)
        assert repo.retry(key) and len(repo.pending(now)) == 1


def test_repeated_titles_do_not_transfer_an_application_between_requisitions(tmp_path, job, now):
    decision = Decision(eligible=True, reason="perfil", score=7)
    def opening(source, url):
        return job.model_copy(update={"source": source, "url": url})
    with closing((repo := Repository(tmp_path / "requisicoes.db")).db):
        first = opening("gupy", "https://empresa.gupy.io/jobs/12")
        second = opening("gupy", "https://empresa.gupy.io/jobs/13")
        first_id = repo.record(first, decision, now)
        repo.set_status(first_id, "entrevista")
        second_id = repo.record(second, decision, now)
        copy = opening("linkedin", "https://linkedin.com/jobs/view/123")
        copy_id = repo.record(copy, decision, now)
        assert len({first_id, second_id, copy_id}) == 3
        assert repo.record(first, decision, now) == first_id
        assert repo.record(second, decision, now) == second_id
        assert repo.lookup(copy)[0]["status"] == repo.lookup(second)[0]["status"] == "nova"
        assert repo.lookup(first)[0]["status"] == "entrevista"
        later = opening("indeed", "https://br.indeed.com/viewjob?jk=5")
        later.published_at = now + timedelta(days=40)
        assert repo.record(later, decision, later.published_at) not in {first_id, second_id, copy_id}


def test_legacy_db_migration_adds_progress_normalizes_salva_and_merges_url_duplicates(tmp_path, job, now):
    path = tmp_path / "legacy_v0.db"
    decision = Decision(eligible=True, reason="perfil", score=8.0)
    first = job.model_copy(update={"full_description": ""})
    duplicate = job.model_copy(update={"full_description": "Descrição completa preservada na migração."})
    other = job.model_copy(update={"url": "https://empresa.test/jobs/999", "title": "Dev Backend Jr"})

    with closing(sqlite3.connect(path)) as raw:
        raw.executescript("""
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY,
                posting TEXT NOT NULL,
                decision TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'salva',
                collected_at TEXT NOT NULL,
                eligible_at TEXT,
                delivery TEXT NOT NULL DEFAULT 'filtered',
                notified_at TEXT
            );
            CREATE TABLE aliases (
                alias TEXT PRIMARY KEY,
                job_id INTEGER NOT NULL REFERENCES jobs(id),
                source TEXT NOT NULL
            );
            CREATE TABLE hunts (
                id INTEGER PRIMARY KEY, finished TEXT NOT NULL, hours INTEGER NOT NULL,
                listings INTEGER NOT NULL, sources_ok INTEGER NOT NULL, sources_total INTEGER NOT NULL, errors INTEGER NOT NULL
            );
        """)
        raw.execute(
            "INSERT INTO jobs(posting, decision, status, collected_at, eligible_at, delivery) VALUES(?,?,?,?,?,?)",
            (first.model_dump_json(), decision.model_dump_json(), "salva", now.isoformat(), now.isoformat(), "pending"),
        )
        raw.execute(
            "INSERT INTO jobs(posting, decision, status, collected_at, eligible_at, delivery) VALUES(?,?,?,?,?,?)",
            (duplicate.model_dump_json(), decision.model_dump_json(), "entrevista", now.isoformat(), now.isoformat(), "sent"),
        )
        raw.execute(
            "INSERT INTO jobs(posting, decision, status, collected_at, eligible_at, delivery) VALUES(?,?,?,?,?,?)",
            (other.model_dump_json(), decision.model_dump_json(), "salva", now.isoformat(), now.isoformat(), "pending"),
        )
        raw.commit()

    repo = Repository(path)
    with closing(repo.db):
        cols = {row["name"] for row in repo.db.execute("PRAGMA table_info(jobs)")}
        assert {"url", "progress"} <= cols
        rows = {row["url"]: row for row in repo.db.execute("SELECT * FROM jobs").fetchall()}
        assert len(rows) == 2
        merged = rows[first.url]
        assert merged["status"] == "entrevista"
        assert merged["delivery"] == "sent"
        assert merged["progress"] == "{}"
        assert JobPosting.model_validate_json(merged["posting"]).full_description == duplicate.full_description
        assert rows[other.url]["status"] == "nova"
        assert rows[other.url]["progress"] == "{}"

    # Reabrir banco já migrado (e também banco v3 sem coluna progress) deve ser idempotente.
    reopened = Repository(path)
    with closing(reopened.db):
        assert len(reopened.latest()) == 2

    v3_path = tmp_path / "legacy_v3.db"
    with closing(sqlite3.connect(v3_path)) as raw:
        raw.executescript("""
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY,
                url TEXT UNIQUE,
                posting TEXT NOT NULL,
                decision TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'nova',
                collected_at TEXT NOT NULL,
                eligible_at TEXT,
                delivery TEXT NOT NULL DEFAULT 'filtered',
                notified_at TEXT
            );
            PRAGMA user_version = 3;
        """)
        raw.execute(
            "INSERT INTO jobs(url, posting, decision, status, collected_at, eligible_at, delivery) VALUES(?,?,?,?,?,?,?)",
            (other.url, other.model_dump_json(), decision.model_dump_json(), "candidatado", now.isoformat(), now.isoformat(), "sent"),
        )
        raw.commit()

    v3_repo = Repository(v3_path)
    with closing(v3_repo.db):
        row = v3_repo.latest()[0]
        assert row["status"] == "candidatado"
        assert row["progress"] == "{}"


def test_full_candidacy_lifecycle_and_partial_updates(tmp_path, job, now):
    path = tmp_path / "lifecycle.db"
    repo = Repository(path)
    with closing(repo.db):
        job_id = repo.record(job, Decision(eligible=True, reason="ok", score=9.0), now)
        assert repo.update_status(job_id, "invalido") is None
        assert not repo.set_status(job_id, "invalido")
        assert repo.update_status(9999, "candidatado") is None

        p1 = repo.update_status(job_id, "candidatado")
        assert p1 == CandidacyProgress()

        p2 = repo.update_status(job_id, "entrevista", CandidacyProgress(entrevista_em=date(2026, 11, 26)))
        assert p2.entrevista_em == date(2026, 11, 26)
        assert p2.case_em is None

        p3 = repo.update_status(job_id, "case", CandidacyProgress(case_em=date(2026, 11, 28)))
        assert p3.entrevista_em == date(2026, 11, 26)
        assert p3.case_em == date(2026, 11, 28)

        p4 = repo.update_status(
            job_id,
            "segunda_entrevista",
            CandidacyProgress(segunda_entrevista_em=date(2026, 12, 1)),
        )
        assert p4.entrevista_em == date(2026, 11, 26)
        assert p4.case_em == date(2026, 11, 28)
        assert p4.segunda_entrevista_em == date(2026, 12, 1)

        p5 = repo.update_status(job_id, "contratado")
        assert p5 == p4

        # Passar None explicitamente limpa apenas o campo informado e preserva os demais.
        p6 = repo.update_status(job_id, "contratado", CandidacyProgress(case_em=None))
        assert p6.entrevista_em == date(2026, 11, 26)
        assert p6.case_em is None
        assert p6.segunda_entrevista_em == date(2026, 12, 1)

    reopened = Repository(path)
    with closing(reopened.db):
        row = reopened.latest()[0]
        assert row["status"] == "contratado"
        saved = CandidacyProgress.model_validate_json(row["progress"])
        assert saved.entrevista_em == date(2026, 11, 26)
        assert saved.case_em is None
        assert saved.segunda_entrevista_em == date(2026, 12, 1)


@pytest.mark.parametrize("stage", REJECTION_STAGES)
def test_rejection_stages_and_reason_validation(tmp_path, job, now, stage):
    repo = Repository(tmp_path / f"rej_{stage}.db")
    with closing(repo.db):
        job_id = repo.record(job, Decision(eligible=True, reason="ok", score=8.0), now)

        with pytest.raises(ValueError, match="etapa da reprovação"):
            repo.update_status(job_id, "reprovada")
        assert repo.latest()[0]["status"] == "nova"

        without_reason = repo.update_status(job_id, "reprovada", CandidacyProgress(etapa_reprovacao=stage))
        assert without_reason.etapa_reprovacao == stage
        assert without_reason.motivo_reprovacao is None

        with_reason = repo.update_status(
            job_id,
            "reprovada",
            CandidacyProgress(motivo_reprovacao="  Feedback técnico detalhado  "),
        )
        assert with_reason.etapa_reprovacao == stage
        assert with_reason.motivo_reprovacao == "Feedback técnico detalhado"

        # Motivo apenas com espaços é normalizado para None e limpa o campo salvo.
        cleared_reason = repo.update_status(
            job_id,
            "reprovada",
            CandidacyProgress(motivo_reprovacao="   \t\n  "),
        )
        assert cleared_reason.etapa_reprovacao == stage
        assert cleared_reason.motivo_reprovacao is None
        assert "motivo_reprovacao" not in json.loads(repo.latest()[0]["progress"])

        # Tentar limpar etapa_reprovacao mantendo status='reprovada' falha sem corromper o banco.
        with pytest.raises(ValueError, match="etapa da reprovação"):
            repo.update_status(job_id, "reprovada", CandidacyProgress(etapa_reprovacao=None))
        saved = CandidacyProgress.model_validate_json(repo.latest()[0]["progress"])
        assert saved.etapa_reprovacao == stage


def test_merge_candidacy_preserves_dates_and_consistent_rejection_on_duplicate_merge(tmp_path, job, now):
    repo = Repository(tmp_path / "merge_candidacy.db")
    decision = Decision(eligible=True, reason="ok", score=8.5)
    with closing(repo.db):
        # Caso 1: URL inicialmente sem empresa ganha empresa e une dois registros via record().
        anonymous_gupy = job.model_copy(update={"company": "", "source": "gupy", "url": "https://acao.gupy.io/jobs/1"})
        linkedin_dup = job.model_copy(update={"source": "linkedin", "url": "https://linkedin.com/jobs/view/501"})
        keep_id = repo.record(anonymous_gupy, decision, now)
        dup_id = repo.record(linkedin_dup, decision, now)
        assert keep_id != dup_id

        repo.update_status(keep_id, "entrevista", CandidacyProgress(entrevista_em=date(2026, 11, 20)))
        repo.update_status(
            dup_id,
            "reprovada",
            CandidacyProgress(
                case_em=date(2026, 11, 24),
                segunda_entrevista_em=date(2026, 11, 28),
                etapa_reprovacao="case",
                motivo_reprovacao="Teste técnico incompleto",
            ),
        )
        merged_id = repo.record(anonymous_gupy.model_copy(update={"company": job.company}), decision, now)
        assert merged_id == keep_id
        assert len(repo.latest()) == 1
        row = repo.latest()[0]
        assert row["status"] == "entrevista"
        progress = CandidacyProgress.model_validate_json(row["progress"])
        assert progress.entrevista_em == date(2026, 11, 20)
        assert progress.case_em == date(2026, 11, 24)
        assert progress.segunda_entrevista_em == date(2026, 11, 28)
        assert progress.etapa_reprovacao == "case"
        assert progress.motivo_reprovacao == "Teste técnico incompleto"

        # Caso 2: merge com duas reprovações em etapas diferentes não mistura motivo da etapa secundária.
        a_id = repo.record(job.model_copy(update={"url": "https://a.test/1", "title": "Dev A"}), decision, now)
        b_id = repo.record(job.model_copy(update={"url": "https://b.test/2", "title": "Dev B"}), decision, now)
        repo.update_status(a_id, "reprovada", CandidacyProgress(etapa_reprovacao="case"))
        repo.update_status(
            b_id,
            "reprovada",
            CandidacyProgress(etapa_reprovacao="entrevista", motivo_reprovacao="Motivo de outra etapa"),
        )
        with repo.db:
            repo._merge_candidacy(a_id, b_id)
        merged_a = repo.db.execute("SELECT status, progress FROM jobs WHERE id=?", (a_id,)).fetchone()
        prog_a = CandidacyProgress.model_validate_json(merged_a["progress"])
        assert merged_a["status"] == "reprovada"
        assert prog_a.etapa_reprovacao == "case"
        assert prog_a.motivo_reprovacao is None

        # Caso 3: keep em 'nova' com reprovação antiga e duplicado em 'reprovada' na mesma etapa prioriza motivo do duplicado.
        c_id = repo.record(job.model_copy(update={"url": "https://c.test/3", "title": "Dev C"}), decision, now)
        d_id = repo.record(job.model_copy(update={"url": "https://d.test/4", "title": "Dev D"}), decision, now)
        repo.update_status(c_id, "reprovada", CandidacyProgress(etapa_reprovacao="entrevista", motivo_reprovacao="Motivo velho"))
        repo.update_status(c_id, "nova")
        repo.update_status(d_id, "reprovada", CandidacyProgress(etapa_reprovacao="entrevista", motivo_reprovacao="Motivo novo"))
        with repo.db:
            repo._merge_candidacy(c_id, d_id)
        merged_c = repo.db.execute("SELECT status, progress FROM jobs WHERE id=?", (c_id,)).fetchone()
        prog_c = CandidacyProgress.model_validate_json(merged_c["progress"])
        assert merged_c["status"] == "reprovada"
        assert prog_c.etapa_reprovacao == "entrevista"
        assert prog_c.motivo_reprovacao == "Motivo novo"

        # Caso 4: duplicado legado 'salva' nunca contamina o status final.
        e_id = repo.record(job.model_copy(update={"url": "https://e.test/5", "title": "Dev E"}), decision, now)
        f_id = repo.record(job.model_copy(update={"url": "https://f.test/6", "title": "Dev F"}), decision, now)
        with repo.db:
            repo.db.execute("UPDATE jobs SET status='salva' WHERE id=?", (f_id,))
            repo._merge_candidacy(e_id, f_id)
        assert repo.db.execute("SELECT status FROM jobs WHERE id=?", (e_id,)).fetchone()["status"] == "nova"


def test_record_preserves_full_description_across_recollects_and_merges(tmp_path, job, now):
    repo = Repository(tmp_path / "full_desc.db")
    allowed = Decision(eligible=True, reason="ok", score=8.5)
    long_desc = (
        "Descrição completa da vaga de Desenvolvedor Mobile Júnior.\n"
        "Responsabilidades: desenvolver APIs em Python, manter testes automatizados e colaborar com o time.\n"
        "Requisitos: Python, Git, SQL e vontade de aprender."
    )
    with closing(repo.db):
        first_id = repo.record(job.model_copy(update={"full_description": long_desc}), allowed, now)

        # 1) Nova coleta da mesma URL com full_description vazio preserva o texto completo salvo.
        assert repo.record(job.model_copy(update={"full_description": ""}), allowed, now) == first_id
        saved = JobPosting.model_validate_json(repo.db.execute("SELECT posting FROM jobs WHERE id=?", (first_id,)).fetchone()[0])
        assert saved.full_description == long_desc

        # 2) Nova coleta da mesma URL com resumo mais curto preserva o texto completo mais longo.
        assert repo.record(job.model_copy(update={"full_description": "Resumo curto."}), allowed, now) == first_id
        saved = JobPosting.model_validate_json(repo.db.execute("SELECT posting FROM jobs WHERE id=?", (first_id,)).fetchone()[0])
        assert saved.full_description == long_desc

        # 3) Reclassificação/encerramento sem full_description ainda preserva a descrição completa.
        closed = Decision(eligible=False, reason="Candidaturas encerradas no anúncio")
        assert repo.record(job.model_copy(update={"full_description": ""}), closed, now) == first_id
        saved = JobPosting.model_validate_json(repo.db.execute("SELECT posting FROM jobs WHERE id=?", (first_id,)).fetchone()[0])
        assert saved.full_description == long_desc

        # 4) Nova coleta da mesma URL com texto ainda mais completo atualiza full_description.
        even_longer = long_desc + "\nBenefícios: vale alimentação, plano de saúde e trabalho 100% remoto."
        assert repo.record(job.model_copy(update={"full_description": even_longer}), allowed, now) == first_id
        saved = JobPosting.model_validate_json(repo.db.execute("SELECT posting FROM jobs WHERE id=?", (first_id,)).fetchone()[0])
        assert saved.full_description == even_longer

        # 5) Merge de duplicados preserva full_description do duplicado quando keep não possuía uma.
        gupy_empty = job.model_copy(
            update={
                "company": "",
                "source": "gupy",
                "title": "Dev Fullstack Jr",
                "url": "https://empresa2.gupy.io/jobs/77",
                "full_description": "",
            }
        )
        linkedin_full = gupy_empty.model_copy(
            update={
                "company": "Beta Tech",
                "source": "linkedin",
                "url": "https://linkedin.com/jobs/view/77",
                "full_description": "Texto completo obtido no LinkedIn com todos os detalhes da vaga.",
            }
        )
        keep_id = repo.record(gupy_empty, allowed, now)
        dup_id = repo.record(linkedin_full, allowed, now)
        assert keep_id != dup_id
        # Chegada com empresa no anúncio principal (keep) sem full_description absorve a do duplicado.
        merged_id = repo.record(gupy_empty.model_copy(update={"company": "Beta Tech"}), allowed, now)
        assert merged_id == keep_id
        merged_posting = JobPosting.model_validate_json(
            repo.db.execute("SELECT posting FROM jobs WHERE id=?", (keep_id,)).fetchone()[0]
        )
        assert merged_posting.full_description == linkedin_full.full_description

        # 6) Anúncio secundário (menor prioridade) com full_description preenche keep que não tinha descrição completa.
        portal_empty = job.model_copy(
            update={
                "company": "Gamma Dev",
                "source": "gupy",
                "title": "Dev Python Jr",
                "url": "https://gamma.gupy.io/jobs/88",
                "full_description": "",
            }
        )
        syndicated_full = portal_empty.model_copy(
            update={
                "source": "linkedin",
                "url": "https://linkedin.com/jobs/view/88",
                "full_description": "Descrição completa complementar vinda do LinkedIn.",
            }
        )
        portal_id = repo.record(portal_empty, allowed, now)
        assert repo.record(syndicated_full, allowed, now) == portal_id
        portal_saved = JobPosting.model_validate_json(
            repo.db.execute("SELECT posting FROM jobs WHERE id=?", (portal_id,)).fetchone()[0]
        )
        assert portal_saved.url == portal_empty.url
        assert portal_saved.full_description == syndicated_full.full_description


def test_panel_jobs_keeps_tracked_jobs_visible_after_reclassification_and_closure(tmp_path, job, settings, now):
    repo = Repository(tmp_path / "panel_visibility.db")
    allowed = Decision(eligible=True, reason="ok", score=8.5)
    with closing(repo.db):
        tracked_closed = job.model_copy(
            update={
                "url": "https://empresa.test/jobs/tracked-closed",
                "title": "Dev Jr Acompanhada Encerrada",
                "form_url": "https://forms.gle/closedtracked",
            }
        )
        tracked_reclassified = job.model_copy(
            update={
                "url": "https://empresa.test/jobs/tracked-hybrid",
                "title": "Dev Jr Acompanhada Híbrida",
            }
        )
        tracked_progress_only = job.model_copy(
            update={
                "url": "https://empresa.test/jobs/tracked-date-only",
                "title": "Dev Jr Com Data Salva",
            }
        )
        untracked_closed = job.model_copy(
            update={
                "url": "https://empresa.test/jobs/untracked-closed",
                "title": "Dev Jr Não Acompanhada",
            }
        )

        id_closed = repo.record(tracked_closed, allowed, now)
        id_hybrid = repo.record(tracked_reclassified, allowed, now)
        id_progress = repo.record(tracked_progress_only, allowed, now)
        id_untracked = repo.record(untracked_closed, allowed, now)

        repo.update_status(
            id_closed,
            "reprovada",
            CandidacyProgress(etapa_reprovacao="candidatado", motivo_reprovacao="Vaga pausada"),
        )
        repo.update_status(id_hybrid, "entrevista", CandidacyProgress(entrevista_em=date(2026, 11, 27)))
        repo.update_status(id_progress, "nova", CandidacyProgress(entrevista_em=date(2026, 11, 29)))

        # Encerra formulário, reclassifica para híbrido/inelegível e encerra vaga não acompanhada.
        repo.confirm_form_closures({"https://forms.gle/closedtracked"}, settings, now)
        repo.record(tracked_closed, Decision(eligible=False, reason="Candidaturas encerradas no anúncio"), now)
        repo.record(
            tracked_reclassified.model_copy(update={"workplace": "hybrid", "is_remote": False}),
            Decision(eligible=False, reason="A vaga exige ou prevê trabalho presencial"),
            now,
        )
        repo.record(tracked_progress_only, Decision(eligible=False, reason="Senioridade acima do perfil"), now)
        repo.record(untracked_closed, Decision(eligible=False, reason="Candidaturas encerradas no anúncio"), now)

        # visible_approved() padrão continua filtrando todas as vagas inelegíveis/não remotas.
        assert list(repo.visible_approved(remote=True)) == []

        # panel_jobs() mantém todas as vagas com acompanhamento (status != nova ou progress != {}), mas oculta a não acompanhada.
        panel_ids = {row["id"] for row in repo.panel_jobs(remote=True)}
        assert panel_ids == {id_closed, id_hybrid, id_progress}
        assert id_untracked not in panel_ids
