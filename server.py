import argparse
import asyncio
import json
import logging
import math
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, time as dt_time, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from rich.console import Console

from src.core.config import MAX_SEARCH_HOURS, Settings
from src.core.hunt import hunt
from src.core.models import REJECTION_STAGES, STATUS_LABELS, CandidacyProgress, JobPosting
from src.panel import write_panel
from src.storage.repository import Repository

ROOT = Path(__file__).resolve().parent
BR = ZoneInfo("America/Sao_Paulo")
MORNING_ALARM_HOUR = 8   # 08:00 -> busca vagas do dia anterior até a manhã atual
EVENING_ALARM_HOUR = 18  # 18:00 -> busca vagas publicadas ao longo do dia atual
STATUSES = tuple(STATUS_LABELS)
log = logging.getLogger("findjobs.server")

HUNT_LOCK = threading.Lock()
FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    b'<rect width="64" height="64" rx="14" fill="#175841"/>'
    b'<path d="M24 20v-3a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3v3h8a4 4 0 0 1 4 4v22a4 4 0 0 1-4 4H16a4 4 0 0 1-4-4V24a4 4 0 0 1 4-4h8zm4-2v2h8v-2h-8zm-12 9v7h32v-7H16zm0 11v8h32v-8H36v2a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2v-2H16z" fill="#f6f7f0"/>'
    b'</svg>'
)
SERVER_STATE = {
    "started_at": None,
    "last_attempt_ts": 0.0,
    "last_error": None,
    "current_reason": None,
    "panel_updated": False,
}

