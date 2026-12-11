"""Validador de contratos: subconjunto de JSON Schema, sem dependência
externa.

Suporta: type (object/array/string/number/integer/boolean), required,
properties, additionalProperties=false, enum, minimum, minLength,
items, format=date-time (verificação leve). Qualquer violação levanta
`ErroContrato` com a lista completa de problemas — é isso que faz o
teste de contrato quebrar quando um serviço muda o formato sem avisar.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

RAIZ_CONTRATOS = Path(__file__).resolve().parents[2] / "contracts"


class ErroContrato(Exception):
    def __init__(self, problemas: list[str]):
        super().__init__("; ".join(problemas))
        self.problemas = problemas


def carregar_contrato(nome: str, versao: str = "v1") -> dict:
    caminho = RAIZ_CONTRATOS / versao / f"{nome}.json"
    with open(caminho, encoding="utf-8") as f:
        return json.load(f)


_TIPOS = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
}


def _tipo_ok(valor, tipo: str) -> bool:
    if tipo == "integer":
        return isinstance(valor, int) and not isinstance(valor, bool)
    if tipo == "number":
        return (isinstance(valor, (int, float)) and not isinstance(valor, bool))
    esperado = _TIPOS.get(tipo)
    if esperado is None:
        return True
    if tipo == "boolean":
        return isinstance(valor, bool)
    return isinstance(valor, esperado)


def _validar(valor, schema: dict, caminho: str, problemas: list[str]) -> None:
    tipo = schema.get("type")
    if tipo and not _tipo_ok(valor, tipo):
        problemas.append(f"{caminho}: esperado {tipo}, recebido {type(valor).__name__}")
        return

    if "enum" in schema and valor not in schema["enum"]:
        problemas.append(f"{caminho}: valor {valor!r} fora do enum {schema['enum']}")

    if isinstance(valor, str):
        if "minLength" in schema and len(valor) < schema["minLength"]:
            problemas.append(f"{caminho}: texto curto demais (mínimo {schema['minLength']})")
        if schema.get("format") == "date-time":
            if not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", valor):
                problemas.append(f"{caminho}: não é date-time ISO-8601")

    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        if "minimum" in schema and valor < schema["minimum"]:
            problemas.append(f"{caminho}: {valor} abaixo do mínimo {schema['minimum']}")
        if "exclusiveMinimum" in schema and valor <= schema["exclusiveMinimum"]:
            problemas.append(
                f"{caminho}: {valor} deve ser maior que {schema['exclusiveMinimum']}"
            )

    if isinstance(valor, dict):
        propriedades = schema.get("properties", {})
        for obrigatorio in schema.get("required", []):
            if obrigatorio not in valor:
                problemas.append(f"{caminho}: campo obrigatório ausente: '{obrigatorio}'")
        if schema.get("additionalProperties") is False:
            for chave in valor:
                if chave not in propriedades:
                    problemas.append(f"{caminho}: campo não previsto no contrato: '{chave}'")
        for chave, subschema in propriedades.items():
            if chave in valor:
                _validar(valor[chave], subschema, f"{caminho}.{chave}", problemas)

    if isinstance(valor, list) and "items" in schema:
        for i, item in enumerate(valor):
            _validar(item, schema["items"], f"{caminho}[{i}]", problemas)


def validar(payload, schema: dict) -> None:
    """Levanta ErroContrato se o payload violar o contrato."""
    problemas: list[str] = []
    _validar(payload, schema, "$", problemas)
    if problemas:
        raise ErroContrato(problemas)


def validar_evento(evento: dict) -> None:
    """Valida um evento pelo seu tipo, usando o contrato v1 correspondente."""
    tipo = evento.get("tipo")
    if not tipo:
        raise ErroContrato(["$: evento sem campo 'tipo'"])
    nome = "evento-" + tipo.lower().replace("_", "-")
    validar(evento, carregar_contrato(nome))
