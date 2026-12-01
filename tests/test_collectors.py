import asyncio
from datetime import timedelta

import httpx
import pytest

from src.collectors.base import Context
from src.collectors.gupy import Gupy
from src.collectors.github import Github
from src.collectors.jobspy import JobSpy
from src.collectors.monitor_parsers import _texto_para_data
from src.collectors.portals import HtmlBoard, Nube


async def instant(_):
    pass


def collect(cls, name, settings, now, handler, *, last=None, known=None):
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            source = cls(name,Context(settings,now,2,last,known or set(),client))
            return [j async for j in source.collect()],source
    return asyncio.run(exercise())


def test_gupy_detail_and_publication(settings, now, monkeypatch):
    monkeypatch.setattr(asyncio,"sleep",instant)
    settings.search_terms=["desenvolvedor"]
    def handler(request):
        if request.url.host == "portal.gupy.io":
            assert request.url.path.endswith("/api/job-search/jobs")
            assert request.url.params["workplaceType"] == "remote"
            return httpx.Response(200,json={"data":[{"name":"Desenvolvedor Jr","careerPageName":"Exemplo",
                "publishedDate":now.isoformat(),"jobUrl":"https://exemplo.gupy.io/jobs/23","workplaceType":"remote"}]})
        return httpx.Response(200,text='<script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"job":{"description":"<p>Python</p>","prerequisites":"SQL"}}}}</script>')
    jobs,source=collect(Gupy,"gupy",settings,now,handler)
    assert len(jobs)==1 and jobs[0].is_remote and jobs[0].published_at==now
    assert "Python" in jobs[0].description and "SQL" in jobs[0].description and source.errors==0


def test_github_isolates_failing_repo_and_skips_pr(settings, now, monkeypatch):
    monkeypatch.setattr(asyncio,"sleep",instant)
    settings.github_repos=["broken/repo","good/repo"]
    def handler(request):
        if "broken" in request.url.path:
            return httpx.Response(403)
        if request.url.path == "/search/issues":
            assert "in:body" in request.url.params["q"]
            return httpx.Response(200, json={"items": []})
        row={"title":"[Remoto] Dev Jr na Empresa","html_url":"https://github.com/good/repo/issues/7",
             "created_at":now.isoformat(),"body":"Python","labels":[{"name":"Júnior"}]}
        return httpx.Response(200,json=[{**row,"pull_request":{}},row,{**row,"created_at":(now-timedelta(days=5)).isoformat()}])
    jobs,source=collect(Github,"github",settings,now,handler)
    assert source.errors==1 and source.successes==3
    assert len(jobs)==1 and jobs[0].company=="Empresa" and jobs[0].is_remote


@pytest.mark.parametrize("name,html",[
    ("infojobs", '<script type="application/ld+json">{"@type":"JobPosting","title":"Dev Jr","url":"/vaga-de-dev__77.aspx","datePosted":"2026-11-25","description":"Python"}</script>'),
    ("vagascom", '<li><a href="/vagas/v77/dev" title="Dev Jr">Dev Jr</a><span>Hoje</span></li>')])
def test_html_boards(settings, now, monkeypatch, name, html):
    monkeypatch.setattr(asyncio,"sleep",instant)
    settings.search_terms=["dev"]
    jobs,source=collect(HtmlBoard,name,settings,now,lambda _:httpx.Response(200,text=html))
    assert source.successes==1 and jobs[0].title=="Dev Jr" and jobs[0].url.startswith("https://")


def test_nube_baseline_and_next_inventory(settings, now, monkeypatch):
    monkeypatch.setattr(asyncio,"sleep",instant)
    url="https://www.nube.com.br/detalhes-vaga/421/vaga-de-estagio-em-desenvolvimento-de-software-sao-paulo-sp-bolsa-de-1500-mais-beneficios"
    calls=[]
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith(".xml"):
            return httpx.Response(200,text=f"<urlset><url><loc>{url}</loc></url></urlset>")
        return httpx.Response(200,json={"param":{"requisito":{"linhas":{"atividades":{"mostrar":1,"texto":"Python"}}}}})
    initial,_=collect(Nube,"nube",settings,now,handler)
    assert len(initial)==1 and initial[0].precision=="discovery" and len(calls)==1
    repeated,_=collect(Nube,"nube",settings,now,handler,last=now,known={url})
    assert not repeated and len(calls)==2
    new,_=collect(Nube,"nube",settings,now,handler,last=now)
    assert len(new)==1 and "Python" in new[0].description and len(calls)==4


