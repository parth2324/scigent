"""Credential Pool — tool credential resolution.

MVP: env-var-only resolver; we read from the environment with a documented stub so
callers' signatures don't change if a secrets store lands. No model
role needs a credential from here (X1: subscription only).
"""

from scigent.credentials.resolve import CredentialNotFound

__all__ = ["CredentialNotFound"]
