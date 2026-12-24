"""Certificado de cliente de uma fonte syslog TLS.

Guardamos o certificado inteiro, não só a impressão digital: ele é a âncora de
confiança do handshake, e assim serve também o autoassinado, que é o que consoles
como o Kaspersky geram. É dado público; chave privada é recusada.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import ExtendedKeyUsageOID


@dataclass(frozen=True)
class ClientCert:
    pem: str
    sha256: str
    subject: str
    expires_at: datetime
    #: O TLS aceitaria hoje? Só para avisar no cadastro: a fonte continua valendo depois
    #: de vencer (ignorá-la entregaria o tráfego à próxima fonte da lista).
    usable: bool


def fingerprint_of_der(der: Optional[bytes]) -> Optional[str]:
    return hashlib.sha256(der).hexdigest() if der else None


def load_client_cert(pem: str) -> ClientCert:
    """Levanta ``ValueError`` se não for exatamente um certificado PEM."""
    if "PRIVATE KEY" in pem:
        raise ValueError("private key")
    certs = x509.load_pem_x509_certificates(pem.encode("utf-8"))
    if len(certs) != 1:
        raise ValueError("expected exactly one certificate")
    cert = certs[0]
    try:
        client_auth = ExtendedKeyUsageOID.CLIENT_AUTH in cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        client_auth = True  # sem a extensão, qualquer uso
    return ClientCert(
        pem=cert.public_bytes(Encoding.PEM).decode("ascii"),
        sha256=hashlib.sha256(cert.public_bytes(Encoding.DER)).hexdigest(),
        subject=cert.subject.rfc4514_string(),
        expires_at=cert.not_valid_after_utc.replace(tzinfo=None),
        usable=client_auth and cert.not_valid_before_utc <= datetime.now(timezone.utc) < cert.not_valid_after_utc,
    )
