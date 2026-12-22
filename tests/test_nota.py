import asyncio
import json
from datetime import date

import httpx

from hermes.canal import ScoreLLM, as_row
from hermes.discord import card_embed
from hermes.models import JobPosting
from hermes.scoring import FatalScoringError, Score, WorkersScorer

VAGA = JobPosting(source="gupy", external_id="1", title="Estágio Dev", company="Acme",
                  url="https://acme.gupy.io/job/1")
NOTA = {"score": 72, "recomendacao": "talvez", "nivel_detectado": "estagio",
        "modelo_trabalho": "remoto", "motivos": ["motivo privado"], "alertas": []}


def workers(handler):
    client = httpx.Client(base_url="https://cf.test/ai/run/", transport=httpx.MockTransport(handler))
    return WorkersScorer(client, "@cf/meta/modelo", "perfil")


def test_workers_le_resposta_em_objeto_ou_texto():
    row = {"title": "t", "company": "c", "location": None, "source": "gupy", "description": None}
    for response in (NOTA, json.dumps(NOTA)):
        scorer = workers(lambda r: httpx.Response(200, json={"result": {"response": response}}))
        assert scorer.score(row, []).score == 72


def test_card_mostra_so_o_numero():
    row = as_row(VAGA) | {"score": 72}
    text = card_embed(row)["description"]
    assert "Nota 72" in text and "motivo" not in text


class Falso:
    def __init__(self, erro=None):
        self.chamadas, self.erro = 0, erro

    def score(self, row, decisions):
        self.chamadas += 1
        if self.erro:
            raise self.erro
        return Score(**NOTA)


def test_nota_respeita_teto_e_guarda_a_do_dia():
    falso = Falso()
    notas = ScoreLLM(falso, 1, lambda: date(2026, 12, 22))
    outra = JobPosting(source="gupy", external_id="2", title="Outra", company="B", url="https://b.io")
    assert asyncio.run(notas.score(VAGA)) == 72
    assert asyncio.run(notas.score(VAGA)) == 72
    assert asyncio.run(notas.score(outra)) is None
    assert falso.chamadas == 1


def test_erro_fatal_desliga_ate_amanha():
    falso = Falso(FatalScoringError("cota"))
    notas = ScoreLLM(falso, 10, lambda: date(2026, 12, 22))
    assert asyncio.run(notas.score(VAGA)) is None
    assert asyncio.run(notas.score(VAGA)) is None
    assert falso.chamadas == 1


def test_nota_por_area_sem_o_perfil_no_prompt():
    enviado = []

    def handler(request):
        enviado.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"response": {"Dados": 80, "Dev": 30}}})

    notas = ScoreLLM(workers(handler), 5, lambda: date(2026, 12, 22), {"Dados": "sql", "Dev": "java"})
    got = asyncio.run(notas.score(VAGA))
    assert got == {"Dados": 80, "Dev": 30}
    assert "PERFIL" not in enviado[0]["messages"][0]["content"]
    assert "**Dados 80** · **Dev 30**" in card_embed(as_row(VAGA) | {"areas": got})["description"]