def test_relative_hour_keeps_precision():
    from datetime import datetime, timezone
    age = datetime.now(timezone.utc) - _texto_para_data("Há 4 horas")
    assert abs(age.total_seconds() - 14400) < 2


def test_infojobs_preserves_timestamp_deadline_and_structured_skills(settings, now, monkeypatch):
    import json
    monkeypatch.setattr(asyncio, "sleep", instant)
    settings.search_terms = ["dev"]
    item = {"@type": ["JobPosting"], "title": "Dev Jr", "url": "/vaga-de-dev__77.aspx", "datePosted": now.isoformat(),
            "validThrough": "2026-11-25", "skills": "Python", "applicantLocationRequirements": {"name": "Brasil"}}
    html = '<script type="application/ld+json">' + json.dumps(item) + '</script>'
    jobs, _ = collect(HtmlBoard, "infojobs", settings, now, lambda _: httpx.Response(200, text=html))
    job, = jobs
    assert job.published_at == now and job.precision == "timestamp"
    assert job.applicant_regions == ["Brasil"] and "Python" in job.description
    assert job.expires_at.isoformat() == "2026-11-26T00:00:00-03:00"


def test_jobspy_native_window_and_clean_url(settings, now, monkeypatch):
    import json
    settings.search_terms = ["dev"]
    async def launch(*args, **kwargs):
        term = args[-4]
        expected_hours = "2" if term == "dev" else str(settings.forms_lookback_days * 24)
        assert args[-5:] == ("indeed", term, expected_hours, str(settings.results_per_search), "1")
        class Result:
            returncode = 0
            async def communicate(self):
                rows = [{"title":"Dev Jr","company":"A","location":"Curitiba, Brazil",
                         "job_url":"https://br.indeed.com/viewjob?jk=123&utm_source=teste",
                         "date_posted":"2026-11-25","description":"SQL","min_amount":5000,"currency":"BRL"}]
                return json.dumps(rows).encode(), b""
        return Result()
    monkeypatch.setattr(asyncio,"create_subprocess_exec",launch)
    monkeypatch.setattr(asyncio,"sleep",instant)
    jobs,source = collect(JobSpy,"indeed",settings,now,lambda _:httpx.Response(500))
    assert source.successes == 3 and len(jobs) == 1 and jobs[0].precision == "native" and "5000" in jobs[0].salary
    assert jobs[0].url == "https://br.indeed.com/viewjob?jk=123"


def test_full_posting_text_preserves_sections_strips_noise_and_does_not_mutate_container():
    from bs4 import BeautifulSoup
    from src.collectors.base import full_posting_text

    html = (
        '<article>'
        '<nav>Menu principal</nav>'
        '<script>window.secret = 1;</script>'
        '<style>.hidden { display: none; }</style>'
        '<noscript>Ative JavaScript</noscript>'
        '<template><p>Template oculto</p></template>'
        '<svg><title>Ícone decorativo</title></svg>'
        '<div hidden>Bloco escondido</div>'
        '<span aria-hidden="true">Leitor de tela</span>'
        '<h1>Desenvolvedor Backend Júnior</h1>'
        '<p>Atuação com <strong>Python</strong> e <em>SQL</em>.</p>'
        '<h2>Requisitos</h2>'
        '<ul><li>Git</li><li>Testes automatizados</li></ul>'
        '<dl><dt>Regime</dt><dd>CLT</dd></dl>'
        '<table><tr><th>Salário</th><td>R$ 5.000</td></tr></table>'
        '<p><a href="https://empresa.test/apply">Candidate-se</a></p>'
        '<footer>Todos os direitos reservados</footer>'
        '</article>'
    )
    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one("article")
    snapshot = str(container)

    structured = "Atuação com Python e SQL.\nBenefícios exclusivos: Vale-refeição e plano de saúde"
    result = full_posting_text(container, structured)

    # O container original e seus nós (nav, footer, links) não podem ser mutados.
    assert str(container) == snapshot
    assert container.select_one("nav") is not None
    assert container.select_one("footer") is not None
    assert container.select_one('a[href="https://empresa.test/apply"]') is not None

    # Texto visível estruturado + trecho exclusivo do structured preservados; ruído removido.
    for expected in (
        "Desenvolvedor Backend Júnior",
        "Requisitos",
        "Git",
        "Testes automatizados",
        "Regime",
        "CLT",
        "Salário R$ 5.000",
        "Benefícios exclusivos: Vale-refeição e plano de saúde",
    ):
        assert expected in result
    for noise in ("Menu principal", "window.secret", ".hidden", "Ative JavaScript",
                  "Template oculto", "Ícone decorativo", "Bloco escondido", "Leitor de tela",
                  "Todos os direitos reservados"):
        assert noise not in result
    assert result.count("Atuação com Python e SQL") == 1

    # Container raiz marcado como hidden não vaza texto e usa o fallback estruturado.
    hidden_container = BeautifulSoup('<article hidden><p>Conteúdo oculto</p></article>', "html.parser").select_one("article")
    assert full_posting_text(hidden_container, "Descrição estruturada") == "Descrição estruturada"


