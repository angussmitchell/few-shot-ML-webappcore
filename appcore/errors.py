"""Errors the HTTP handlers turn into responses."""
from __future__ import annotations


class ValidationError(ValueError):
    """Bad input from the client: answered with 400 and the message."""