LIVE_UI_SNIPPET = """
<style>
  .live-controls, .hunt-form { display: inline-flex; align-items: end; gap: .6rem; flex-wrap: wrap; }
  .hunt-form select, .hunt-form input, .hunt-btn { min-height: 2.4rem; }
  .hunt-form input { max-width: 6rem; }
  .hunt-message { color: var(--muted); font-size: .85rem; }
  .hunt-message[data-warning="true"] { color: #8a3b1b; }
  .hunt-btn {
    appearance: none;
    border: 1px solid var(--pine);
    background: var(--pine);
    color: #fff;
    border-radius: .65rem;
    padding: .42rem .85rem;
    font: inherit;
    font-size: .86rem;
    font-weight: 650;
    cursor: pointer;
    transition: opacity .15s ease;
  }
  .hunt-btn:hover:not(:disabled) { opacity: .9; }
  .hunt-btn:disabled { opacity: .65; cursor: wait; }
  .alarm-banner {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: .5rem 1rem;
    background: var(--glass);
    border: 1px solid #fff;
    border-radius: .8rem;
    padding: .7rem 1rem;
    margin: 0 0 1rem;
    font-size: .86rem;
    color: var(--ink);
  }
  .alarm-banner strong { color: var(--pine); }
  .status-select {
    min-height: 2.35rem;
    padding: .28rem .6rem;
    font-size: .86rem;
    font-weight: 650;
    border-radius: .55rem;
    border: 1px solid var(--line);
    background: var(--status-bg);
    color: var(--accent);
  }
</style>
<script>
(function() {
  const JOBS_MAP = __JOBS_MAP_JSON__;
  const INITIAL_HUNTING = __INITIAL_HUNTING__;
  const LAST_HUNT_ERROR = __LAST_HUNT_ERROR__;
  const ALARM_INFO = __ALARM_INFO_JSON__;
  const LABELS = __STATUS_LABELS_JSON__;
  const REJECTION_STAGES = __REJECTION_STAGES_JSON__;
  const DATE_FIELDS = [
    ['entrevista_em', LABELS.entrevista],
    ['case_em', LABELS.case],
    ['segunda_entrevista_em', LABELS.segunda_entrevista],
  ];

  const summaryEl = document.querySelector('.summary');
  if (summaryEl && ALARM_INFO) {
    const banner = document.createElement('div');
    banner.className = 'alarm-banner';
    banner.innerHTML =
      '<span><strong>Alarmes diários ativos:</strong> 08:00 (vagas do dia anterior) e 18:00 (vagas do dia atual) · ' +
      'Próxima busca automática: <strong>' + ALARM_INFO.next_label + '</strong></span>';
    summaryEl.insertAdjacentElement('afterend', banner);
  }

  const panelFilters = ['search', 'period', 'form-filter', 'sort', 'status-filter', 'min-score-filter', 'page-size']
    .map(id => document.getElementById(id)).filter(Boolean);
  const refreshed = history.state?.findJobsRefresh;
  if (refreshed) {
    for (const input of panelFilters) {
      const value = refreshed.filters[input.id];
      if (value !== undefined && (!input.options || Array.from(input.options).some(option => option.value === value))) {
        input.value = value;
      }
    }
    const state = { ...history.state };
    delete state.findJobsRefresh;
    history.replaceState(state, '');
  }

  const bar = document.querySelector('.bar');
  if (bar) {
    const stamp = bar.querySelector('.stamp');
    const wrap = document.createElement('div');
    wrap.className = 'live-controls';
    if (stamp) {
      bar.replaceChild(wrap, stamp);
      wrap.appendChild(stamp);
    } else {
      bar.appendChild(wrap);
    }

    const form = document.createElement('form');
    form.className = 'hunt-form';
    form.innerHTML =
      '<label>Período da busca<select name="period">' +
      '<option value="">Padrão do perfil (__DEFAULT_HOURS__ h)</option>' +
      '<option value="24">Últimas 24 horas</option><option value="48">Últimas 48 horas</option>' +
      '<option value="72">Últimos 3 dias</option><option value="168">Últimos 7 dias</option>' +
      '<option value="336">Últimos 14 dias</option><option value="720">Últimos 30 dias</option>' +
      '<option value="custom">Personalizado</option></select></label>' +
      '<label hidden>Horas<input name="hours" type="number" min="1" max="__MAX_HOURS__" step="1" required disabled></label>' +
      '<button type="submit" class="hunt-btn" id="trigger-hunt-btn">↻ Buscar vagas agora</button>';
    wrap.appendChild(form);
    const message = document.createElement('span');
    message.setAttribute('role', 'status');
    message.className = 'hunt-message';
    wrap.appendChild(message);
    const btn = form.querySelector('button');
    const period = form.elements.period;
    const hours = form.elements.hours;
    function showMessage(text, warning = false) {
      message.textContent = text;
      message.dataset.warning = String(warning);
    }
    const previousError = refreshed ? refreshed.error : LAST_HUNT_ERROR;
    if (previousError && !INITIAL_HUNTING) showMessage(previousError, true);
    period.addEventListener('change', () => {
      hours.disabled = period.value !== 'custom';
      hours.parentElement.hidden = hours.disabled;
      if (!hours.disabled) hours.focus();
    });

    let polling = false;
    function startPolling(showLastHunt = false) {
      if (polling) return;
      polling = true;
      btn.disabled = true;
      period.disabled = true;
      hours.disabled = true;
      btn.textContent = 'Buscando nos portais...';
      async function poll() {
        try {
          const res = await fetch('/api/hunt', { cache: 'no-store' });
          if (!res.ok) throw new Error('Falha ao consultar a busca');
          const data = await res.json();
          if (!data.hunting) {
            if (data.panel_updated) {
              const filters = Object.fromEntries(panelFilters.map(input => [input.id, input.value]));
              if (showLastHunt) filters.period = 'last';
              history.replaceState({ ...history.state, findJobsRefresh: { filters, error: data.last_error } }, '');
              window.location.reload();
              return;
            }
            showMessage(data.last_error || 'A busca terminou sem atualizar o painel.', true);
            polling = false;
            btn.disabled = false;
            period.disabled = false;
            hours.disabled = period.value !== 'custom';
            btn.textContent = '↻ Buscar vagas agora';
            return;
          }
          showMessage('');
        } catch (_) {
          showMessage('Não foi possível consultar a busca. Tentando novamente…', true);
        }
        setTimeout(poll, 3000);
      }
      setTimeout(poll, 3000);
    }

    if (INITIAL_HUNTING) startPolling();

    form.addEventListener('submit', async event => {
      event.preventDefault();
      const value = period.value === 'custom' ? hours.valueAsNumber : Number(period.value);
      showMessage('');
      btn.disabled = true;
      btn.textContent = 'Iniciando busca...';
      try {
        const res = await fetch('/api/hunt', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(period.value ? { hours: value } : {})
        });
        if (res.ok) {
          startPolling(period.value !== '');
        } else if (res.status === 409) {
          showMessage('Já há uma busca em andamento. Aguarde para iniciar outra.');
          startPolling();
        } else {
          showMessage((await res.json()).error, true);
        }
      } catch (_) {
        showMessage('Falha ao iniciar a busca. Verifique a conexão com o servidor.', true);
      } finally {
        if (!polling) {
          btn.disabled = false;
          btn.textContent = '↻ Buscar vagas agora';
        }
      }
    });
  }

  for (const card of document.querySelectorAll('.job')) {
    const info = JOBS_MAP[card.dataset.url];
    if (!info) continue;
    const statusLabel = card.querySelector('.status-label');
    const statusTrack = card.querySelector('.status-track');
    const steps = Array.from(statusTrack.querySelectorAll('[data-stage]'));
    const preview = card.querySelector('.process-preview');
    const tracker = document.createElement('details');
    tracker.className = 'tracker';
    tracker.innerHTML = '<summary>Processo seletivo</summary><form>' +
      '<label>Status<select name="status" class="status-select"></select></label>' +
      '<div class="tracker-dates">' +
      '<label>Data da entrevista<input name="entrevista_em" type="date"></label>' +
      '<label>Data do case<input name="case_em" type="date"></label>' +
      '<label>Data da segunda entrevista<input name="segunda_entrevista_em" type="date"></label></div>' +
      '<div class="tracker-rejection" hidden>' +
      '<label>Etapa da reprovação<select name="etapa_reprovacao">' +
      '<option value="">Selecione a etapa</option></select></label>' +
      '<label>Motivo da reprovação<textarea name="motivo_reprovacao" maxlength="2000" placeholder="Opcional: feedback recebido ou motivo"></textarea></label></div>' +
      '<button class="tracker-submit" type="submit">Salvar processo</button>' +
      '<p class="status-feedback" role="status"></p></form>';
    const form = tracker.querySelector('form');
    const select = form.elements.status;
    const failedAt = form.elements.etapa_reprovacao;
    const reason = form.elements.motivo_reprovacao;
    const rejection = form.querySelector('.tracker-rejection');
    const submit = form.querySelector('button');
    const feedback = form.querySelector('.status-feedback');
    for (const [val, label] of Object.entries(LABELS)) {
      select.add(new Option(label, val));
    }
    for (const stage of REJECTION_STAGES) {
      if (LABELS[stage]) failedAt.add(new Option(LABELS[stage], stage));
    }
    function showRejection() {
      const rejected = select.value === 'reprovada';
      rejection.hidden = !rejected;
      failedAt.disabled = reason.disabled = !rejected;
      failedAt.required = rejected;
      if (rejected && !failedAt.value && REJECTION_STAGES.includes(info.status)) {
        failedAt.value = info.status;
      }
    }
    function syncForm() {
      const progress = info.progress || {};
      select.value = info.status;
      for (const [name] of DATE_FIELDS) {
        form.elements[name].value = progress[name] ?? '';
      }
      failedAt.value = progress.etapa_reprovacao ?? '';
      reason.value = progress.motivo_reprovacao ?? '';
      showRejection();
    }
    function refreshProcess() {
      const progress = info.progress || {};
      const failure = info.status === 'reprovada' && LABELS[progress.etapa_reprovacao]
        ? progress.etapa_reprovacao : null;
      card.dataset.status = info.status;
      card.dataset.hasProgress = Object.values(progress).some(Boolean) ? '1' : '0';
      statusLabel.textContent = LABELS[info.status];
      statusTrack.setAttribute('aria-label', failure ? 'Reprovação na etapa ' + LABELS[failure] : 'Etapa: ' + LABELS[info.status]);
      const targetStage = info.status === 'reprovada' ? failure : info.status;
      const current = targetStage ? steps.findIndex(step => step.dataset.stage === targetStage) : -1;
      for (const [i, step] of steps.entries()) {
        step.toggleAttribute('data-filled', current >= 0 && i <= current);
        step.toggleAttribute('data-failed', step.dataset.stage === failure);
      }
      preview.replaceChildren();
      function add(label, value, className = '', isoDate = '') {
        const item = document.createElement('li');
        const title = document.createElement('strong');
        title.textContent = label;
        if (className) item.className = className;
        if (isoDate) {
          const timeEl = document.createElement('time');
          timeEl.dateTime = isoDate;
          timeEl.textContent = value;
          item.append(title, ' ', timeEl);
        } else {
          item.append(title, ' ' + value);
        }
        preview.appendChild(item);
      }
      for (const [field, label] of DATE_FIELDS) {
        if (progress[field]) add(label, progress[field].split('-').reverse().join('/'), '', progress[field]);
      }
      if (failure) add('Reprovação', LABELS[failure], 'rejection-stage');
      if (info.status === 'reprovada' && progress.motivo_reprovacao) {
        add('Motivo', progress.motivo_reprovacao, 'rejection-reason');
      }
      preview.hidden = !preview.children.length;
      if (typeof refreshCardText === 'function') refreshCardText(card);
    }
    select.addEventListener('change', showRejection);
    form.addEventListener('input', () => {
      if (feedback.textContent) {
        feedback.textContent = '';
        feedback.dataset.state = '';
      }
    });
    card.appendChild(tracker);
    syncForm();
    refreshProcess();
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const status = select.value;
      const progress = Object.fromEntries(DATE_FIELDS.map(([name]) => [name, form.elements[name].value || null]));
      if (status === 'reprovada') {
        if (!failedAt.value) {
          feedback.dataset.state = 'error';
          feedback.textContent = 'Selecione a etapa da reprovação.';
          failedAt.focus();
          return;
        }
        progress.etapa_reprovacao = failedAt.value;
        progress.motivo_reprovacao = reason.value.trim() || null;
      }
      submit.disabled = true;
      feedback.dataset.state = '';
      feedback.textContent = 'Salvando…';
      try {
        const res = await fetch('/api/status', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: info.id, status, progress })
        });
        let data = {};
        try { data = await res.json(); } catch (_) {}
        if (!res.ok) throw new Error(data.error || 'Falha ao salvar o processo.');
        info.status = data.status;
        info.progress = data.progress || {};
        syncForm();
        refreshProcess();
        feedback.dataset.state = 'ok';
        feedback.textContent = 'Processo atualizado.';
        update();
      } catch (error) {
        feedback.dataset.state = 'error';
        feedback.textContent = error instanceof Error && error.message !== 'Failed to fetch'
          ? error.message : 'Não foi possível salvar. Tente novamente.';
      } finally {
        submit.disabled = false;
      }
    });
  }
  update();
})();
</script>
"""


