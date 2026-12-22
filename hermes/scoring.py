"""Nota de compatibilidade vaga × perfil, com um LLM (OpenAI ou Gemini).

O rubric segue a ideia do career-ops (github.com/career-ops-hq/career-ops):
avaliar contra o perfil real, dizer "não aplique" sem rodeio e marcar vaga
fantasma. As últimas decisões do Gabriel entram como exemplo, para a nota se
calibrar pelo gosto dele sem precisar de memória externa.
"""

import html
import re
from typing import Literal

from pydantic import BaseModel, Field, create_model

MAX_DESCRIPTION = 6000  # caracteres; descrição maior é quase sempre benefício e boilerplate

INSTRUCTIONS = """\
Você avalia vagas de emprego para um candidato específico. O perfil dele vem abaixo,
seguido de decisões recentes que ele mesmo tomou sobre outras vagas.

Dê uma nota de 0 a 100 para o quanto vale a pena ele se candidatar:
- 80+: encaixe forte no nível, na área e nas condições; aplicar.
- 60-79: encaixe razoável com alguma ressalva.
- abaixo de 60: não vale o tempo (nível acima do dele, área diferente, condição que ele recusa).

Regras:
- O nível real vem do texto da vaga (requisitos, anos de experiência), não do rótulo.
  "Júnior" pedindo 3 anos de experiência é pleno.
- Use as decisões anteriores dele como sinal do que ele aprova e do que descarta.
- Não invente requisitos nem qualidades que não estão no texto.
- Marque em alertas: vaga fantasma ou banco de talentos, vaga só para um público do qual
  ele não faz parte, prazo vencendo, e qualquer pedido que ele não cumpre.
- Motivos e alertas curtos, em português, no máximo 3 de cada.

PERFIL:
{profile}

DECISÕES RECENTES DELE:
{examples}
"""


class FatalScoringError(RuntimeError):
    """Erro que vale para todas as vagas (sem crédito, chave inválida, cota): parar a rodada."""


class Score(BaseModel):
    score: int = Field(ge=0, le=100)
    recomendacao: Literal["aplicar", "talvez", "nao_aplicar"]
    nivel_detectado: Literal["estagio", "junior", "pleno", "senior", "indefinido"]
    modelo_trabalho: Literal["presencial", "hibrido", "remoto", "indefinido"]
    motivos: list[str]
    alertas: list[str]


# Nível das vagas que as regras de filters.py não resolveram (modo canal). Prompt e
# entrada curtos de propósito: várias vagas numa chamada, só o trecho dos requisitos.
LEVEL_INSTRUCTIONS = """\
Classifique o nível de cada vaga de emprego abaixo pelo título e pelos requisitos.
- estagio: estágio. aprendiz: jovem aprendiz. trainee: programa de trainee.
- junior: até 1 ano de experiência ou início de carreira.
- pleno: 2 a 3 anos de experiência ou atuação com autonomia.
- senior: 4 anos ou mais, liderança técnica ou referência no time.
- indefinido: o texto não dá pistas suficientes. Não chute.
Responda uma entrada por vaga, com o número dela entre colchetes.
"""
EXCERPT = 1200  # caracteres por vaga; o bastante para a seção de requisitos
# Onde começa a seção de requisitos. A Gupy cola os blocos ("...missãoRequisitos"),
# então sem \b.
REQUIREMENTS = re.compile(
    r"requisitos|qualifica[cç][oõ]es|o que (?:esperamos|buscamos|procuramos)|requirements"
    r"|qualifications",
    re.IGNORECASE,
)


def requirements_excerpt(description: str | None) -> str:
    """O trecho da descrição que diz o nível: a partir dos requisitos, se acha."""
    if not description:
        return "(sem descrição)"
    text = html.unescape(description)
    m = REQUIREMENTS.search(text)
    start = m.start() if m else 0
    return " ".join(text[start:start + EXCERPT].split())


class LevelGuess(BaseModel):
    vaga: int
    nivel: Literal["estagio", "aprendiz", "trainee", "junior", "pleno", "senior", "indefinido"]


class LevelBatch(BaseModel):
    vagas: list[LevelGuess]


AREA_INSTRUCTIONS = """\
Você avalia uma vaga para um grupo de amigos que procura emprego em tecnologia.
Dê uma nota de 0 a 100 para cada área abaixo: o quanto a vaga combina com as
atividades e as ferramentas daquele perfil.
- 80+: o trabalho do dia a dia é dessa área.
- 50-79: tem bastante dessa área, mas não é o centro da vaga.
- abaixo de 50: pouco ou nada a ver. Vaga que não é de tecnologia fica abaixo de 20.
Julgue pelo texto da vaga, não só pelo título. Não baixe a nota por nível
(estágio, júnior, pleno) nem por local: isso o grupo vê no card.

ÁREAS:
{areas}
"""


def area_schema(areas: dict[str, str]) -> type[BaseModel]:
    """Um campo inteiro de 0 a 100 por área configurada."""
    return create_model("AreaScores", **{name: (int, Field(ge=0, le=100)) for name in areas})


def format_job(row) -> str:
    desc = (row["description"] or "(sem descrição)")[:MAX_DESCRIPTION]
    return (
        f"Título: {row['title']}\nEmpresa: {row['company']}\n"
        f"Local: {row['location'] or 'não informado'}\nFonte: {row['source']}\n\n{desc}"
    )


def format_examples(decisions) -> str:
    if not decisions:
        return "(nenhuma ainda)"
    return "\n".join(
        f"- {d['decision'].upper()}: {d['title']} — {d['company']} ({d['location'] or '?'})"
        for d in decisions
    )


