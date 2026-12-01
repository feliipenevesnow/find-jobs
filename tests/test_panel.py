import asyncio
import json
import shutil
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import StringIO

import pytest
from bs4 import BeautifulSoup
from rich.console import Console

import main
from src.core import hunt as runner
from src.core.models import CandidacyProgress, Decision, REJECTION_STAGES, STATUS_LABELS
from src.panel import TRACK_STAGES, write_panel
from src.storage.repository import Repository
from src.collectors.base import BaseCollector


def test_saved_deadline_expires_without_a_new_hunt_and_keeps_tracking(tmp_path, job):
    now = datetime.now(timezone.utc)
    expiry = now - timedelta(seconds=1)
    ended = job.model_copy(update={"expires_at": expiry})
    with closing((repo := Repository(tmp_path / "prazos.db")).db):
        key = repo.record(ended, Decision(eligible=True, score=8, reason="aberta na coleta"), now - timedelta(days=1))
        assert not list(repo.visible_approved())
        assert not list(repo.panel_jobs())
        repo.set_status(key, "entrevista")
        html = write_panel(repo, tmp_path).read_text(encoding="utf-8")
        card = BeautifulSoup(html, "html.parser").select_one(".job")
        assert card["data-status"] == "entrevista" and card["data-closed"] == "1"
        assert int(card["data-application-deadline"]) == int(expiry.timestamp())
        assert not card.select_one(".application-state").has_attr("hidden")
        assert ".application-state{" in html


def test_history_survives_age_filter_and_escapes_titles(tmp_path, job, settings, monkeypatch):
    now = datetime.now(timezone.utc)
    risky = job.model_copy(update={"title": "Desenvolvedor Jr <img src=x>", "published_at": now - timedelta(days=4)})
    repo = Repository(tmp_path / "vagas.db")
    class OlderBoard(BaseCollector):
        def queries(self):
            return ["dev"]
        async def fetch(self, query):
            yield risky

    monkeypatch.setattr(runner, "COLLECTORS", {"gupy": OlderBoard})
    settings.sources = ["gupy"]
    with closing(repo.db):
        approved = repo.record(risky, Decision(eligible=True, reason="perfil", score=8.5), now - timedelta(days=4))
        repo.claim(approved)
        repo.delivered(approved)  # Histórico de versões com notificações.
        repo.set_status(approved, "entrevista")
        repo.record(job.model_copy(update={"title": "Estágio comercial", "url": "https://example.test/outra"}),
                    Decision(eligible=False, reason="cargo"), now)
        assert asyncio.run(runner.hunt(settings, repo, 26, False, True, Console(file=StringIO()))) == 0
        panel = write_panel(repo, tmp_path)
    page = BeautifulSoup(panel.read_text(encoding="utf-8"), "html.parser")
    assert len(page.select(".job")) == 1
    assert page.select_one("h2").get_text() == risky.title and not page.select_one("img")
    assert page.select_one("a.open")["href"] == risky.url and "Entrevista" in page.select_one(".meta").text
    assert "1 de 1" in page.select_one(".summary").text


@pytest.mark.parametrize("first_ok, expected", [(True, 1), (False, 2)])
def test_daily_entry_point_reuses_success_and_retries_outage(tmp_path, monkeypatch, settings, first_ok, expected):
    settings.database = tmp_path / "vagas.db"
    monkeypatch.setattr(main.Settings, "read", lambda _: settings)
    calls = []
    async def collect(settings, repo, hours, dry, skip_ai, console, *, extend_forms):
        assert extend_forms
        ok = first_ok or bool(calls)
        calls.append(hours)
        repo.finish_hunt(hours, 0, int(ok), 1, int(not ok))
        return int(not ok)
    monkeypatch.setattr(main, "hunt", collect)
    monkeypatch.setattr(sys, "argv", ["main.py", "--diaria"])
    assert main.main() == int(not first_ok)
    assert main.main() == 0
    panel = settings.database.parent / "painel.html"
    assert len(calls) == expected and panel.is_file()
    assert "Nenhuma oportunidade passou" in panel.read_text(encoding="utf-8")


def test_chosen_period_starts_new_hunt_even_after_daily_success(tmp_path, monkeypatch, settings):
    settings.database = tmp_path / "vagas.db"
    monkeypatch.setattr(main.Settings, "read", lambda _: settings)
    calls = []

    async def collect(settings, repo, hours, dry, skip_ai, console, *, extend_forms):
        calls.append((hours, extend_forms, dry))
        if not dry:
            repo.finish_hunt(hours, 0, 1, 1, 0)
        return 0

    monkeypatch.setattr(main, "hunt", collect)
    entries = iter(["", "0", "721", "sete", "168"])
    monkeypatch.setattr("builtins.input", lambda _: next(entries))
    monkeypatch.setattr(sys, "argv", ["main.py", "--diaria", "--escolher-periodo"])
    assert main.main() == main.main() == 0
    monkeypatch.setattr(sys, "argv", ["main.py", "--dry-run", "--hours", "1"])
    assert main.main() == 0
    assert calls == [(settings.hours, True, False), (168, False, False), (1, False, True)]


def test_last_hunt_view_preserves_history_and_empty_manual_results(tmp_path, job, now):
    with closing((repo := Repository(tmp_path / "vagas.db")).db):
        decision = Decision(eligible=True, score=8, reason="ok")
        earlier = repo.record(job, decision, now - timedelta(days=7))
        other = job.model_copy(update={"url": "https://employer.test/1", "title": "Outra vaga de Dev Jr"})
        repo.record(other, decision, now)
        repo.finish_hunt(24, 1, 1, 1, 0, result_ids={earlier})
        page = BeautifulSoup(write_panel(repo, tmp_path).read_text(encoding="utf-8"), "html.parser")
        assert page.select_one("#period option[selected]").text == "Última busca (24 h)"
        assert page.select_one('[data-last-hunt="1"] h2').text == job.title
        assert len(page.select(".job")) == 2
        assert [r["id"] for r in repo.pending(now, result_ids={earlier})] == [earlier]
        repo.finish_hunt(1, 0, 1, 1, 0, result_ids=set())
        page = BeautifulSoup(write_panel(repo, tmp_path).read_text(encoding="utf-8"), "html.parser")
        assert page.select_one("#period option[selected]").text == "Última busca (1 h)"
        assert len(page.select('.job[data-last-hunt="0"]')) == 2


def test_card_disclosures_side_by_side_description_escaping_and_fallback(tmp_path, job, now):
    with closing((repo := Repository(tmp_path / "vagas.db")).db):
        decision = Decision(eligible=True, score=8.2, reason="ok", skills=["Python"])
        rich = job.model_copy(update={
            "url": "https://empresa.test/jobs/full",
            "title": "Dev Python Jr",
            "description": "Resumo curto",
            "full_description": "Linha 1 com <script>alert(1)</script> & <b>Python</b>\r\n\r\nParágrafo 2: FastAPI.",
        })
        ws_full = job.model_copy(update={
            "url": "https://empresa.test/jobs/ws",
            "title": "Dev API Jr",
            "description": "Descrição de fallback da vaga.",
            "full_description": "   \n\t  ",
        })
        empty_desc = job.model_copy(update={
            "url": "https://empresa.test/jobs/empty",
            "title": "Dev Sem Descricao",
            "description": "",
            "full_description": "",
        })
        for item in (rich, ws_full, empty_desc):
            repo.record(item, decision, now)
        page = BeautifulSoup(write_panel(repo, tmp_path).read_text(encoding="utf-8"), "html.parser")

    by_url = {card["data-url"]: card for card in page.select(".job")}
    assert len(by_url) == 3

    rich_card = by_url[rich.url]
    summaries = [s.get_text() for s in rich_card.select(".card-disclosures details > summary")]
    assert summaries == ["Ver avaliação", "Ler descrição"]
    desc_el = rich_card.select_one(".card-disclosures .job-description")
    assert desc_el.get_text() == "Linha 1 com <script>alert(1)</script> & <b>Python</b>\n\nParágrafo 2: FastAPI."
    assert not desc_el.select("script, b")
    assert "job-description-empty" not in desc_el.get("class", [])

    ws_card = by_url[ws_full.url]
    ws_desc = ws_card.select_one(".job-description")
    assert ws_desc.get_text() == "Descrição de fallback da vaga."
    assert "job-description-empty" not in ws_desc.get("class", [])

    empty_card = by_url[empty_desc.url]
    empty_desc_el = empty_card.select_one(".job-description")
    assert "Descrição indisponível nesta fonte" in empty_desc_el.get_text()
    assert "job-description-empty" in empty_desc_el.get("class", [])


