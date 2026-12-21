"""Identidade AWS PRÓPRIA do CentralOps: quem assume os papéis dos clientes.

No modo papel (AssumeRole + External ID), o cliente cria na conta dele um papel
só-leitura cuja trust policy confia num principal do CentralOps. Este módulo diz
QUAL é esse principal e com que credencial o servidor fala com a STS:

1. **Salva pela UI** (``aws_collector_identity``, linha id=1): Access Key ID +
   Secret Access Key de um usuário IAM dedicado, com a secret cifrada. É o
   caminho para quem roda o CentralOps fora da AWS (Railway, VPS, on-prem).
2. **Ambiente do servidor**: sem linha salva, vale a cadeia padrão do SDK
   (variáveis ``AWS_*``, perfil, IRSA, task role do ECS, instance profile), que
   era o único caminho antes desta tela. Quem roda na AWS deve preferir este:
   não existe chave de longa duração para vazar.

A identidade é POR DEPLOY, não por organização: todos os clientes confiam no
mesmo principal, e o External ID de cada org é o que os separa.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SOURCE_DATABASE = "database"
SOURCE_ENVIRONMENT = "environment"
SOURCE_NONE = "none"

#: Nome do papel que o template CloudFormation cria por padrão. As contas
#: filhas do modo AWS Organization reaproveitam o mesmo nome em cada conta.
DEFAULT_ROLE_NAME = "CentralOpsReadOnly"

#: Access Key ID: prefixo de 4 letras + 16 caracteres. ``AKIA`` é chave de
#: usuário IAM (longa duração); ``ASIA`` é temporária e exige session token.
_ACCESS_KEY_RE = re.compile(r"^(AKIA|ASIA)[A-Z0-9]{16}$")
_SECRET_RE = re.compile(r"^[A-Za-z0-9/+=]{40}$")
#: Principal que a trust policy do cliente aceita: usuário ou papel IAM, com path.
_PRINCIPAL_RE = re.compile(
    r"^arn:(aws(?:-[a-z]+)*):iam::(\d{12}):(?:user|role)/[\w+=,.@/-]{1,512}$"
)
_ROOT_RE = re.compile(r"^arn:aws(?:-[a-z]+)*:iam::\d{12}:root$")
_ARN_PARTITION_RE = re.compile(r"^arn:(aws(?:-[a-z]+)*):")


class IdentityInputError(ValueError):
    """Valor digitado inválido, com o campo a apontar na tela."""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field = field_name
        self.message = message


class IdentityUnavailable(RuntimeError):
    """A identidade salva existe mas não pode ser usada (ex.: não decifra)."""


def validate_access_key_id(value: Optional[str]) -> str:
    v = (value or "").strip()
    if not v:
        raise IdentityInputError("access_key_id", "Informe o Access Key ID do usuário IAM.")
    if not _ACCESS_KEY_RE.match(v):
        raise IdentityInputError(
            "access_key_id",
            "Access Key ID inválido: são 20 caracteres que começam com AKIA.",
        )
    if v.startswith("ASIA"):
        raise IdentityInputError(
            "access_key_id",
            "Esta é uma chave temporária (ASIA…): ela expira e exige session token. "
            "Crie uma chave de acesso de usuário IAM (AKIA…).",
        )
    return v


def validate_secret(value: Optional[str]) -> str:
    v = (value or "").strip()
    if not v:
        raise IdentityInputError("secret_access_key", "Informe a Secret Access Key da chave.")
    if not _SECRET_RE.match(v):
        raise IdentityInputError(
            "secret_access_key",
            "Secret Access Key inválida: são 40 caracteres (letras, números, / e +).",
        )
    return v


def validate_principal_arn(value: Optional[str]) -> Optional[str]:
    v = (value or "").strip()
    if not v:
        return None
    if not _PRINCIPAL_RE.match(v):
        raise IdentityInputError(
            "principal_arn_override",
            "ARN inválido: use arn:aws:iam::<conta>:user/<nome> ou arn:aws:iam::<conta>:role/<nome>.",
        )
    return v


def principal_account(arn: Optional[str]) -> Optional[str]:
    m = _PRINCIPAL_RE.match((arn or "").strip())
    return m.group(2) if m else None


def is_root_arn(arn: Optional[str]) -> bool:
    return bool(arn) and _ROOT_RE.match(arn.strip()) is not None


def partition_of(arn: Optional[str]) -> str:
    m = _ARN_PARTITION_RE.match(arn or "")
    return m.group(1) if m else "aws"


def mask_access_key_id(value: Optional[str]) -> Optional[str]:
    """``AKIAABCDEFGH12345678`` → ``AKIA…5678``: identifica a chave na tela (e no
    console da AWS) sem expor o ID inteiro."""
    v = (value or "").strip()
    if len(v) < 8:
        return None
    return f"{v[:4]}…{v[-4:]}"


def sts_region() -> str:
    """Região do cliente STS da identidade salva. A STS responde em todas as
    regiões comerciais; respeita a região do ambiente quando houver."""
    return (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )


@dataclass(frozen=True)
class ServerIdentity:
    access_key_id: str
    secret_access_key: str = field(repr=False)
    principal_arn_override: Optional[str] = None
    verified_arn: Optional[str] = None
    #: Muda a cada gravação; chaveia o cache do principal descoberto.
    version: str = ""

    def session_kwargs(self) -> Dict[str, str]:
        """kwargs de ``aioboto3.Session(...)`` com esta credencial."""
        return {
            "aws_access_key_id": self.access_key_id,
            "aws_secret_access_key": self.secret_access_key,
            "region_name": sts_region(),
        }


def from_row(row: Any) -> Optional[ServerIdentity]:
    if row is None:
        return None
    from ...core.crypto import decrypt

    try:
        secret = decrypt(row.secret_access_key)
    except Exception:  # noqa: BLE001 — a causa (chave mestra) não vai para a UI
        raise IdentityUnavailable(
            "A identidade AWS salva não pôde ser decifrada (a chave mestra do "
            "CentralOps mudou?). Salve a Secret Access Key de novo."
        ) from None
    updated = getattr(row, "updated_at", None)
    return ServerIdentity(
        access_key_id=row.access_key_id,
        secret_access_key=secret,
        principal_arn_override=row.principal_arn_override or None,
        verified_arn=row.verified_arn or None,
        version=updated.isoformat() if updated is not None else "",
    )


def get_row(db: Any) -> Any:
    from ...db import models

    return db.query(models.AwsCollectorIdentity).filter_by(id=1).first()


def load(db: Any) -> Optional[ServerIdentity]:
    return from_row(get_row(db))


def load_fresh() -> Optional[ServerIdentity]:
    """Lê a identidade com uma sessão própria (lado do coletor, sem ``db``).

    Falha de BANCO (tabela ausente num teste, banco fora) vira ``None``: o
    coletor cai na cadeia do SDK, como antes desta tela. Já uma identidade que
    EXISTE e não decifra levanta ``IdentityUnavailable``. Cair no ambiente
    calado faria a coleta falhar com um erro que aponta para o lugar errado.
    """
    from ...db import database

    try:
        with database.SessionLocal() as db:
            row = get_row(db)
            if row is None:
                return None
            db.expunge(row)
    except Exception as exc:  # noqa: BLE001
        logger.warning("aws_identity: leitura da identidade salva falhou: %s", type(exc).__name__)
        return None
    return from_row(row)


def environment_source() -> Optional[str]:
    """De onde a cadeia do SDK tiraria a credencial, SEM rede.

    Instance profile da EC2 só se descobre consultando o IMDS. Por isso fica de
    fora: ``None`` aqui quer dizer "nada visível no ambiente", e o teste da tela
    é que tira a dúvida.
    """
    env = os.environ
    if env.get("AWS_ACCESS_KEY_ID") and env.get("AWS_SECRET_ACCESS_KEY"):
        return "env"
    if env.get("AWS_WEB_IDENTITY_TOKEN_FILE") and env.get("AWS_ROLE_ARN"):
        return "web_identity"
    if env.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI") or env.get(
        "AWS_CONTAINER_CREDENTIALS_FULL_URI"
    ):
        return "container"
    if env.get("AWS_PROFILE"):
        return "profile"
    shared = env.get("AWS_SHARED_CREDENTIALS_FILE") or os.path.expanduser("~/.aws/credentials")
    try:
        if os.path.isfile(shared):
            return "profile"
    except OSError:
        pass
    return None


def assume_role_policy(partition: str = "aws", role_name: str = DEFAULT_ROLE_NAME) -> Dict[str, Any]:
    """Política mínima do usuário IAM do coletor: só assumir os papéis
    ``CentralOpsReadOnly`` (em qualquer conta). A trust policy de cada papel,
    com o External ID da org, decide quem de fato entra."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AssumeCentralOpsReadOnlyRoles",
                "Effect": "Allow",
                "Action": "sts:AssumeRole",
                "Resource": f"arn:{partition}:iam::*:role/{role_name}",
            }
        ],
    }