def compute_morning_hours(now_br: datetime) -> int:
    """No começo do dia, busca desde 00:00 do dia anterior até agora."""
    yesterday_midnight = datetime.combine(now_br.date() - timedelta(days=1), dt_time(0, 0), tzinfo=BR)
    hours = math.ceil((now_br - yesterday_midnight).total_seconds() / 3600) + 2
    return max(26, min(72, hours))


def compute_evening_hours(now_br: datetime, morning_done_today: bool) -> int:
    """No final do dia, busca todo o dia atual (00:00 de hoje até agora). Se a manhã não rodou, cobre ontem também."""
    if not morning_done_today:
        return compute_morning_hours(now_br)
    today_midnight = datetime.combine(now_br.date(), dt_time(0, 0), tzinfo=BR)
    hours = math.ceil((now_br - today_midnight).total_seconds() / 3600) + 1
    return max(12, min(30, hours))


def next_alarm_label(now_br: datetime) -> str:
    if now_br.hour < MORNING_ALARM_HOUR:
        return f"hoje às {MORNING_ALARM_HOUR:02d}:00 (vagas de ontem)"
    if now_br.hour < EVENING_ALARM_HOUR:
        return f"hoje às {EVENING_ALARM_HOUR:02d}:00 (vagas de hoje)"
    return f"amanhã às {MORNING_ALARM_HOUR:02d}:00 (vagas do dia anterior)"