def test_fetch_full_description_infojobs_vagascom_host_and_failures(monkeypatch):
    import json
    from bs4 import BeautifulSoup
    from src.collectors import portals
    from src.core.models import JobPosting

    pages = {}

    async def fake_public_page(client, url):
        action = pages[url]
        if isinstance(action, Exception):
            raise action
        final, html = action
        return final, BeautifulSoup(html, "html.parser")

    monkeypatch.setattr(portals, "public_page", fake_public_page)

    ij_url = "https://www.infojobs.com.br/vaga-de-desenvolvedor-junior__123.aspx"
    ij_ld = json.dumps({
        "@type": "JobPosting",
        "title": "Desenvolvedor Júnior - Home Office",
        "description": "<p>Desenvolver APIs em Python.</p>",
        "jobBenefits": "Vale-refeição e plano de saúde",
    })
    pages[ij_url] = (
        ij_url,
        f'<script type="application/ld+json">{ij_ld}</script>'
        '<main><nav>Menu InfoJobs</nav><h1>Desenvolvedor Júnior - Home Office</h1>'
        '<p>Desenvolver APIs em Python.</p><h2>Requisitos</h2><ul><li>SQL</li></ul><footer>Rodapé</footer></main>',
    )
    ij_job = JobPosting(source="infojobs", title="Desenvolvedor Júnior", url=ij_url)
    ij_text = asyncio.run(portals.fetch_full_description(None, ij_job))
    assert "Desenvolver APIs em Python." in ij_text
    assert "SQL" in ij_text
    assert "Vale-refeição e plano de saúde" in ij_text
    assert "Menu InfoJobs" not in ij_text and "Rodapé" not in ij_text

    # Vagas.com sem JSON-LD, com <article> vazio e conteúdo em .job-description__text.
    vc_url = "https://www.vagas.com.br/vagas/v999/desenvolvedor-junior"
    pages[vc_url] = (
        vc_url,
        '<h1>Desenvolvedor Júnior</h1><article></article>'
        '<div class="job-description__text"><h2>Sobre a vaga</h2><p>Atuação 100% remota com Python e Docker.</p></div>',
    )
    vc_job = JobPosting(source="vagascom", title="Desenvolvedor Júnior", url=vc_url)
    vc_text = asyncio.run(portals.fetch_full_description(None, vc_job))
    assert "Sobre a vaga" in vc_text and "Atuação 100% remota com Python e Docker." in vc_text

    # Vagas.com com fallback para [itemprop="description"].
    vc_itemprop_url = "https://www.vagas.com.br/vagas/v998/desenvolvedor-junior"
    pages[vc_itemprop_url] = (
        vc_itemprop_url,
        '<h1>Desenvolvedor Júnior</h1><meta itemprop="description" content="Resumo meta">'
        '<div itemprop="description"><p>Descrição completa via itemprop.</p></div>',
    )
    vc_itemprop_job = JobPosting(source="vagascom", title="Desenvolvedor Júnior", url=vc_itemprop_url)
    assert asyncio.run(portals.fetch_full_description(None, vc_itemprop_job)) == "Descrição completa via itemprop."

    # Página genérica / soft-404 sem título correspondente nem JSON-LD retorna vazio.
    soft_404_url = "https://www.vagas.com.br/vagas/v404/expirada"
    pages[soft_404_url] = (soft_404_url, "<main><h1>Vagas de emprego no Brasil</h1><p>Busque outras vagas</p></main>")
    assert asyncio.run(portals.fetch_full_description(None, JobPosting(source="vagascom", title="Desenvolvedor Júnior", url=soft_404_url))) == ""

    # Bloqueia fonte não suportada, domínio externo e redirecionamento para outro host.
    assert asyncio.run(portals.fetch_full_description(None, JobPosting(source="gupy", title="Dev Jr", url="https://x.gupy.io/jobs/1"))) == ""
    assert asyncio.run(portals.fetch_full_description(None, JobPosting(source="infojobs", title="Dev Jr", url="https://evil.example/vaga"))) == ""
    redir_url = "https://www.infojobs.com.br/vaga-de-dev__555.aspx"
    pages[redir_url] = ("https://accounts.other.example/login", "<main><h1>Desenvolvedor Júnior</h1><p>Login</p></main>")
    assert asyncio.run(portals.fetch_full_description(None, JobPosting(source="infojobs", title="Desenvolvedor Júnior", url=redir_url))) == ""

    # Falhas de rede e timeout retornam vazio sem interromper a coleta.
    err_url = "https://www.infojobs.com.br/vaga-de-dev__500.aspx"
    pages[err_url] = httpx.ConnectError("falha")
    assert asyncio.run(portals.fetch_full_description(None, JobPosting(source="infojobs", title="Dev Jr", url=err_url))) == ""
    timeout_url = "https://www.vagas.com.br/vagas/v504/dev"
    pages[timeout_url] = TimeoutError("tempo esgotado")
    assert asyncio.run(portals.fetch_full_description(None, JobPosting(source="vagascom", title="Dev Jr", url=timeout_url))) == ""


def test_gupy_full_description_preserves_sections_additional_info_and_page_fallback(settings, now, monkeypatch):
    import json
    monkeypatch.setattr(asyncio, "sleep", instant)
    settings.search_terms = ["desenvolvedor"]

    def handler(request):
        if request.url.host == "portal.gupy.io":
            return httpx.Response(200, json={"data": [
                {"name": "Desenvolvedor Jr", "careerPageName": "Alpha", "publishedDate": now.isoformat(),
                 "jobUrl": "https://alpha.gupy.io/jobs/1", "workplaceType": "remote"},
                {"name": "Desenvolvedor Backend Jr", "careerPageName": "Beta", "publishedDate": now.isoformat(),
                 "jobUrl": "https://beta.gupy.io/jobs/2", "workplaceType": "remote"},
            ]})
        if request.url.host == "alpha.gupy.io":
            payload = {"props": {"pageProps": {"job": {
                "description": "<p>Sobre o time de engenharia</p>",
                "responsibilities": "<ul><li>Criar APIs REST</li></ul>",
                "prerequisites": "<p>Python e SQL</p>",
                "relevantExperiences": "<p>Docker como diferencial</p>",
                "additionalInformation": "<p>Gympass e vale-cultura</p>",
            }}}}
            html = (
                f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
                '<main><nav>Navegação</nav><p>Sobre o time de engenharia</p><p>Benefício exclusivo da página</p></main>'
            )
            return httpx.Response(200, text=html)
        # Caso sem description/responsibilities/prerequisites no JSON, mas com additionalInformation e <article>.
        payload = {"props": {"pageProps": {"job": {"additionalInformation": "<p>Horário flexível</p>"}}}}
        return httpx.Response(
            200,
            text=f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
                 '<article><h1>Desenvolvedor Backend Jr</h1><p>Atuação 100% remota com FastAPI</p></article>',
        )

    jobs, source = collect(Gupy, "gupy", settings, now, handler)
    assert source.errors == 0 and len(jobs) == 2

    first, second = jobs
    assert "\n\n" in first.description
    assert "Sobre o time de engenharia" in first.description
    assert "Criar APIs REST" in first.description
    assert "Python e SQL" in first.description
    assert "Docker como diferencial" in first.description
    assert "Benefício exclusivo da página" in first.full_description
    assert "Gympass e vale-cultura" in first.full_description
    assert "Navegação" not in first.full_description

    assert "Atuação 100% remota com FastAPI" in second.full_description
    assert "Horário flexível" in second.full_description
    assert "Atuação 100% remota com FastAPI" in second.description


