"""Validación de los campos que comparten los mensajes MQTT de entrada."""
from __future__ import annotations

import math


def text_id(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} debe ser texto no vacio")
    return value.strip()


def tag_id(value: object) -> str:
    tag = text_id(value, "tag")
    if not tag.isprintable() or any(character in tag for character in "+#/"):
        raise ValueError("tag no puede contener +, #, / ni caracteres de control")
    return tag


def finite_number(value: object, name: str, *, positive: bool = False) -> float:
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError(f"{name} no es valido")
    return result
