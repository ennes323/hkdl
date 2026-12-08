"""Failures that the CLI translates into exit codes at its process boundary."""

from __future__ import annotations


class HkdlError(Exception):
    exit_code = 6


class InvalidInput(HkdlError):
    exit_code = 3


class NotFound(HkdlError):
    exit_code = 4


class Conflict(HkdlError):
    exit_code = 5
