"""Описание инструментов для Claude в одном формате (все поля обязательны).

Строгая схема (strict) гарантирует точные аргументы, но у Claude не больше STRICT_LIMIT строгих инструментов
в одном запросе — поэтому строгими делаем только те, что что-то меняют или тратят деньги, а инструменты
«только посмотреть» — обычными (их аргументы обработчики читают с запасными значениями).
"""

from typing import Any

STRICT_LIMIT = 20


def tool(name: str, description: str, properties: dict[str, Any], strict: bool = True) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "strict": strict,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }
