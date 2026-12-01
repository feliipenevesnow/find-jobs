import json
import shutil
import sqlite3
import subprocess
import threading
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import pytest
import yaml
from bs4 import BeautifulSoup

import server
from src.core.models import Decision, REJECTION_STAGES, STATUS_LABELS
from src.panel import write_panel
from src.storage.repository import Repository


def test_http_server_serves_live_panel_and_updates_status(tmp_path, job, settings):
    db_path = tmp_path / "data" / "vagas.sqlite3"
    resume_path = tmp_path / "curriculo.local.md"
    resume_path.write_text("Python, FastAPI e SQL.", encoding="utf-8")

    cfg_data = settings.model_dump(mode="json")
    cfg_data["database"] = "data/vagas.sqlite3"
    cfg_data["resume"] = "curriculo.local.md"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data, allow_unicode=True), encoding="utf-8")

    repo = Repository(db_path)
    with closing(repo.db):
        job_id = repo.record(job, Decision(eligible=True, reason="ok", score=9.0), datetime.now(timezone.utc))
        repo.finish_hunt(36, 5, 1, 1, 0)
        write_panel(repo, db_path.parent)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cfg_path))
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert resp.headers["X-Content-Type-Options"] == "nosniff"

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=5) as resp:
            assert resp.status == 200
            assert "image/svg+xml" in resp.headers.get("Content-Type", "")

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert job.title in html
            assert 'rel="icon"' in html
            assert "Buscar vagas agora" in html
            assert "Alarmes diários ativos" in html

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/status",
            data=json.dumps({"id": job_id, "status": "candidatado"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True

        invalid = urllib.request.Request(
            req.full_url,
            data=req.data,
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(invalid, timeout=5)
        assert rejected.value.code == 415

        for origin in ("null", "https://painel.externo.example"):
            cross = urllib.request.Request(
                req.full_url,
                data=req.data,
                headers={"Content-Type": "application/json", "Origin": origin, "Sec-Fetch-Site": "cross-site"},
                method="POST",
            )
            with urllib.request.urlopen(cross, timeout=5) as resp:
                assert resp.status == 200
                assert resp.headers["Access-Control-Allow-Origin"] == "*"
                assert json.loads(resp.read().decode("utf-8"))["ok"] is True

        preflight = urllib.request.Request(
            req.full_url,
            headers={"Origin": "https://painel.externo.example", "Access-Control-Request-Method": "POST"},
            method="OPTIONS",
        )
        with urllib.request.urlopen(preflight, timeout=5) as resp:
            assert resp.status == 204
            assert resp.headers["Access-Control-Allow-Origin"] == "*"

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as resp:
            st = json.loads(resp.read().decode("utf-8"))
            assert st["approved_count"] == 1
            assert "next_alarm" in st

        check_repo = Repository(db_path)
        with closing(check_repo.db):
            row = next(iter(check_repo.approved()))
            assert row["status"] == "candidatado"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_unique_url_constraint_and_saved_job_never_overwritten(tmp_path, job, now):
    db_path = tmp_path / "vagas.sqlite3"
    repo = Repository(db_path)
    with closing(repo.db):
        first_id = repo.record(job, Decision(eligible=True, reason="ok", score=8.5), now)
        repo.set_status(first_id, "candidatado")

        # Segunda coleta trazendo o mesmo link (mesmo com tracking extra) e decisão inelegível não pode apagar nem duplicar
        same_link_with_utm = job.model_copy(update={"url": job.url + "?utm_campaign=teste"})
        second_id = repo.record(same_link_with_utm, Decision(eligible=False, reason="Nota abaixo do mínimo", score=2.0), now)
        assert second_id == first_id

        approved_rows = list(repo.approved())
        assert len(approved_rows) == 1
        assert approved_rows[0]["status"] == "candidatado"
        assert approved_rows[0]["url"] == job.url

        # Garante índice UNIQUE real na coluna url no SQLite
        with pytest.raises(sqlite3.IntegrityError):
            repo.db.execute(
                "INSERT INTO jobs(url, posting, decision, collected_at) VALUES(?,?,?,?)",
                (job.url, job.model_dump_json(), "{}", now.isoformat()),
            )


def test_manual_hunt_http_validates_hours_and_reserves_selected_period(tmp_path, settings, monkeypatch):
    settings.database = tmp_path / "vagas.db"
    settings.hours = 38
    monkeypatch.setattr(server.Settings, "read", lambda _: settings)
    monkeypatch.setattr(server, "load_dotenv", lambda *args, **kwargs: None)
    ready, finish = threading.Event(), threading.Event()
    calls = []

    async def collect(settings, repo, hours, dry, skip_ai, console, *, extend_forms):
        calls.append((hours, extend_forms))
        ready.set()
        assert finish.wait(5)
        repo.finish_hunt(hours, 0, 1, 1, 0)
        return 0

    monkeypatch.setattr(server, "hunt", collect)
    with ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(tmp_path / "config.yaml", auto_hunt=False)) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_port}"

        def post(body):
            req = urllib.request.Request(base + "/api/hunt", data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=3) as res:
                    return res.status
            except urllib.error.HTTPError as error:
                return error.code

        try:
            with urllib.request.urlopen(base, timeout=3) as res:
                page = res.read().decode()
            assert "Período da busca" in page and "Padrão do perfil (38 h)" in page
            for invalid in (b"[]", b"null", b'{"hours":', b'{"hours": true}', b'{"hours": "24"}',
                            b'{"hours": 3.5}', b'{"hours": 0}', b'{"hours": 721}', b'{"hours": null}'):
                assert post(invalid) == 400
            assert not calls
            for body, expected in ((b'{"hours": 1}', (1, False)), (b'{"hours": 720}', (720, False)), (b"", (38, True))):
                ready.clear()
                finish.clear()
                assert post(body) == 202 and ready.wait(3)
                assert post(b'{"hours": 48}') == 409 and calls[-1] == expected
                finish.set()
                assert server.HUNT_LOCK.acquire(timeout=3)
                server.HUNT_LOCK.release()
            assert len(calls) == 3
            with urllib.request.urlopen(base + "/api/status", timeout=3) as res:
                assert json.load(res)["next_alarm"] is None
        finally:
            finish.set()
            httpd.shutdown()
            thread.join()


def test_morning_and_evening_alarm_windows():
    morning = datetime(2026, 11, 25, 8, 5, tzinfo=server.BR)
    evening = datetime(2026, 11, 25, 18, 10, tzinfo=server.BR)

    # Manhã às 08:05 cobre desde 00:00 do dia anterior (32h+ -> ~35h)
    m_hours = server.compute_morning_hours(morning)
    assert 33 <= m_hours <= 36

    # Fim do dia às 18:10 (quando manhã já rodou) cobre o dia atual (18h+ -> 20h)
    e_hours_after_morning = server.compute_evening_hours(evening, morning_done_today=True)
    assert 19 <= e_hours_after_morning <= 22

    # Fim do dia às 18:10 (se manhã NÃO rodou) expande para cobrir o dia anterior também (42h+)
    e_hours_catchup = server.compute_evening_hours(evening, morning_done_today=False)
    assert e_hours_catchup >= 43


def test_graduated_profile_blocks_internships_and_apprenticeships(job, settings):
    from src.filters.rules import evaluate_fit

    for title in (
        "Estágio em Desenvolvimento de Software",
        "Software Developer Intern - Brazil",
        "Aprendiz Paulista - Desenvolvimento de Sistemas",
    ):
        res = evaluate_fit(job.model_copy(update={"title": title}), settings)
        assert not res.eligible

    assert evaluate_fit(job.model_copy(update={"title": "Desenvolvedor Backend Júnior"}), settings).eligible
    assert evaluate_fit(job.model_copy(update={"title": "Trainee em Engenharia de Software"}), settings).eligible


def _make_server_config(tmp_path, settings):
    db_path = tmp_path / "data" / "vagas.sqlite3"
    resume_path = tmp_path / "curriculo.local.md"
    resume_path.write_text("Python, FastAPI e SQL.", encoding="utf-8")
    cfg_data = settings.model_dump(mode="json")
    cfg_data["database"] = "data/vagas.sqlite3"
    cfg_data["resume"] = "curriculo.local.md"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data, allow_unicode=True), encoding="utf-8")
    return db_path, cfg_path