class Scorer:
    """Monta o prompt e valida a resposta. Cada provedor só implementa _generate."""

    def __init__(self, client, model: str, profile: str):
        self._client = client
        self._model = model
        self._profile = profile

    def score(self, row, decisions) -> Score:
        instructions = INSTRUCTIONS.format(
            profile=self._profile, examples=format_examples(decisions)
        )
        return self.ask(instructions, format_job(row), Score)

    def areas(self, row, areas: dict[str, str]) -> dict[str, int]:
        instructions = AREA_INSTRUCTIONS.format(
            areas="\n".join(f"- {name}: {text}" for name, text in areas.items())
        )
        return self.ask(instructions, format_job(row), area_schema(areas)).model_dump()

    def levels(self, jobs: list[tuple[str, str | None]]) -> list[str | None]:
        """O nível de cada (título, descrição), numa chamada só. None = indefinido."""
        text = "\n\n".join(f"[{i}] {title}\n{requirements_excerpt(desc)}"
                           for i, (title, desc) in enumerate(jobs, 1))
        got = {g.vaga: g.nivel for g in self.ask(LEVEL_INSTRUCTIONS, text, LevelBatch).vagas}
        return [None if got.get(i, "indefinido") == "indefinido" else got[i]
                for i in range(1, len(jobs) + 1)]

    def ask(self, instructions: str, text: str, schema: type[BaseModel]):
        """Uma chamada com saída estruturada no formato `schema` (nota, e-mail…)."""
        try:
            result = self._generate(instructions, text, schema)
        except Exception as exc:
            if self._is_fatal(exc):
                raise FatalScoringError(getattr(exc, "message", None) or str(exc)) from exc
            raise
        if result is None:
            raise ValueError("resposta sem JSON válido")
        return result

    def _generate(self, instructions: str, text: str, schema: type[BaseModel]):
        raise NotImplementedError

    def _is_fatal(self, exc: Exception) -> bool:
        return False


class OpenAIScorer(Scorer):
    def _generate(self, instructions, text, schema):
        resp = self._client.responses.parse(
            model=self._model,
            instructions=instructions,
            input=text,
            text_format=schema,
            store=False,  # a OpenAI não guarda as vagas nem o perfil
        )
        return resp.output_parsed

    def _is_fatal(self, exc):
        import openai

        if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
            return True
        return isinstance(exc, openai.RateLimitError) and (
            getattr(exc, "code", None) in ("insufficient_quota", "credit_balance_exhausted")
            or "insufficient_quota" in str(exc)
        )


class GeminiScorer(Scorer):
    def __init__(self, client, model: str, profile: str, fallback: str | None = None):
        super().__init__(client, model, profile)
        self._fallback = fallback

    def _generate(self, instructions, text, schema):
        from google.genai import errors

        try:
            return self._call(self._model, instructions, text, schema)
        except errors.ServerError as exc:
            # 503 "high demand" acontece em horário de pico; o modelo reserva costuma estar livre
            if not self._fallback or getattr(exc, "code", None) not in (500, 503):
                raise
            return self._call(self._fallback, instructions, text, schema)

    def _call(self, model, instructions, text, schema):
        from google.genai import types

        resp = self._client.models.generate_content(
            model=model,
            contents=text,
            config=types.GenerateContentConfig(
                system_instruction=instructions,
                response_mime_type="application/json",
                response_schema=schema,
                # a nota não usa ferramentas; sem isso o SDK avisa a cada chamada
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            ),
        )
        return resp.parsed

    def _is_fatal(self, exc):
        from google.genai import errors

        # 401/403: chave inválida ou API desligada. 429: cota ou crédito — as próximas
        # vagas bateriam no mesmo limite, então a rodada para e tenta na próxima.
        return isinstance(exc, errors.ClientError) and getattr(exc, "code", None) in (401, 403, 429)


class WorkersScorer(Scorer):
    """Cloudflare Workers AI pela API REST, com saída em JSON (`response_format`)."""

    def _generate(self, instructions, text, schema):
        resp = self._client.post(self._model, json={
            "messages": [{"role": "system", "content": instructions},
                         {"role": "user", "content": text}],
            "response_format": {"type": "json_schema", "json_schema": schema.model_json_schema()},
            "max_tokens": 800,
            "temperature": 0,
        })
        resp.raise_for_status()
        result = resp.json()["result"]
        found = result.get("response")
        if found is None:
            found = result["choices"][0]["message"]["content"]
        if isinstance(found, str):
            return schema.model_validate_json(found)
        return schema.model_validate(found)

    def _is_fatal(self, exc):
        import httpx

        # token inválido, sem permissão ou cota do dia esgotada
        return (isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code in (401, 403, 429))


def make_scorer(
    provider: str, api_key: str, model: str, profile: str, fallback: str | None = None,
    account_id: str | None = None,
) -> Scorer:
    if provider == "workers":
        import httpx

        if not account_id:
            raise ValueError("falta CLOUDFLARE_ACCOUNT_ID")
        client = httpx.Client(
            base_url=f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/",
            headers={"Authorization": f"Bearer {api_key}"}, timeout=120,
        )
        return WorkersScorer(client, model, profile)
    if provider == "openai":
        from openai import OpenAI

        return OpenAIScorer(OpenAI(api_key=api_key), model, profile)
    if provider == "gemini":
        from google import genai

        return GeminiScorer(genai.Client(api_key=api_key), model, profile, fallback)
    raise ValueError(f"provedor de LLM desconhecido: {provider!r}")