def test_monitor_parsers_do_not_truncate_long_descriptions():
    from bs4 import BeautifulSoup
    from src.collectors.monitor_parsers import _extrair_cards, _extrair_jsonld, _vc_extrair_cards

    long_tail = "SENTINELA_FINAL_COMPLETA"
    body = ("Requisitos detalhados de desenvolvimento backend com Python, SQL, Git e testes. " * 18) + long_tail
    assert len(body) > 1200

    vc_html = (
        f'<li><a href="/vagas/v12345/desenvolvedor-junior" title="Desenvolvedor Júnior">Desenvolvedor Júnior</a>'
        f'<span>Empresa X</span><span>Júnior/Trainee</span><span>100% Home Office</span>'
        f'<span>Hoje</span><p>{body}</p></li>'
    )
    vc_rows = _vc_extrair_cards(vc_html)
    assert len(vc_rows) == 1
    assert len(vc_rows[0]["description"]) > 1000
    assert long_tail in vc_rows[0]["description"]

    ij_html = (
        f'<div><a href="/vaga-de-desenvolvedor-junior__789.aspx">Desenvolvedor Júnior</a>'
        f'<span>Home Office</span><span>Hoje</span><span>Sem experiência</span><p>{body}</p></div>'
    )
    ij_rows = _extrair_cards(BeautifulSoup(ij_html, "html.parser"), "Brasil")
    assert len(ij_rows) == 1
    assert len(ij_rows[0]["description"]) > 1000
    assert long_tail in ij_rows[0]["description"]

    ij_ld = (
        '<script type="application/ld+json">'
        '{"@type":"JobPosting","title":"Desenvolvedor Júnior","url":"/vaga-de-dev__790.aspx",'
        f'"datePosted":"2026-11-25","description":"<p>{body}</p>"}}'
        '</script>'
    )
    ij_ld_rows = _extrair_jsonld(BeautifulSoup(ij_ld, "html.parser"))
    assert len(ij_ld_rows) == 1
    assert len(ij_ld_rows[0]["description"]) > 1000
    assert long_tail in ij_ld_rows[0]["description"]


