"""Verificação de PAT sem Argon2 por request e com concorrência limitada.

O bug que estes testes travam: cada request autenticada por PAT rodava um
``argon2.verify`` (64 MiB alocados enquanto dura) e requests simultâneas
empilhavam as alocações — medido numa instalação de produção até a API ser morta
por OOM. A correção tem duas metades: um cache de verificações POSITIVAS, que
nunca decide validade (a linha do token é relida e conferida a cada request), e
um semáforo de processo em volta do Argon2.

Sem banco: ``resolve_bearer`` só usa ``repo.get_by_prefix`` e atributos da
linha, então um repositório falso devolvendo um objeto simples exercita o
caminho inteiro.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from backend.app.core.config import settings
from backend.app.services import api_tokens
from backend.app.services.api_tokens import ApiTokenRepository, ApiTokenService


class _CountingHasher:
    """Argon2 de verdade, contando quantas verificações foram PAGAS."""

    def __init__(self) -> None:
        self._inner = api_tokens.PasswordHasher()
        self.verify_calls = 0

    def hash(self, raw: str) -> str:
        return self._inner.hash(raw)

    def verify(self, stored_hash: str, raw: str) -> bool:
        self.verify_calls += 1
        return self._inner.verify(stored_hash, raw)


class _FakeRepo:
    """Devolve sempre a linha atual — como o banco faria a cada request."""

    def __init__(self, row: Any) -> None:
        self.row = row
        self.lookups = 0

    def get_by_prefix(self, prefix: str) -> Any:
        self.lookups += 1
        if self.row is not None and self.row.token_prefix == prefix:
            return self.row
        return None


class _FakeDb:
    def commit(self) -> None:
        return None

    def refresh(self, _obj: Any) -> None:
        return None


def _row(raw: str, *, token_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        id=token_id,
        token_prefix=api_tokens._extract_prefix(raw),
        token_hash=api_tokens._hash_token(raw),
        revoked_at=None,
        expires_at=None,
        service_account_id=None,
        service_account=None,
    )


def _service(row: Any) -> ApiTokenService:
    service = ApiTokenService(db=None)  # type: ignore[arg-type]
    service.repo = _FakeRepo(row)  # type: ignore[assignment]
    return service


@pytest.fixture(autouse=True)
def _clean_cache():
    api_tokens.clear_verify_cache()
    yield
    api_tokens.clear_verify_cache()


@pytest.fixture()
def hasher(monkeypatch: pytest.MonkeyPatch) -> _CountingHasher:
    counting = _CountingHasher()
    monkeypatch.setattr(api_tokens, "_PASSWORD_HASHER", counting)
    monkeypatch.setattr(settings, "PAT_VERIFY_CACHE_TTL_SECONDS", 60)
    return counting


# ── Cache de verificações positivas ──────────────────────────────────────


def test_defaults_are_bounded() -> None:
    """Os defaults que protegem a memória: 2 verificações simultâneas e cache
    ligado. O teto do cache é finito."""
    fresh = type(settings)()
    assert fresh.PAT_VERIFY_MAX_CONCURRENCY == 2
    assert fresh.PAT_VERIFY_CACHE_TTL_SECONDS == 60
    assert 0 < api_tokens._VERIFY_CACHE_MAX_ENTRIES <= 4096


def test_second_request_does_not_pay_argon2(hasher: _CountingHasher) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    service = _service(row)

    assert service.resolve_bearer(raw) is row
    assert hasher.verify_calls == 1
    for _ in range(5):
        assert service.resolve_bearer(raw) is row
    assert hasher.verify_calls == 1
    # A linha foi relida em TODA request — o cache não substitui o lookup.
    assert service.repo.lookups == 6


def test_cache_never_holds_the_raw_token(hasher: _CountingHasher) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    assert _service(row).resolve_bearer(raw) is row

    cache = api_tokens._verify_cache
    assert list(cache.keys()) == [hashlib.sha256(raw.encode()).hexdigest()]
    assert raw not in repr(dict(cache))
    cached_id, cached_hash, _verified_at = next(iter(cache.values()))
    assert (cached_id, cached_hash) == (row.id, row.token_hash)


def test_revoked_token_is_rejected_even_when_cached(hasher: _CountingHasher) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    service = _service(row)
    assert service.resolve_bearer(raw) is row

    row.revoked_at = datetime.utcnow()  # revogado por OUTRO processo: o cache daqui segue cheio
    assert api_tokens._verify_cache  # a entrada continua lá…
    assert service.resolve_bearer(raw) is None  # …e não serve para nada
    assert hasher.verify_calls == 1


def test_expired_token_is_rejected_even_when_cached(hasher: _CountingHasher) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    row.expires_at = datetime.utcnow() + timedelta(hours=1)
    service = _service(row)
    assert service.resolve_bearer(raw) is row

    row.expires_at = datetime.utcnow() - timedelta(seconds=1)
    assert service.resolve_bearer(raw) is None
    assert hasher.verify_calls == 1


def test_inactive_service_account_is_rejected_even_when_cached(
    hasher: _CountingHasher,
) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    row.service_account_id = 3
    row.service_account = SimpleNamespace(id=3, is_active=True)
    service = _service(row)
    assert service.resolve_bearer(raw) is row

    row.service_account.is_active = False
    assert service.resolve_bearer(raw) is None
    row.service_account = None
    assert service.resolve_bearer(raw) is None
    assert hasher.verify_calls == 1


def test_rotated_hash_invalidates_the_cached_verification(hasher: _CountingHasher) -> None:
    """O acerto só vale contra o ``token_hash`` que foi verificado. Hash
    trocado na linha ⇒ Argon2 de novo — e o token antigo deixa de entrar."""
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    service = _service(row)
    assert service.resolve_bearer(raw) is row
    assert hasher.verify_calls == 1

    other = row.token_prefix + "outro-segredo-com-o-mesmo-prefixo"
    row.token_hash = api_tokens._hash_token(other)
    assert service.resolve_bearer(raw) is None
    assert hasher.verify_calls == 2
    assert not api_tokens._verify_cache  # a entrada velha saiu, a falha não entrou
    # O token novo verifica normalmente e passa a ocupar o cache.
    assert service.resolve_bearer(other) is row
    assert hasher.verify_calls == 3
    assert service.resolve_bearer(other) is row
    assert hasher.verify_calls == 3


def test_cached_verification_is_bound_to_the_row_id(hasher: _CountingHasher) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw, token_id=7)
    service = _service(row)
    assert service.resolve_bearer(raw) is row

    twin = SimpleNamespace(**{**vars(row), "id": 8})  # outra linha, mesmo hash
    service.repo.row = twin
    assert service.resolve_bearer(raw) is twin
    assert hasher.verify_calls == 2


def test_failures_are_never_cached(hasher: _CountingHasher) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    service = _service(row)
    wrong = row.token_prefix + "x" * 40  # mesmo prefixo, segredo errado

    for expected_calls in (1, 2, 3):
        assert service.resolve_bearer(wrong) is None
        assert hasher.verify_calls == expected_calls
    assert not api_tokens._verify_cache
    # E a falha repetida não envenena o token certo.
    assert service.resolve_bearer(raw) is row


def test_ttl_expiry_reverifies(hasher: _CountingHasher, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"t": 1000.0}
    monkeypatch.setattr(api_tokens, "_monotonic", lambda: clock["t"])
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    service = _service(row)

    assert service.resolve_bearer(raw) is row
    assert hasher.verify_calls == 1
    clock["t"] = 1059.0  # dentro do TTL de 60 s
    assert service.resolve_bearer(raw) is row
    assert hasher.verify_calls == 1
    clock["t"] = 1060.0  # TTL absoluto: o acerto de 1059 NÃO renovou o prazo
    assert service.resolve_bearer(raw) is row
    assert hasher.verify_calls == 2
    clock["t"] = 1100.0
    assert service.resolve_bearer(raw) is row
    assert hasher.verify_calls == 2


def test_cache_disabled_with_zero(hasher: _CountingHasher, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PAT_VERIFY_CACHE_TTL_SECONDS", 0)
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    service = _service(row)

    for expected_calls in (1, 2, 3):
        assert service.resolve_bearer(raw) is row
        assert hasher.verify_calls == expected_calls
    assert not api_tokens._verify_cache


def test_cache_is_lru_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_tokens, "_VERIFY_CACHE_MAX_ENTRIES", 3)
    for i in range(3):
        api_tokens._verify_cache_store(f"d{i}", i, f"h{i}")
    # Acerto em d0 o torna o mais recente; o próximo a sair passa a ser d1.
    assert api_tokens._verify_cache_hit("d0", 0, "h0", 60.0) is True
    api_tokens._verify_cache_store("d3", 3, "h3")
    api_tokens._verify_cache_store("d4", 4, "h4")

    assert list(api_tokens._verify_cache.keys()) == ["d0", "d3", "d4"]
    assert api_tokens._verify_cache_hit("d1", 1, "h1", 60.0) is False


def test_clear_verify_cache_all_and_by_token() -> None:
    api_tokens._verify_cache_store("a", 1, "h1")
    api_tokens._verify_cache_store("b", 2, "h2")
    api_tokens._verify_cache_store("c", 1, "h1")

    api_tokens.clear_verify_cache(1)
    assert list(api_tokens._verify_cache.keys()) == ["b"]
    api_tokens.clear_verify_cache()
    assert not api_tokens._verify_cache


def test_revoking_in_this_process_drops_the_cached_verification(
    hasher: _CountingHasher,
) -> None:
    raw = api_tokens._generate_raw_token()
    row = _row(raw)
    service = _service(row)
    assert service.resolve_bearer(raw) is row
    assert api_tokens._verify_cache

    ApiTokenRepository(_FakeDb()).revoke(row)  # type: ignore[arg-type]
    assert row.revoked_at is not None
    assert not api_tokens._verify_cache
    assert service.resolve_bearer(raw) is None


# ── Concorrência do Argon2 ───────────────────────────────────────────────


class _SlowHasher:
    """Verificação lenta que mede quantas rodam AO MESMO TEMPO."""

    def __init__(self, delay: float = 0.05) -> None:
        self._delay = delay
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.calls = 0

    def verify(self, _stored_hash: str, _raw: str) -> bool:
        with self._lock:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self._delay)
        with self._lock:
            self.active -= 1
        return True


class _GatedHasher:
    """Verificação que fica PRESA até o teste liberar — torna a contagem de
    simultâneas determinística, sem depender de ``sleep`` curto."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.gate = threading.Event()
        self.active = 0
        self.peak = 0
        self.calls = 0

    def verify(self, _stored_hash: str, _raw: str) -> bool:
        with self._lock:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
        self.gate.wait(timeout=30)
        with self._lock:
            self.active -= 1
        return True


def test_semaphore_bounds_concurrent_verifications(monkeypatch: pytest.MonkeyPatch) -> None:
    gated = _GatedHasher()
    monkeypatch.setattr(api_tokens, "_PASSWORD_HASHER", gated)
    monkeypatch.setattr(api_tokens, "_ARGON2_SEMAPHORE", threading.BoundedSemaphore(2))
    results: list[bool] = []

    def _worker(i: int) -> None:
        results.append(api_tokens._verify_token_hash("hash", f"token-{i}"))

    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(8)]
    for thread in threads:
        thread.start()
    try:
        deadline = time.monotonic() + 10
        while gated.active < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        # Duas entraram. Dá tempo de sobra para uma terceira furar o limite…
        time.sleep(0.3)
        # …e nenhuma furou: as outras 6 estão paradas no semáforo.
        assert gated.active == 2
        assert gated.calls == 2
    finally:
        gated.gate.set()
        for thread in threads:
            thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads)
    assert results == [True] * 8
    assert gated.calls == 8
    assert gated.peak == 2


def test_semaphore_is_released_when_verification_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Exploding:
        def verify(self, *_a: object) -> bool:
            raise api_tokens.VerifyMismatchError()

    semaphore = threading.BoundedSemaphore(1)
    monkeypatch.setattr(api_tokens, "_PASSWORD_HASHER", _Exploding())
    monkeypatch.setattr(api_tokens, "_ARGON2_SEMAPHORE", semaphore)

    for _ in range(3):  # se a vaga vazasse, a 2ª chamada travaria para sempre
        assert api_tokens._verify_token_hash("hash", "token") is False
    assert semaphore.acquire(blocking=False) is True
    semaphore.release()


def test_thread_waits_for_a_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fora de event loop (threadpool — o contexto real das requests), a
    verificação ESPERA a vaga em vez de furar o limite."""
    fast = _SlowHasher(delay=0.0)
    semaphore = threading.BoundedSemaphore(1)
    monkeypatch.setattr(api_tokens, "_PASSWORD_HASHER", fast)
    monkeypatch.setattr(api_tokens, "_ARGON2_SEMAPHORE", semaphore)

    semaphore.acquire()  # a única vaga está ocupada
    done = threading.Event()

    def _worker() -> None:
        api_tokens._verify_token_hash("hash", "token")
        done.set()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    assert done.wait(timeout=0.3) is False  # bloqueada, sem verificar
    assert fast.calls == 0
    semaphore.release()
    assert done.wait(timeout=10) is True
    thread.join(timeout=10)
    assert fast.calls == 1


def test_event_loop_is_never_blocked_waiting_for_a_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chamado DIRETO num event loop, o semáforo não pode bloquear o loop: sem
    vaga livre, a verificação roda assim mesmo (um loop executa uma por vez)."""
    fast = _SlowHasher(delay=0.0)
    semaphore = threading.BoundedSemaphore(1)
    monkeypatch.setattr(api_tokens, "_PASSWORD_HASHER", fast)
    monkeypatch.setattr(api_tokens, "_ARGON2_SEMAPHORE", semaphore)

    semaphore.acquire()  # nenhuma vaga
    outcome: dict[str, Any] = {}

    def _run_loop() -> None:
        async def _on_loop() -> bool:
            return api_tokens._verify_token_hash("hash", "token")

        outcome["value"] = asyncio.run(_on_loop())

    thread = threading.Thread(target=_run_loop, daemon=True)
    thread.start()
    thread.join(timeout=10)

    assert not thread.is_alive()  # não travou
    assert outcome == {"value": True}
    # Não devolveu vaga que não pegou: a única continua ocupada por este teste.
    assert semaphore.acquire(blocking=False) is False
    semaphore.release()
