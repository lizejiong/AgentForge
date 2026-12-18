"""Validation of shell-free command configuration."""

from typing import Annotated

from pydantic import AfterValidator


def validate_argv(argv: list[str]) -> list[str]:
    if not argv or not argv[0].strip():
        raise ValueError("argv must start with an executable")
    if any("\0" in argument for argument in argv):
        raise ValueError("argv arguments cannot contain NUL")
    return argv


Argv = Annotated[list[str], AfterValidator(validate_argv)]