def ensure_panel_exists(settings: Settings, config_path: Path | None = None) -> Path:
    panel_path = settings.database.parent / "painel.html"
    template = ROOT / "src" / "panel.html"
    inputs = [template, template.with_suffix(".py"), settings.resume, settings.database]
    if config_path:
        inputs.append(config_path)
    if not panel_path.is_file() or any(p.is_file() and p.stat().st_mtime > panel_path.stat().st_mtime for p in inputs):
        repo = Repository.for_settings(settings)
        try:
            write_panel(repo, settings.database.parent, settings)
        finally:
            repo.db.close()
    return panel_path


def run_hunt_sync(
    config_path: Path,
    *,
    hours_override: int | None = None,
    alarm_slot: str | None = None,
    skip_ai: bool = False,
) -> bool:
    if not HUNT_LOCK.acquire(blocking=False):
        return False
    return _run_locked_hunt(config_path, hours_override, alarm_slot, skip_ai, extend_forms=True)


def start_manual_hunt(config_path: Path, hours: int | None) -> bool:
    if not HUNT_LOCK.acquire(blocking=False):
        return False
    try:
        threading.Thread(target=_run_locked_hunt, args=(config_path, hours, None, False),
                         kwargs={"extend_forms": hours is None}, daemon=True).start()
    except RuntimeError:
        HUNT_LOCK.release()
        raise
    return True