def test_amazon_himalayas_programathor_nube_github_web_and_google_forms_full_descriptions(settings, now, monkeypatch):
    import json
    from bs4 import BeautifulSoup
    from src.collectors.careers import Amazon, Himalayas, ProgramaThor
    from src.collectors.google_forms import inspect_page
    from src.collectors.web import web_posting

    monkeypatch.setattr(asyncio, "sleep", instant)

    # Amazon: omite cabeçalhos vazios, usa description_short como fallback e separa seções com \n\n.
    def amazon_handler(request):
        return httpx.Response(200, json={"jobs": [
            {"title": "Software Development Engineer I", "location": "Virtual, BRA",
             "posted_date": "November 25, 2026", "job_path": "/en/jobs/1/sde",
             "description_short": "<p>Resumo da vaga AWS</p>", "basic_qualifications": "<p>Python</p>"},
            {"title": "ML Engineer I", "location": "Virtual, BRA",
             "posted_date": "November 25, 2026", "job_path": "/en/jobs/2/ml",
             "description": "<p>Atuação em ML</p>", "basic_qualifications": "<p>Python</p>",
             "preferred_qualifications": "<p>PyTorch</p>"},
        ]})

    amazon_jobs, _ = collect(Amazon, "amazon", settings, now, amazon_handler)
    assert amazon_jobs[0].description == "Resumo da vaga AWS\n\nBasic qualifications\nPython"
    assert "Preferred qualifications" not in amazon_jobs[0].description
    assert "Basic qualifications\nPython\n\nPreferred qualifications\nPyTorch" in amazon_jobs[1].description

    # Himalayas: usa excerpt quando description não vier na resposta.
    def himalayas_handler(request):
        return httpx.Response(200, json={"jobs": [{
            "title": "Junior Developer", "applicationLink": "https://himalayas.app/companies/acme/jobs/1",
            "pubDate": int(now.timestamp()), "excerpt": "<p>Remote Python engineer role</p>",
        }]})

    him_jobs, _ = collect(Himalayas, "himalayas", settings, now, himalayas_handler)
    assert him_jobs[0].description == "Remote Python engineer role"

    # ProgramaThor: captura .wrapper-content-job-show + campos complementares do JSON-LD.
    def pthor_handler(request):
        if "/jobs-city/remoto" in request.url.path:
            return httpx.Response(200, html='<a href="/jobs/10-dev-junior">Dev Júnior</a>')
        payload = {
            "@type": "JobPosting", "title": "Dev Júnior",
            "description": "<p>Desenvolvimento com Python</p>",
            "jobBenefits": "Vale-alimentação e horário flexível",
            "datePosted": now.date().isoformat(),
            "hiringOrganization": {"name": "ThorCorp"},
            "jobLocationType": "TELECOMMUTE",
        }
        return httpx.Response(
            200,
            html=f'<script type="application/ld+json">{json.dumps(payload)}</script>'
                 '<div class="wrapper-content-job-show"><h2>Diferenciais</h2><p>FastAPI e Docker</p></div>',
        )

    pthor_jobs, _ = collect(ProgramaThor, "programathor", settings, now, pthor_handler)
    assert "FastAPI e Docker" in pthor_jobs[0].full_description
    assert "Desenvolvimento com Python" in pthor_jobs[0].full_description
    assert "Vale-alimentação e horário flexível" in pthor_jobs[0].full_description

    # Nube: lê titulo, valor, texto, lista e observacoes com quebras de seção legíveis.
    nube_url = "https://www.nube.com.br/detalhes-vaga/55/vaga-de-estagio-em-desenvolvimento-de-software-curitiba-pr-bolsa-de-1800-mais-beneficios"
    def nube_handler(request):
        if request.url.path.endswith(".xml"):
            return httpx.Response(200, text=f"<urlset><url><loc>{nube_url}</loc></url></urlset>")
        return httpx.Response(200, json={"param": {
            "requisito": {"linhas": {
                "atividades": {"mostrar": 1, "titulo": "Atividades", "texto": "<p>APIs Python</p>"},
                "beneficios": {"mostrar": 1, "titulo": "Benefícios", "valor": "Vale-transporte",
                               "lista": [{"nome": "Seguro de vida"}, "Recesso remunerado"]},
                "oculto": {"mostrar": 0, "texto": "Interno"},
            }},
            "observacoes": "<p>100% remoto</p>",
        }})

    nube_jobs, _ = collect(Nube, "nube", settings, now, nube_handler, last=now)
    assert "Atividades: APIs Python" in nube_jobs[0].description
    assert "Benefícios\nVale-transporte\nSeguro de vida\nRecesso remunerado" in nube_jobs[0].description
    assert "100% remoto" in nube_jobs[0].description
    assert "Interno" not in nube_jobs[0].description

    # GitHub: remove comentários HTML de template em full_description preservando body original.
    settings.github_repos = ["org/vagas"]
    def gh_handler(request):
        if request.url.path == "/search/issues":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json=[{
            "title": "[Remoto] Dev Jr na Acme",
            "html_url": "https://github.com/org/vagas/issues/99",
            "created_at": now.isoformat(),
            "body": "<!-- Instruções do template -->\n\n## Requisitos\nPython e SQL",
            "labels": [{"name": "Júnior"}],
        }])

    gh_jobs, _ = collect(Github, "github", settings, now, gh_handler)
    assert "<!-- Instruções do template -->" in gh_jobs[0].description
    assert "<!--" not in gh_jobs[0].full_description
    assert "## Requisitos\nPython e SQL" == gh_jobs[0].full_description

    # Web: full_posting_text não muta container antes de linked_application e inclui campos extras do JSON-LD.
    ctx = Context(settings, now, 36, None, set(), None)
    web_html = (
        '<article><nav>Menu</nav><h1>Desenvolvedor Python Júnior</h1>'
        '<p>Publicado em 2026-11-25</p><p>Trabalho 100% remoto com Python e SQL.</p>'
        '<a href="https://empresa.test/candidatar">Candidate-se</a><footer>Rodapé</footer></article>'
    )
    web_job = web_posting("https://empresa.test/vagas/1", BeautifulSoup(web_html, "html.parser"), ctx)
    assert web_job is not None
    assert web_job.application_url == "https://empresa.test/candidatar"
    assert "Trabalho 100% remoto com Python e SQL." in web_job.full_description
    assert "Menu" not in web_job.full_description and "Rodapé" not in web_job.full_description

    # Google Forms: mantém tags inline na mesma linha e preserva texto completo do cabeçalho em full_description.
    form_html = (
        '<h1>Vaga Desenvolvedor Júnior</h1>'
        '<div class="cBGGJ">Buscamos dev <b>Python</b> e <b>SQL</b>.<br>Trabalho 100% remoto.<br>Quer crescer conosco?</div>'
        '<form action="/forms/d/e/form123/formResponse">Currículo</form>'
    )
    inspection = inspect_page("https://docs.google.com/forms/d/e/form123/viewform",
                              BeautifulSoup(form_html, "html.parser"), settings.roles, now)
    assert inspection.job_opening
    assert "Buscamos dev Python e SQL ." in inspection.full_description
    assert "Quer crescer conosco?" in inspection.full_description
    assert "Quer crescer conosco?" not in inspection.details.description