def test_process_timeline_status_track_and_rejection_rendering(tmp_path, job, now):
    assert TRACK_STAGES == ("nova", "candidatado", "entrevista", "case", "segunda_entrevista", "contratado")
    with closing((repo := Repository(tmp_path / "vagas.db")).db):
        decision = Decision(eligible=True, score=8.0, reason="ok")
        urls = {}
        for key in ("nova", "segunda", "reprov_case", "reprov_cand", "contratado", "descartada"):
            item = job.model_copy(update={"url": f"https://empresa.test/jobs/{key}", "title": f"Vaga {key}"})
            urls[key] = (item.url, repo.record(item, decision, now))

        repo.update_status(urls["segunda"][1], "segunda_entrevista", CandidacyProgress(
            entrevista_em="2026-11-26", case_em="2026-11-28", segunda_entrevista_em="2026-12-01",
        ))
        repo.update_status(urls["reprov_case"][1], "reprovada", CandidacyProgress(
            entrevista_em="2026-11-20", case_em="2026-11-23",
            etapa_reprovacao="case", motivo_reprovacao="Faltou cobertura de testes <script>x</script>",
        ))
        repo.update_status(urls["reprov_cand"][1], "reprovada", CandidacyProgress(
            etapa_reprovacao="candidatado",
        ))
        repo.update_status(urls["contratado"][1], "contratado")
        repo.update_status(urls["descartada"][1], "descartada")

        page = BeautifulSoup(write_panel(repo, tmp_path).read_text(encoding="utf-8"), "html.parser")

    by_url = {card["data-url"]: card for card in page.select(".job")}

    def track_info(card):
        track = card.select_one(".status-track")
        spans = track.select("span[data-stage]")
        return (
            track["aria-label"],
            [s["data-stage"] for s in spans],
            [s["data-stage"] for s in spans if s.has_attr("data-filled")],
            [s["data-stage"] for s in spans if s.has_attr("data-failed")],
        )

    label, stages, filled, failed = track_info(by_url[urls["nova"][0]])
    assert label == "Etapa: Nova"
    assert stages == list(TRACK_STAGES)
    assert filled == ["nova"] and failed == []
    assert by_url[urls["nova"][0]].select_one(".process-preview").has_attr("hidden")

    label, stages, filled, failed = track_info(by_url[urls["segunda"][0]])
    assert label == "Etapa: Segunda entrevista"
    assert filled == ["nova", "candidatado", "entrevista", "case", "segunda_entrevista"] and failed == []
    preview = by_url[urls["segunda"][0]].select_one(".process-preview")
    assert not preview.has_attr("hidden")
    times = [(t["datetime"], t.get_text()) for t in preview.select("time")]
    assert times == [("2026-11-26", "26/11/2026"), ("2026-11-28", "28/11/2026"), ("2026-12-01", "01/12/2026")]

    label, stages, filled, failed = track_info(by_url[urls["reprov_case"][0]])
    assert label == "Reprovação na etapa Case"
    assert filled == ["nova", "candidatado", "entrevista", "case"] and failed == ["case"]
    preview = by_url[urls["reprov_case"][0]].select_one(".process-preview")
    assert not preview.has_attr("hidden")
    assert "Reprovação Case" in preview.select_one(".rejection-stage").get_text()
    reason_el = preview.select_one(".rejection-reason")
    assert "Faltou cobertura de testes <script>x</script>" in reason_el.get_text()
    assert not reason_el.select("script")

    label, stages, filled, failed = track_info(by_url[urls["reprov_cand"][0]])
    assert label == "Reprovação na etapa Candidatura enviada"
    assert filled == ["nova", "candidatado"] and failed == ["candidatado"]

    label, stages, filled, failed = track_info(by_url[urls["contratado"][0]])
    assert label == "Etapa: Contratado"
    assert filled == list(TRACK_STAGES) and failed == []

    label, stages, filled, failed = track_info(by_url[urls["descartada"][0]])
    assert label == "Etapa: Descartada"
    assert filled == [] and failed == []