def _run_locked_hunt(config_path: Path, hours_override: int | None, alarm_slot: str | None,
                     skip_ai: bool, *, extend_forms: bool) -> bool:
    SERVER_STATE["started_at"] = datetime.now(BR).isoformat()
    SERVER_STATE["last_attempt_ts"] = time.time()
    SERVER_STATE["last_error"] = None
    SERVER_STATE["current_reason"] = alarm_slot or "manual"
    SERVER_STATE["panel_updated"] = False

    repo = None
    try:
        load_dotenv(ROOT / ".env", override=True)
        settings = Settings.read(config_path.resolve())
        settings.database.parent.mkdir(parents=True, exist_ok=True)
        gate = settings.database.with_name(settings.database.name + ".lock")
        console = Console(highlight=False)
        hours = hours_override or settings.hours

        with closing(sqlite3.connect(gate, timeout=1800)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            repo = Repository.for_settings(settings)
            if alarm_slot:
                cp = repo.checkpoint(alarm_slot)
                if cp and cp.astimezone(BR).date() == datetime.now(BR).date():
                    write_panel(repo, settings.database.parent, settings)
                    SERVER_STATE["panel_updated"] = True
                    return True
            log.info("Iniciando coleta de vagas (motivo=%s, janela=%dh)...", SERVER_STATE["current_reason"], hours)
            code = asyncio.run(hunt(settings, repo, hours, False, skip_ai, console, extend_forms=extend_forms))
            complete = code == 0 and repo.hunt_complete(repo.last_hunt())
            if complete and alarm_slot:
                repo.complete(alarm_slot, datetime.now(timezone.utc))
            write_panel(repo, settings.database.parent, settings)
            SERVER_STATE["panel_updated"] = True
        if code != 0:
            SERVER_STATE["last_error"] = "Nenhuma fonte respondeu à busca."
        elif not complete:
            SERVER_STATE["last_error"] = "Coleta parcial. Algumas consultas falharam ou ficaram sem resposta."
        return complete
    except Exception as exc:
        SERVER_STATE["last_error"] = str(exc)
        log.exception("Erro durante a coleta em segundo plano: %s", exc)
        return False
    finally:
        if repo is not None:
            repo.db.close()
        SERVER_STATE["current_reason"] = None
        HUNT_LOCK.release()


def read_jobs_map_and_stats(settings: Settings) -> tuple[dict, dict]:
    now_br = datetime.now(BR)
    repo = Repository.for_settings(settings)
    try:
        jobs_map = {}
        approved_count = 0
        for row in repo.panel_jobs(settings.remote):
            approved_count += 1
            posting = JobPosting.model_validate_json(row["posting"])
            jobs_map[posting.url] = {
                "id": row["id"],
                "status": row["status"],
                "progress": CandidacyProgress.model_validate_json(row["progress"] or "{}").model_dump(mode="json"),
            }
        last = repo.last_hunt()
        cp_morning = repo.checkpoint("alarme_manha")
        cp_evening = repo.checkpoint("alarme_noite")
        stats = {
            "approved_count": approved_count,
            "last_finished": last["finished"] if last else None,
            "sources_ok": last["sources_ok"] if last else 0,
            "sources_total": last["sources_total"] if last else 0,
            "morning_done_today": bool(cp_morning and cp_morning.astimezone(BR).date() == now_br.date()),
            "evening_done_today": bool(cp_evening and cp_evening.astimezone(BR).date() == now_br.date()),
            "next_alarm": next_alarm_label(now_br),
        }
        return jobs_map, stats
    finally:
        repo.db.close()


def render_live_panel(config_path: Path, auto_hunt: bool = True) -> bytes:
    settings = Settings.read(config_path.resolve())
    jobs_map, stats = read_jobs_map_and_stats(settings)
    panel_path = ensure_panel_exists(settings, config_path)
    html = panel_path.read_text(encoding="utf-8")
    alarm_info = {"next_label": stats["next_alarm"]} if auto_hunt else None
    values = {
        "STATUS_LABELS_JSON": STATUS_LABELS, "REJECTION_STAGES_JSON": REJECTION_STAGES,
        "JOBS_MAP_JSON": jobs_map, "INITIAL_HUNTING": HUNT_LOCK.locked(), "LAST_HUNT_ERROR": SERVER_STATE["last_error"],
        "DEFAULT_HOURS": settings.hours, "MAX_HOURS": MAX_SEARCH_HOURS, "ALARM_INFO_JSON": alarm_info,
    }
    injected = re.sub(r"__([A-Z_]+)__", lambda m: json.dumps(values[m[1]], ensure_ascii=False).replace("<", "\\u003c"),
                      LIVE_UI_SNIPPET)
    if "</body>" in html:
        html = html.replace("</body>", injected + "\n</body>", 1)
    else:
        html += injected
    return html.encode("utf-8")


def check_and_fire_alarms(config_path: Path) -> None:
    now_br = datetime.now(BR)
    settings = Settings.read(config_path.resolve())
    repo = Repository.for_settings(settings)
    try:
        cp_morning = repo.checkpoint("alarme_manha")
        cp_evening = repo.checkpoint("alarme_noite")
        last = repo.last_hunt()
        has_approved = next(repo.visible_approved(settings.remote), None) is not None
    finally:
        repo.db.close()

    morning_done = bool(cp_morning and cp_morning.astimezone(BR).date() == now_br.date())
    evening_done = bool(cp_evening and cp_evening.astimezone(BR).date() == now_br.date())

    # Evita loop de retentativa imediata em caso de queda de internet (aguarda 20 min)
    if SERVER_STATE["last_error"] and (time.time() - SERVER_STATE["last_attempt_ts"] < 1200):
        return

    # 1) Primeira execução ou banco ainda sem oportunidades salvas hoje
    if now_br.hour < EVENING_ALARM_HOUR and (last is None or (not morning_done and now_br.hour >= MORNING_ALARM_HOUR)):
        hours = compute_morning_hours(now_br)
        slot = "alarme_manha" if now_br.hour >= MORNING_ALARM_HOUR else None
        run_hunt_sync(config_path, hours_override=hours, alarm_slot=slot)
        return

    # 2) Alarme do fim do dia (a partir das 18:00): busca as vagas do dia atual
    if now_br.hour >= EVENING_ALARM_HOUR and not evening_done:
        hours = compute_evening_hours(now_br, morning_done)
        run_hunt_sync(config_path, hours_override=hours, alarm_slot="alarme_noite")
        return

    # 3) Se ligou antes das 08:00 e ainda não tem histórico salvo, garante uma coleta inicial
    if (now_br.hour < MORNING_ALARM_HOUR and not has_approved and not morning_done
            and time.time() - SERVER_STATE["last_attempt_ts"] >= 1800):
        run_hunt_sync(config_path, hours_override=compute_morning_hours(now_br), alarm_slot=None)


def background_scheduler(config_path: Path) -> None:
    time.sleep(2.5)
    while True:
        try:
            check_and_fire_alarms(config_path)
        except Exception as exc:
            log.warning("Aviso no verificador de alarmes: %s", exc)
        time.sleep(60)


def make_handler(config_path: Path, auto_hunt: bool = True):
    class FindJobsHandler(BaseHTTPRequestHandler):
        def _send_bytes(self, status: int, body: bytes, content_type: str, head_only: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            if not head_only:
                self.wfile.write(body)

        def _send_json(self, status: int, payload: dict, head_only: bool = False) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8", head_only=head_only)

        def _read_json(self, max_length: int = 4096) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if not 0 <= length <= max_length:
                raise ValueError("Tamanho de requisição inválido")
            data = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(data, dict):
                raise ValueError("Informe um objeto JSON")
            return data

        def do_HEAD(self) -> None:
            self._handle_get(head_only=True)

        def do_GET(self) -> None:
            self._handle_get(head_only=False)

        def _handle_get(self, head_only: bool) -> None:
            parsed = urlparse(self.path)
            route = parsed.path

            if route in ("/favicon.ico", "/favicon.svg"):
                self._send_bytes(HTTPStatus.OK, FAVICON_SVG, "image/svg+xml", head_only=head_only)
                return

            if route == "/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "hunting": HUNT_LOCK.locked()}, head_only=head_only)
                return

            if route == "/api/hunt":
                self._send_json(HTTPStatus.OK, {
                    "hunting": HUNT_LOCK.locked(),
                    "last_error": SERVER_STATE["last_error"],
                    "panel_updated": SERVER_STATE["panel_updated"],
                }, head_only=head_only)
                return

            if route == "/api/status":
                settings = Settings.read(config_path.resolve())
                _, stats = read_jobs_map_and_stats(settings)
                if not auto_hunt:
                    stats["next_alarm"] = None
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "hunting": HUNT_LOCK.locked(),
                        "started_at": SERVER_STATE["started_at"],
                        "last_error": SERVER_STATE["last_error"],
                        "current_reason": SERVER_STATE["current_reason"],
                        **stats,
                    },
                    head_only=head_only,
                )
                return

            if route in ("/", "/index.html", "/painel.html"):
                body = render_live_panel(config_path, auto_hunt)
                self._send_bytes(HTTPStatus.OK, body, "text/html; charset=utf-8", head_only=head_only)
                return

            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/")
            self.end_headers()

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path
            if route in ("/api/hunt", "/api/status"):
                origin = self.headers.get("Origin")
                if ((origin is not None and origin.lower() != "http://" + self.headers.get("Host", "").lower())
                        or self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Abra o painel na mesma origem."})
                    return
                if self.headers.get_content_type() != "application/json":
                    self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": "Envie os dados em JSON."})
                    return

            if route == "/api/hunt":
                try:
                    payload = self._read_json()
                    hours = payload.get("hours")
                    if payload and (payload.keys() != {"hours"} or type(hours) is not int
                                    or not 1 <= hours <= MAX_SEARCH_HOURS):
                        raise ValueError("Período inválido")
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Informe de 1 a {MAX_SEARCH_HOURS} horas inteiras."})
                    return
                if not start_manual_hunt(config_path, hours):
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "hunting": True, "error": "Já há uma busca em andamento."})
                    return
                self._send_json(
                    HTTPStatus.ACCEPTED,
                    {"ok": True, "hunting": True, "message": "Coleta iniciada em segundo plano."},
                )
                return

            if route == "/api/status":
                try:
                    payload = self._read_json(16384)
                    job_id = payload.get("id")
                    if type(job_id) is not int or not 1 <= job_id <= 2**63 - 1:
                        raise ValueError("ID inválido")
                    status = payload.get("status")
                    if status not in STATUSES:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Status inválido."})
                        return
                    raw_progress = payload.get("progress", {})
                    if not isinstance(raw_progress, dict):
                        raise ValueError("Progresso inválido")
                    changes = CandidacyProgress.model_validate(raw_progress)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Confira o ID, as datas, a etapa e o motivo informado."})
                    return

                settings = Settings.read(config_path.resolve())
                repo = Repository.for_settings(settings)
                try:
                    try:
                        progress = repo.update_status(job_id, status, changes)
                    except ValueError as error:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                        return
                    if progress is not None:
                        try:
                            write_panel(repo, settings.database.parent, settings)
                        except OSError:
                            log.exception("Status atualizado. Falha ao reconstruir o painel em disco.")
                finally:
                    repo.db.close()

                if progress is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Vaga não encontrada."})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "status": status, "progress": progress.model_dump(mode="json")})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Rota nao encontrada."})

        def log_message(self, fmt: str, *args) -> None:
            log.info("%s - %s", self.address_string(), fmt % args)

    return FindJobsHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Servidor web do painel Find Jobs.")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml", help="Arquivo YAML de configuracao")
    parser.add_argument("--host", default="0.0.0.0", help="Host de escuta HTTP")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8090")), help="Porta HTTP")
    parser.add_argument("--no-auto-hunt", action="store_true", help="Desativar alarmes automaticos em segundo plano")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    load_dotenv(ROOT / ".env", override=False)

    settings = Settings.read(args.config.resolve())
    ensure_panel_exists(settings)

    if not args.no_auto_hunt:
        threading.Thread(target=background_scheduler, args=(args.config,), daemon=True).start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.config, auto_hunt=not args.no_auto_hunt))
    log.info("Servidor Find Jobs ativo em http://%s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    if sys.stdout and sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