def _post_json(url: str, body) -> tuple[int, dict]:
    raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8"))


def test_api_status_full_candidacy_lifecycle_and_validation(tmp_path, job, settings):
    db_path, cfg_path = _make_server_config(tmp_path, settings)
    repo = Repository(db_path)
    with closing(repo.db):
        rich_job = job.model_copy(update={"full_description": "Descrição completa da vaga\n\nRequisitos: Python e SQL."})
        job_id = repo.record(rich_job, Decision(eligible=True, reason="ok", score=8.8), datetime.now(timezone.utc))
        repo.finish_hunt(24, 3, 1, 1, 0)
        write_panel(repo, db_path.parent)

    with ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cfg_path, auto_hunt=False)) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        try:
            # 1) Entrevista com data
            code, data = _post_json(f"{base}/api/status", {
                "id": job_id,
                "status": "entrevista",
                "progress": {"entrevista_em": "2026-11-26"},
            })
            assert code == 200 and data["ok"] is True and data["status"] == "entrevista"
            assert data["progress"]["entrevista_em"] == "2026-11-26"
            assert data["progress"]["case_em"] is None

            # 2) Atualização parcial para Case preserva data anterior da entrevista
            code, data = _post_json(f"{base}/api/status", {
                "id": job_id,
                "status": "case",
                "progress": {"case_em": "2026-11-29"},
            })
            assert code == 200 and data["status"] == "case"
            assert data["progress"]["entrevista_em"] == "2026-11-26"
            assert data["progress"]["case_em"] == "2026-11-29"

            # 3) Segunda entrevista adiciona terceira data
            code, data = _post_json(f"{base}/api/status", {
                "id": job_id,
                "status": "segunda_entrevista",
                "progress": {"segunda_entrevista_em": "2026-12-03"},
            })
            assert code == 200
            assert data["progress"]["entrevista_em"] == "2026-11-26"
            assert data["progress"]["case_em"] == "2026-11-29"
            assert data["progress"]["segunda_entrevista_em"] == "2026-12-03"

            # 4) Limpar uma data com null mantém as outras datas
            code, data = _post_json(f"{base}/api/status", {
                "id": job_id,
                "status": "segunda_entrevista",
                "progress": {"case_em": None},
            })
            assert code == 200
            assert data["progress"]["case_em"] is None
            assert data["progress"]["entrevista_em"] == "2026-11-26"
            assert data["progress"]["segunda_entrevista_em"] == "2026-12-03"

            # 5) Contratado omitindo 'progress' preserva datas já registradas
            code, data = _post_json(f"{base}/api/status", {"id": job_id, "status": "contratado"})
            assert code == 200 and data["status"] == "contratado"
            assert data["progress"]["entrevista_em"] == "2026-11-26"

            # 6) Reprovada SEM etapa_reprovacao retorna 400 com mensagem clara
            code, data = _post_json(f"{base}/api/status", {
                "id": job_id,
                "status": "reprovada",
                "progress": {"motivo_reprovacao": "Sem etapa"},
            })
            assert code == 400 and data["ok"] is False and "etapa" in data["error"].casefold()

            # 7) Reprovada aceita todas as etapas em REJECTION_STAGES + motivo opcional
            for stage in REJECTION_STAGES:
                code, data = _post_json(f"{base}/api/status", {
                    "id": job_id,
                    "status": "reprovada",
                    "progress": {
                        "etapa_reprovacao": stage,
                        "motivo_reprovacao": f"Feedback na etapa {stage}",
                    },
                })
                assert code == 200 and data["status"] == "reprovada"
                assert data["progress"]["etapa_reprovacao"] == stage
                assert data["progress"]["motivo_reprovacao"] == f"Feedback na etapa {stage}"

            # Confirma renderização no painel em disco
            disk_page = BeautifulSoup((db_path.parent / "painel.html").read_text(encoding="utf-8"), "html.parser")
            track = disk_page.select_one(".status-track")
            assert track["aria-label"] == f"Reprovação na etapa {STATUS_LABELS[REJECTION_STAGES[-1]]}"
            assert f"Feedback na etapa {REJECTION_STAGES[-1]}" in disk_page.select_one(".process-preview").get_text()

            # 8) Limpar motivo com espaços / null
            code, data = _post_json(f"{base}/api/status", {
                "id": job_id,
                "status": "reprovada",
                "progress": {"etapa_reprovacao": "case", "motivo_reprovacao": "   "},
            })
            assert code == 200 and data["progress"]["motivo_reprovacao"] is None

            # 9) Descartada atualiza status e não preenche pontos do funil
            code, data = _post_json(f"{base}/api/status", {"id": job_id, "status": "descartada"})
            assert code == 200 and data["status"] == "descartada"
            disk_page = BeautifulSoup((db_path.parent / "painel.html").read_text(encoding="utf-8"), "html.parser")
            assert not disk_page.select(".status-track span[data-filled]")

            # 10) Casos inválidos retornam HTTP 400
            invalid_payloads = [
                {"id": job_id, "status": "entrevista", "progress": {"entrevista_em": "26/11/2026"}},
                {"id": job_id, "status": "entrevista", "progress": {"entrevista_em": "2026-02-30"}},
                {"id": job_id, "status": "entrevista", "progress": {"entrevista_em": ""}},
                {"id": job_id, "status": "entrevista", "progress": {"entrevista_em": 20261126}},
                {"id": job_id, "status": "reprovada", "progress": {"etapa_reprovacao": "contratado"}},
                {"id": job_id, "status": "reprovada", "progress": {"etapa_reprovacao": "descartada"}},
                {"id": job_id, "status": "reprovada", "progress": {"etapa_reprovacao": "invalida"}},
                {"id": job_id, "status": "reprovada", "progress": {"etapa_reprovacao": None}},
                {"id": job_id, "status": "entrevista", "progress": None},
                {"id": job_id, "status": "entrevista", "progress": []},
                {"id": job_id, "status": "entrevista", "progress": "texto"},
                {"id": job_id, "status": "reprovada", "progress": {"etapa_reprovacao": "case", "motivo_reprovacao": "x" * 2001}},
                {"id": job_id, "status": "entrevista", "progress": {"campo_extra": "nao"}},
                {"id": job_id, "status": "status_inexistente"},
                {"id": "1", "status": "candidatado"},
                {"id": 0, "status": "candidatado"},
                {"id": True, "status": "candidatado"},
                b"not-json",
            ]
            for bad in invalid_payloads:
                code, err = _post_json(f"{base}/api/status", bad)
                assert code == 400 and err["ok"] is False, f"Esperado 400 para {bad!r}, obtido {code}: {err}"

            # 11) ID inexistente retorna 404
            code, err = _post_json(f"{base}/api/status", {"id": 999999, "status": "candidatado"})
            assert code == 404 and err["ok"] is False
        finally:
            httpd.shutdown()
            thread.join()