def test_discarded_jobs_ordered_last_and_pagination_and_filter_controls(tmp_path, job, now):
    with closing((repo := Repository(tmp_path / "vagas.db")).db):
        discarded_form = job.model_copy(update={
            "url": "https://empresa.test/jobs/disc-form",
            "title": "Descartada com Forms e Nota Alta",
            "form_url": "https://forms.gle/highScore",
            "form_status": "open",
            "form_checked_at": now,
        })
        active_plain = job.model_copy(update={
            "url": "https://empresa.test/jobs/active-plain",
            "title": "Ativa Comum",
        })
        active_form = job.model_copy(update={
            "url": "https://empresa.test/jobs/active-form",
            "title": "Ativa com Forms",
            "form_url": "https://forms.gle/activeForm",
            "form_status": "open",
        })
        disc_id = repo.record(discarded_form, Decision(eligible=True, score=9.9, reason="ok"), now)
        repo.set_status(disc_id, "descartada")
        repo.record(active_plain, Decision(eligible=True, score=6.0, reason="ok"), now - timedelta(hours=2))
        repo.record(active_form, Decision(eligible=True, score=7.5, reason="ok"), now - timedelta(hours=1))
        page = BeautifulSoup(write_panel(repo, tmp_path).read_text(encoding="utf-8"), "html.parser")

    ordered_urls = [card["data-url"] for card in page.select("#grid .job")]
    assert ordered_urls == [active_form.url, active_plain.url, discarded_form.url]

    page_size_options = [(o["value"], o.get_text()) for o in page.select("#page-size option")]
    assert page_size_options == [("20", "20"), ("50", "50"), ("100", "100"), ("all", "Mostrar tudo")]
    assert page.select_one("#page-size option[selected]")["value"] == "20"

    status_options = [(o["value"], o.get_text()) for o in page.select("#status-filter option")]
    assert status_options[:2] == [("todas", "Todas"), ("ativas", "Ativas (sem descartadas)")]
    assert page.select_one("#status-filter option[selected]")["value"] == "todas"
    assert status_options[2:] == list(STATUS_LABELS.items())


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js não disponível")
def test_panel_js_pagination_sorting_period_filter_and_search_exclusion(tmp_path, job):
    now = datetime.now(timezone.utc)
    with closing((repo := Repository(tmp_path / "vagas.db")).db):
        for idx in range(23):
            item = job.model_copy(update={
                "url": f"https://empresa.test/jobs/active-{idx:02d}",
                "title": f"Dev Backend {idx:02d}",
                "description": f"Vaga ativa número {idx:02d}.",
            })
            repo.record(item, Decision(eligible=True, score=round(5.0 + (idx % 10) * 0.4, 1), reason="ok"),
                        now - timedelta(hours=idx % 6))
        recent_disc = job.model_copy(update={
            "url": "https://empresa.test/jobs/disc-recent",
            "title": "Descartada Recente Nota Maxima",
            "form_url": "https://forms.gle/recentDisc",
            "form_status": "open",
            "form_checked_at": now,
        })
        old_disc = job.model_copy(update={
            "url": "https://empresa.test/jobs/disc-old",
            "title": "Descartada Antiga",
        })
        d1 = repo.record(recent_disc, Decision(eligible=True, score=10.0, reason="ok"), now)
        d2 = repo.record(old_disc, Decision(eligible=True, score=9.5, reason="ok"), now - timedelta(days=20))
        repo.set_status(d1, "descartada")
        repo.set_status(d2, "descartada")
        html = write_panel(repo, tmp_path).read_text(encoding="utf-8")

    page = BeautifulSoup(html, "html.parser")
    script = page.select_one("script").string
    cards_data = [
        {
            "url": c["data-url"],
            "status": c["data-status"],
            "time": c["data-time"],
            "score": c["data-score"],
            "form": c["data-form"],
            "formUntil": c["data-form-until"],
            "formDeadline": c["data-form-deadline"],
            "applicationDeadline": c["data-application-deadline"],
            "lastHunt": c["data-last-hunt"],
            "text": c.get_text(" "),
        }
        for c in page.select("#grid .job")
    ]

    harness = r"""
const _cardsData = __CARDS__;
function makeClassList(initial = []) {
  const set = new Set(initial);
  return { contains: c => set.has(c), add: c => set.add(c), remove: c => set.delete(c) };
}
const _dom = (() => {
  function makeEl(id, value = '') {
    const listeners = {};
    return {
      id, value, hidden: false, disabled: false, textContent: '',
      addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
      dispatch(ev) { for (const fn of (listeners[ev] || [])) fn(); },
      scrollIntoView() {},
    };
  }
  function makeCard(data) {
    const mainChild = { classList: makeClassList(['body']), textContent: data.text };
    return {
      dataset: {
        url: data.url, status: data.status, time: data.time, score: data.score,
        form: data.form, formUntil: data.formUntil, formDeadline: data.formDeadline,
        applicationDeadline: data.applicationDeadline, lastHunt: data.lastHunt,
      },
      hidden: false,
      children: [mainChild],
      querySelector: () => null,
      querySelectorAll: () => [],
      get textContent() { return this.children.map(c => c.textContent).join(' '); },
    };
  }
  const grid = {
    children: _cardsData.map(makeCard),
    append(...items) {
      for (const item of items) {
        const idx = this.children.indexOf(item);
        if (idx >= 0) this.children.splice(idx, 1);
        this.children.push(item);
      }
    },
  };
  return {
    '#search': makeEl('search', ''),
    '#period': makeEl('period', '0'),
    '#form-filter': makeEl('form-filter', 'all'),
    '#sort': makeEl('sort', 'priority'),
    '#status-filter': makeEl('status-filter', 'todas'),
    '#min-score-filter': makeEl('min-score-filter', '0'),
    '#page-size': makeEl('page-size', '20'),
    '#grid': grid,
    '#empty': makeEl('empty', 'Vazio'),
    '.pagination': makeEl('pagination', ''),
    '#count': makeEl('count', ''),
    '#page-label': makeEl('page-label', ''),
    '#previous-page': makeEl('previous-page', ''),
    '#next-page': makeEl('next-page', ''),
  };
})();
globalThis.document = {
  hidden: false,
  querySelector: sel => _dom[sel] || null,
  addEventListener() {},
};
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

__SCRIPT__

const assert = require('node:assert/strict');
const visibleUrls = () => _dom['#grid'].children.filter(c => !c.hidden).map(c => c.dataset.url);

// 1) Default page 1 of 2 (pageSize=20, 25 total)
assert.equal(visibleUrls().length, 20);
assert.equal(_dom['#count'].textContent, '1–20 de 25 oportunidades');
assert.equal(_dom['#page-label'].textContent, 'Página 1 de 2');
assert.equal(_dom['.pagination'].hidden, false);
assert.equal(_dom['#previous-page'].disabled, true);
assert.equal(_dom['#next-page'].disabled, false);
assert.ok(visibleUrls().every(u => !u.includes('disc-')));

// 2) Next page shows last 5 with both discarded cards at the very end
_dom['#next-page'].dispatch('click');
const page2 = visibleUrls();
assert.equal(page2.length, 5);
assert.equal(_dom['#count'].textContent, '21–25 de 25 oportunidades');
assert.equal(_dom['#page-label'].textContent, 'Página 2 de 2');
assert.equal(_dom['#previous-page'].disabled, false);
assert.equal(_dom['#next-page'].disabled, true);
assert.deepEqual(page2.slice(-2), ['https://empresa.test/jobs/disc-recent', 'https://empresa.test/jobs/disc-old']);

// 3) Mostrar tudo (value='all') puts all 25 on one page, discarded still last across every sort mode
_dom['#page-size'].value = 'all';
_dom['#page-size'].dispatch('change');
assert.equal(_dom['.pagination'].hidden, true);
assert.equal(_dom['#count'].textContent, '25 oportunidades');
for (const mode of ['priority', 'score', 'time']) {
  _dom['#sort'].value = mode;
  _dom['#sort'].dispatch('change');
  const all = visibleUrls();
  assert.equal(all.length, 25);
  assert.deepEqual(all.slice(-2), ['https://empresa.test/jobs/disc-recent', 'https://empresa.test/jobs/disc-old']);
}

// 4) Page sizes 50 and 100 also work cleanly
for (const sz of ['50', '100']) {
  _dom['#page-size'].value = sz;
  _dom['#page-size'].dispatch('change');
  assert.equal(visibleUrls().length, 25);
  assert.equal(_dom['.pagination'].hidden, true);
}

// 5) Period 24h filters out 20-day-old discarded job, keeping recent discarded at end
_dom['#page-size'].value = 'all';
_dom['#period'].value = '1';
_dom['#period'].dispatch('change');
const last24 = visibleUrls();
assert.ok(!last24.includes('https://empresa.test/jobs/disc-old'));
assert.equal(last24[last24.length - 1], 'https://empresa.test/jobs/disc-recent');

// 6) Status filter 'ativas' hides discarded, 'todas' shows them at end
_dom['#period'].value = '0';
_dom['#status-filter'].value = 'ativas';
_dom['#status-filter'].dispatch('change');
assert.equal(visibleUrls().length, 23);
assert.ok(visibleUrls().every(u => !u.includes('disc-')));
_dom['#status-filter'].value = 'todas';
_dom['#status-filter'].dispatch('change');
assert.equal(visibleUrls().length, 25);

// 7) refreshCardText excludes .tracker options and indexes updated preview text
const sample = _dom['#grid'].children.find(c => c.dataset.url === 'https://empresa.test/jobs/active-00');
sample.children.push({ classList: makeClassList(['tracker']), textContent: 'Status Contratado Reprovada' });
refreshCardText(sample);
_dom['#search'].value = 'contratado';
_dom['#search'].dispatch('input');
assert.equal(visibleUrls().length, 0);
sample.children.push({ classList: makeClassList(['process-preview']), textContent: 'Motivo Faltou experiencia em GraphQL' });
refreshCardText(sample);
_dom['#search'].value = 'graphql';
_dom['#search'].dispatch('input');
assert.deepEqual(visibleUrls(), ['https://empresa.test/jobs/active-00']);
""".replace("__CARDS__", json.dumps(cards_data, ensure_ascii=False)).replace("__SCRIPT__", script)

    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"Node harness failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
