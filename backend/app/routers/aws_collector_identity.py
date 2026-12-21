"""Identidade AWS do coletor: quem assume os papéis dos clientes (modo papel).

Admin de PLATAFORMA (singleton por deploy, sem org). Todas as trust policies
dos clientes confiam no MESMO principal, então trocá-lo é decisão de quem
opera o deploy inteiro, nunca de um admin-de-org.

* ``GET    /api/aws/collector-identity``: estado, origem, ARN a confiar e a
  política mínima do usuário IAM.
* ``PUT    /api/aws/collector-identity``: salva DEPOIS de provar a credencial
  na STS (``GetCallerIdentity``). Credencial que não autentica não é gravada,
  porque pararia todos os coletores AWS de uma vez. Se o ARN que os clientes
  confiam mudar e houver integrações em modo papel, exige
  ``confirm_principal_change`` (409 antes).
* ``POST   /api/aws/collector-identity/test``: sem corpo, testa a identidade em
  uso e grava o resultado; com corpo, testa a credencial digitada sem salvar.
* ``DELETE /api/aws/collector-identity``: apaga a identidade salva; os coletores
  voltam à cadeia do SDK do ambiente do servidor.

A Secret Access Key é cifrada (``core.crypto``) e nunca volta pela API. O
middleware de auditoria redige ``secret_access_key`` e ``access_key_id`` do
payload; os eventos nomeados abaixo levam só o ARN.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from ..api import schemas
from ..collectors.auth import aws as aws_auth
from ..collectors.auth import aws_identity
from ..core import auth as app_auth
from ..core import tenant
from ..core.crypto import decrypt, encrypt
from ..core.errors import ApiError
from ..db import database, models
from ..services.audit import AuditService, get_client_ip

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/aws/collector-identity", tags=["aws"])


def _require_platform_admin(
    user: models.AppUser = Depends(app_auth.require_admin_user),
) -> models.AppUser:
    tenant.require_global_scope(user)
    return user


def _role_mode_integrations(db: Session) -> int:
    """Integrações AWS cujo ``client_id`` é ARN de papel: as que dependem do
    principal atual (inclui pais e filhas do modo AWS Organization)."""
    rows = (
        db.query(models.Integration.client_id)
        .filter(models.Integration.platform.like("aws%"))
        .all()
    )
    return sum(1 for (client_id,) in rows if aws_auth.is_role_arn(client_id))


async def _to_read(db: Session) -> schemas.AwsCollectorIdentityRead:
    row = aws_identity.get_row(db)
    env_source = aws_identity.environment_source()
    if row is not None:
        source = aws_identity.SOURCE_DATABASE
    elif env_source:
        source = aws_identity.SOURCE_ENVIRONMENT
    else:
        source = aws_identity.SOURCE_NONE
    principal, principal_error = await aws_auth.trust_principal_arn(db)
    partition = aws_identity.partition_of(
        (row.verified_arn if row is not None else None) or principal
    )
    return schemas.AwsCollectorIdentityRead(
        source=source,
        environment_source=env_source,
        is_persisted=row is not None,
        access_key_id_masked=aws_identity.mask_access_key_id(row.access_key_id) if row else None,
        secret_configured=bool(row is not None and row.secret_access_key),
        principal_arn_override=row.principal_arn_override if row else None,
        verified_arn=row.verified_arn if row else None,
        verified_account_id=row.verified_account_id if row else None,
        verified_at=row.verified_at if row else None,
        last_check_at=row.last_check_at if row else None,
        last_check_ok=row.last_check_ok if row else None,
        last_check_detail=row.last_check_detail if row else None,
        trust_principal_arn=principal,
        trust_principal_error=principal_error,
        role_mode_integrations=_role_mode_integrations(db),
        assume_role_policy=aws_identity.assume_role_policy(partition),
        updated_at=row.updated_at if row else None,
    )


def _input_error(exc: aws_identity.IdentityInputError) -> ApiError:
    return ApiError(
        "aws_identity.invalid_input",
        422,
        messages={"pt": "{detail}", "en": "{detail}", "es": "{detail}"},
        params={"field": exc.field, "detail": exc.message},
    )


def _check_error(exc: aws_auth.IdentityCheckError) -> ApiError:
    return ApiError(
        "aws_identity.verification_failed",
        422,
        messages={
            "pt": "A AWS recusou a credencial: {detail}",
            "en": "AWS rejected the credential: {detail}",
            "es": "AWS rechazó la credencial: {detail}",
        },
        params={"field": exc.field, "detail": str(exc)},
    )


def _stored_secret(row: Optional[models.AwsCollectorIdentity], access_key_id: str) -> Optional[str]:
    """A secret salva, só quando a chave pedida é a MESMA salva. Trocar a chave
    sem mandar a secret nova nunca pode reaproveitar a secret da antiga."""
    if row is None or row.access_key_id != access_key_id or not row.secret_access_key:
        return None
    try:
        return decrypt(row.secret_access_key)
    except Exception:  # noqa: BLE001
        return None


def _resolve_credentials(
    row: Optional[models.AwsCollectorIdentity],
    access_key_id: Optional[str],
    secret_access_key: Optional[str],
) -> Tuple[str, str]:
    raw_key = (access_key_id or "").strip()
    if not raw_key and row is not None:
        raw_key = row.access_key_id
    key = aws_identity.validate_access_key_id(raw_key)
    if (secret_access_key or "").strip():
        return key, aws_identity.validate_secret(secret_access_key)
    stored = _stored_secret(row, key)
    if stored is None:
        raise aws_identity.IdentityInputError(
            "secret_access_key",
            "Informe a Secret Access Key desta chave."
            if row is None or row.access_key_id == key
            else "A chave mudou: informe a Secret Access Key da chave nova.",
        )
    return key, stored


def _audit(db: Session, request: Request, user: models.AppUser, action: str, detail: Dict[str, Any]) -> None:
    try:
        AuditService(db).log_event(
            action=action,
            endpoint=request.url.path,
            user=user,
            method=request.method,
            status_code=200,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            detail=json.dumps(detail),
        )
    except Exception as exc:  # noqa: BLE001 — auditoria best-effort
        logger.warning("aws_identity: falha ao gravar auditoria: %s", exc)


@router.get("", response_model=schemas.AwsCollectorIdentityRead)
async def get_collector_identity(
    _: models.AppUser = Depends(_require_platform_admin),
    db: Session = Depends(database.get_session),
) -> schemas.AwsCollectorIdentityRead:
    return await _to_read(db)


@router.put("", response_model=schemas.AwsCollectorIdentityRead)
async def save_collector_identity(
    payload: schemas.AwsCollectorIdentityUpdate,
    request: Request,
    user: models.AppUser = Depends(_require_platform_admin),
    db: Session = Depends(database.get_session),
) -> schemas.AwsCollectorIdentityRead:
    row = aws_identity.get_row(db)
    sent = payload.model_fields_set
    try:
        key, secret = _resolve_credentials(row, payload.access_key_id, payload.secret_access_key)
        if "principal_arn_override" in sent:
            override = aws_identity.validate_principal_arn(payload.principal_arn_override)
        else:
            override = row.principal_arn_override if row is not None else None
    except aws_identity.IdentityInputError as exc:
        raise _input_error(exc) from None

    try:
        verified = await aws_auth.verify_server_identity(key, secret)
    except aws_auth.IdentityCheckError as exc:
        raise _check_error(exc) from None

    # O ARN informado à mão precisa ser da MESMA conta que a STS confirmou: um
    # principal de outra conta nunca assumiria papel nenhum com esta chave.
    override_account = aws_identity.principal_account(override)
    if override and verified["account"] and override_account != verified["account"]:
        raise _input_error(
            aws_identity.IdentityInputError(
                "principal_arn_override",
                f"O ARN informado é da conta {override_account}, mas a chave pertence à "
                f"conta {verified['account']}.",
            )
        )

    new_principal = override or aws_auth._iam_arn_from_caller(verified["arn"])
    current_principal, _err = await aws_auth.trust_principal_arn(db)
    affected = _role_mode_integrations(db)
    principal_changed = bool(current_principal) and current_principal != new_principal
    if principal_changed and affected and not payload.confirm_principal_change:
        raise ApiError(
            "aws_identity.principal_change_requires_confirmation",
            409,
            messages={
                "pt": "O principal muda de {current} para {new}. {affected} integração(ões) em modo "
                      "papel confiam no atual e param até cada cliente atualizar a trust policy.",
                "en": "The principal changes from {current} to {new}. {affected} role-mode "
                      "integration(s) trust the current one and stop until each customer updates "
                      "the trust policy.",
                "es": "El principal cambia de {current} a {new}. {affected} integración(es) en modo "
                      "rol confían en el actual y se detienen hasta que cada cliente actualice la "
                      "trust policy.",
            },
            params={"current": current_principal, "new": new_principal, "affected": affected},
        )

    now = datetime.utcnow()
    if row is None:
        row = models.AwsCollectorIdentity(id=1)
        db.add(row)
    row.access_key_id = key
    row.secret_access_key = encrypt(secret)
    row.principal_arn_override = override
    row.verified_arn = verified["arn"]
    row.verified_account_id = verified["account"] or None
    row.verified_at = now
    row.last_check_at = now
    row.last_check_ok = True
    row.last_check_detail = None
    row.updated_at = now
    db.commit()
    aws_auth.reset_principal_cache()
    _audit(
        db, request, user, "aws.collector_identity.saved",
        {"arn": verified["arn"], "principal": new_principal, "principal_changed": principal_changed},
    )
    return await _to_read(db)


@router.post("/test", response_model=schemas.AwsCollectorIdentityTestResult)
async def test_collector_identity(
    payload: Optional[schemas.AwsCollectorIdentityTestRequest] = None,
    _: models.AppUser = Depends(_require_platform_admin),
    db: Session = Depends(database.get_session),
) -> schemas.AwsCollectorIdentityTestResult:
    row = aws_identity.get_row(db)
    typed = payload is not None and bool(
        (payload.access_key_id or "").strip() or (payload.secret_access_key or "").strip()
    )
    t0 = time.perf_counter()

    if typed or row is not None:
        try:
            key, secret = _resolve_credentials(
                row,
                payload.access_key_id if typed else None,
                payload.secret_access_key if typed else None,
            )
        except aws_identity.IdentityInputError as exc:
            return schemas.AwsCollectorIdentityTestResult(ok=False, detail=exc.message, field=exc.field)
        try:
            got = await aws_auth.verify_server_identity(key, secret)
            result = schemas.AwsCollectorIdentityTestResult(
                ok=True,
                detail="A AWS reconheceu a credencial.",
                arn=got["arn"],
                account_id=got["account"] or None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except aws_auth.IdentityCheckError as exc:
            result = schemas.AwsCollectorIdentityTestResult(ok=False, detail=str(exc), field=exc.field)
        # Só o teste da identidade SALVA vira estado da tela.
        if not typed and row is not None:
            row.last_check_at = datetime.utcnow()
            row.last_check_ok = result.ok
            row.last_check_detail = None if result.ok else result.detail
            if result.ok and result.arn:
                row.verified_arn = result.arn
                row.verified_account_id = result.account_id
                row.verified_at = row.last_check_at
            db.commit()
        return result

    # Sem identidade salva e nada digitado: testa a cadeia do SDK do servidor.
    try:
        got = await aws_auth._get_caller_identity()
    except Exception as exc:  # noqa: BLE001
        return schemas.AwsCollectorIdentityTestResult(
            ok=False, detail=aws_auth.describe_error(exc, operation="GetCallerIdentity")
        )
    return schemas.AwsCollectorIdentityTestResult(
        ok=True,
        detail="O ambiente do servidor tem uma identidade AWS.",
        arn=str(got.get("Arn") or "") or None,
        account_id=str(got.get("Account") or "") or None,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )


@router.delete("", response_model=schemas.AwsCollectorIdentityRead)
async def delete_collector_identity(
    request: Request,
    user: models.AppUser = Depends(_require_platform_admin),
    db: Session = Depends(database.get_session),
) -> schemas.AwsCollectorIdentityRead:
    row = aws_identity.get_row(db)
    if row is not None:
        arn = row.verified_arn
        db.delete(row)
        db.commit()
        aws_auth.reset_principal_cache()
        _audit(db, request, user, "aws.collector_identity.removed", {"arn": arn})
    return await _to_read(db)