def test_live_panel_html_exposes_process_controls_rejection_stages_and_valid_js(tmp_path, job, settings):
    db_path, cfg_path = _make_server_config(tmp_path, settings)
    repo = Repository(db_path)
    with closing(repo.db):
        rich_job = job.model_copy(update={"full_description": "Descrição completa\n\nCom parágrafos."})
        job_id = repo.record(rich_job, Decision(eligible=True, reason="ok", score=9.0), datetime.now(timezone.utc))
        repo.update_status(job_id, "reprovada", server.CandidacyProgress(
            entrevista_em="2026-11-26",
            case_em="2026-11-28",
            segunda_entrevista_em="2026-12-02",
            etapa_reprovacao="candidatado",
            motivo_reprovacao="Perfil diferente",
        ))
        repo.finish_hunt(24, 1, 1, 1, 0)
        write_panel(repo, db_path.parent)

    html = server.render_live_panel(cfg_path, auto_hunt=False).decode("utf-8")
    page = BeautifulSoup(html, "html.parser")

    assert "Processo seletivo" in html
    assert "Ver avaliação" in html
    assert "Ler descrição" in html
    assert "Mostrar tudo" in html
    assert "Ativas (sem descartadas)" in html
    assert json.dumps(list(REJECTION_STAGES), ensure_ascii=False) in html
    assert '"entrevista_em": "2026-11-26"' in html
    assert '"etapa_reprovacao": "candidatado"' in html
    assert '"motivo_reprovacao": "Perfil diferente"' in html

    scripts = [tag.string for tag in page.select("script") if tag.string]
    assert len(scripts) == 2
    if shutil.which("node"):
        for idx, script_src in enumerate(scripts):
            js_file = tmp_path / f"script_{idx}.js"
            js_file.write_text(script_src, encoding="utf-8")
            check = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, check=False)
            assert check.returncode == 0, f"Erro de sintaxe JS no script {idx}:\n{check.stderr}"

        # Verifica mapeamento de DATE_FIELDS e REJECTION_STAGES no snippet ao vivo
        live_js = scripts[1]
        assert "['entrevista_em', LABELS.entrevista]" in live_js
        assert "['case_em', LABELS.case]" in live_js
        assert "['segunda_entrevista_em', LABELS.segunda_entrevista]" in live_js
        assert "refreshCardText(card)" in live_js
        assert "syncForm()" in live_js

        # Executa o snippet ao vivo em Node para validar tracker, datas, reprovação e descarte
        live_harness = r"""
const assert = require('node:assert/strict');
globalThis.Option = function Option(text, value) { this.text = text; this.value = value; };
globalThis.history = { state: null, replaceState() {} };
globalThis.window = { location: { reload() {} } };

function makeInput(name, value = '') {
  const options = [];
  return {
    name, value, hidden: false, disabled: false, required: false, options,
    add(opt) { options.push(opt); },
    focus() {},
    addEventListener(ev, fn) { (this._ev ||= {})[ev] = (this._ev[ev] || []).concat(fn); },
    dispatch(ev) { for (const fn of (this._ev?.[ev] || [])) fn({ preventDefault() {} }); },
  };
}
const steps = ['nova', 'candidatado', 'entrevista', 'case', 'segunda_entrevista', 'contratado'].map(stage => {
  const attrs = {};
  return {
    dataset: { stage },
    attrs,
    toggleAttribute(name, force) { attrs[name] = Boolean(force); },
  };
});
const preview = {
  hidden: true,
  children: [],
  replaceChildren() { this.children = []; },
  appendChild(child) { this.children.push(child); },
};
const statusLabel = { textContent: '' };
const statusTrack = {
  attrs: {},
  setAttribute(k, v) { this.attrs[k] = v; },
  querySelectorAll: () => steps,
};
const card = {
  dataset: { url: __URL__, status: 'reprovada' },
  children: [],
  querySelector(sel) {
    if (sel === '.status-label') return statusLabel;
    if (sel === '.status-track') return statusTrack;
    if (sel === '.process-preview') return preview;
    return null;
  },
  appendChild(node) { this.children.push(node); },
};
let trackerForm;
globalThis.document = {
  querySelector: () => null,
  getElementById: () => null,
  querySelectorAll: sel => (sel === '.job' ? [card] : []),
  createElement(tag) {
    if (tag === 'details') {
      const elements = {
        status: makeInput('status'),
        entrevista_em: makeInput('entrevista_em'),
        case_em: makeInput('case_em'),
        segunda_entrevista_em: makeInput('segunda_entrevista_em'),
        etapa_reprovacao: makeInput('etapa_reprovacao'),
        motivo_reprovacao: makeInput('motivo_reprovacao'),
      };
      const rejection = { hidden: true };
      const submitBtn = { disabled: false };
      const feedback = { textContent: '', dataset: {} };
      const form = {
        elements,
        _ev: {},
        querySelector(sel) {
          if (sel === '.tracker-rejection') return rejection;
          if (sel === 'button') return submitBtn;
          if (sel === '.status-feedback') return feedback;
          return null;
        },
        addEventListener(ev, fn) { (this._ev[ev] ||= []).push(fn); },
        async submit() {
          for (const fn of (this._ev.submit || [])) await fn({ preventDefault() {} });
        },
        _rejection: rejection,
        _feedback: feedback,
      };
      trackerForm = form;
      return { className: '', innerHTML: '', querySelector: sel => (sel === 'form' ? form : null) };
    }
    const el = {
      tag, className: '', textContent: '', dateTime: '', children: [],
      append(...items) { this.children.push(...items); },
    };
    return el;
  },
};
let refreshCount = 0;
let updateCount = 0;
globalThis.refreshCardText = c => { if (c === card) refreshCount += 1; };
globalThis.update = () => { updateCount += 1; };
const fetchCalls = [];
globalThis.fetch = async (url, init) => {
  const body = JSON.parse(init.body);
  fetchCalls.push({ url, body });
  return {
    ok: true,
    async json() {
      return {
        ok: true,
        status: body.status,
        progress: {
          entrevista_em: body.progress.entrevista_em ?? null,
          case_em: body.progress.case_em ?? null,
          segunda_entrevista_em: body.progress.segunda_entrevista_em ?? null,
          etapa_reprovacao: body.progress.etapa_reprovacao ?? 'candidatado',
          motivo_reprovacao: body.progress.motivo_reprovacao ?? null,
        },
      };
    },
  };
};

__LIVE_JS__

(async () => {
  // 1) Initial load from JOBS_MAP populated all 4 REJECTION_STAGES & exact date labels
  assert.deepEqual(
    trackerForm.elements.etapa_reprovacao.options.map(o => o.value),
    ['candidatado', 'entrevista', 'case', 'segunda_entrevista'],
  );
  assert.equal(statusTrack.attrs['aria-label'], 'Reprovação na etapa Candidatura enviada');
  assert.deepEqual(steps.filter(s => s.attrs['data-filled']).map(s => s.dataset.stage), ['nova', 'candidatado']);
  assert.deepEqual(steps.filter(s => s.attrs['data-failed']).map(s => s.dataset.stage), ['candidatado']);
  const renderedPreview = preview.children.map(li => li.children.map(ch => typeof ch === 'string' ? ch : ch.textContent).join(''));
  assert.deepEqual(renderedPreview, [
    'Entrevista 26/11/2026',
    'Case 28/11/2026',
    'Segunda entrevista 02/12/2026',
    'Reprovação Candidatura enviada',
    'Motivo Perfil diferente',
  ]);
  assert.ok(refreshCount >= 1 && updateCount >= 1);

  // 2) Client validation blocks reprovada without etapa_reprovacao
  trackerForm.elements.status.value = 'reprovada';
  trackerForm.elements.etapa_reprovacao.value = '';
  await trackerForm.submit();
  assert.equal(fetchCalls.length, 0);
  assert.equal(trackerForm._feedback.dataset.state, 'error');

  // 3) Submitting descartada clears all filled track dots and refreshes search text + list
  const beforeUpdate = updateCount;
  const beforeRefresh = refreshCount;
  trackerForm.elements.status.value = 'descartada';
  trackerForm.elements.status.dispatch('change');
  assert.equal(trackerForm._rejection.hidden, true);
  await trackerForm.submit();
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].body.status, 'descartada');
  assert.equal(card.dataset.status, 'descartada');
  assert.equal(statusTrack.attrs['aria-label'], 'Etapa: Descartada');
  assert.deepEqual(steps.filter(s => s.attrs['data-filled']), []);
  assert.equal(trackerForm._feedback.dataset.state, 'ok');
  assert.equal(refreshCount, beforeRefresh + 1);
  assert.equal(updateCount, beforeUpdate + 1);
})().catch(err => { console.error(err); process.exit(1); });
""".replace("__URL__", json.dumps(rich_job.url)).replace("__LIVE_JS__", live_js)

        run_live = subprocess.run(["node", "-e", live_harness], capture_output=True, text=True, check=False)
        assert run_live.returncode == 0, f"Live JS harness failed:\nSTDOUT:\n{run_live.stdout}\nSTDERR:\n{run_live.stderr}"