def test_hunt_enriches_caches_and_preserves_full_description_on_rerun_dry_and_failure(tmp_path, settings, job, monkeypatch):
    from contextlib import closing
    from datetime import datetime, timezone
    from io import StringIO
    from rich.console import Console
    from src.collectors.base import BaseCollector
    from src.collectors.google_forms import FormInspection
    from src.core import hunt as runner
    from src.core.models import FormDetails, JobPosting
    from src.storage.repository import Repository

    now = datetime.now(timezone.utc)
    ij_url = "https://www.infojobs.com.br/vaga-de-dev-junior__321.aspx"
    gupy_url = "https://exemplo.gupy.io/jobs/77"
    state = {
        "ij_summary": "Resumo inicial com Python, Git e SQL. 100% remoto.",
        "ij_fetch": "Descrição completa do InfoJobs com benefícios e requisitos.",
        "gupy_full": "Descrição completa da Gupy com informações adicionais.",
        "calls": 0,
    }

    class FakeBoard(BaseCollector):
        def queries(self):
            return ["q1", "q2"] if self.name == "infojobs" else ["dev"]

        async def fetch(self, query):
            if self.name == "infojobs":
                yield job.model_copy(update={
                    "source": "infojobs", "url": ij_url, "published_at": now,
                    "description": state["ij_summary"], "full_description": "",
                })
            else:
                yield job.model_copy(update={
                    "source": "gupy", "url": gupy_url, "title": "Desenvolvedor Backend Júnior",
                    "published_at": now, "full_description": state["gupy_full"],
                })

    async def fake_fetch_full(client, item):
        state["calls"] += 1
        return state["ij_fetch"]

    monkeypatch.setattr(runner, "COLLECTORS", {"infojobs": FakeBoard, "gupy": FakeBoard})
    monkeypatch.setattr(runner, "fetch_full_description", fake_fetch_full)
    settings.sources = ["infojobs", "gupy"]
    settings.min_score = 0
    db_path = tmp_path / "hunt_full.db"

    def run(dry):
        repo = Repository(db_path, preview=dry)
        with closing(repo.db):
            assert asyncio.run(runner.hunt(settings, repo, 24, dry, True, Console(file=StringIO()), extend_forms=False)) == 0
            return {r["url"]: JobPosting.model_validate_json(r["posting"]).full_description for r in repo.latest()}

    # 1) Coleta normal: busca InfoJobs 1 única vez (mesmo aparecendo em 2 queries) e salva Gupy.
    first = run(False)
    assert state["calls"] == 1
    assert first[ij_url] == state["ij_fetch"]
    assert first[gupy_url] == state["gupy_full"]

    # 2) Reexecução sem mudança no resumo: reutiliza cache do banco sem novo HTTP; Gupy sem detalhe preserva texto salvo.
    state["gupy_full"] = ""
    second = run(False)
    assert state["calls"] == 1
    assert second[ij_url] == state["ij_fetch"]
    assert second[gupy_url] == "Descrição completa da Gupy com informações adicionais."

    # 3) Prévia (dry=True): não chama fetch_full_description e preserva full_description salvo.
    state["ij_summary"] = "Resumo alterado com Python, Git e SQL. 100% remoto."
    preview = run(True)
    assert state["calls"] == 1
    assert preview[ij_url] == state["ij_fetch"]

    # 4) Reexecução com resumo alterado e falha parcial no fetch_full_description: mantém texto anterior.
    state["ij_fetch"] = ""
    fourth = run(False)
    assert state["calls"] == 2
    assert fourth[ij_url] == "Descrição completa do InfoJobs com benefícios e requisitos."

    # 5) verify_form atualiza full_description em formulário direto e anexa seção em formulário vinculado.
    direct_url = "https://docs.google.com/forms/d/e/direct1/viewform"
    linked_url = "https://docs.google.com/forms/d/e/linked1/viewform"
    form_responses = {
        direct_url: FormInspection(direct_url, "open", FormDetails(title="Dev Jr", description="100% remoto"),
                                   job_opening=True, recruitment=True, full_description="Dev Jr\n\nDescrição completa do formulário direto"),
        linked_url: FormInspection(linked_url, "open", FormDetails(title="Dev Jr", description="100% remoto"),
                                   job_opening=True, recruitment=True, full_description="Dev Jr\n\nDetalhes completos no formulário"),
    }
    async def fake_read_form(client, url, roles):
        return form_responses[url]

    monkeypatch.setattr(runner, "read_form", fake_read_form)
    ctx = Context(settings, now, 24, None, set(), None)
    with closing((repo := Repository(tmp_path / "forms.db")).db):
        direct_job = JobPosting(source="web", title="Dev Jr", url=direct_url, form_url=direct_url,
                                description="100% remoto", precision="first_seen")
        asyncio.run(runner.verify_form(direct_job, ctx, {}, repo))
        assert direct_job.full_description == "Dev Jr\n\nDescrição completa do formulário direto"

        linked_job = JobPosting(source="github", title="Dev Jr", url="https://github.com/a/b/issues/1",
                                form_url=linked_url, description="Vaga aberta. Inscreva-se: " + linked_url,
                                published_at=now, precision="timestamp")
        asyncio.run(runner.verify_form(linked_job, ctx, {}, repo))
        assert "Vaga aberta." in linked_job.full_description
        assert "Detalhes completos no formulário" in linked_job.full_description
        # Reexecutar verify_form é idempotente e não duplica a seção do formulário.
        before_recheck = linked_job.full_description
        asyncio.run(runner.verify_form(linked_job, ctx, {}, repo))
        assert linked_job.full_description == before_recheck
