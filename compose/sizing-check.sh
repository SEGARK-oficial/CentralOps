#!/bin/sh
# ============================================================================
# Checagem de dimensionamento — roda uma vez, antes da API, a cada `compose up`.
#
# POR QUE EXISTE. Limite de memória por container é teto individual; nada no
# Docker confere se a SOMA dos tetos cabe no host. Numa instalação de produção
# a soma passava da RAM da máquina, cada container ainda podia usar o dobro em
# swap, e o host dividia a memória com outra stack: a máquina passou dias em
# swap até travar, com todos os containers "dentro do limite". Este script põe
# a conta na tela — e, em modo `enforce`, recusa subir a stack quando ela não
# fecha.
#
# O QUE ELE NÃO VÊ. Só conhece os limites DESTA stack e a memória que o kernel
# reporta. Não sabe de outras stacks no mesmo host, nem de memória que o
# hipervisor tomou de volta (balloon). Por isso mostra também o MemAvailable do
# instante: se ele já é menor que o piso da stack, o problema está fora daqui.
#
# ENTRADAS (variáveis de ambiente; o compose preenche):
#   SIZING_LIMITS         uma entrada por linha: nome=<limite>x<réplicas>
#   SIZING_CHECK_MODE     warn (default) | enforce | off
#   SIZING_MAX_OVERCOMMIT soma dos limites / RAM tolerada (default 1.5 — ver abaixo)
#   SIZING_BASELINE_MIB   memória que a stack usa em regime, medida (default 3072)
#   REDIS_MAXMEMORY / REDIS_MEMORY_LIMIT   par que precisa ser coerente
#   MEMINFO_PATH          /proc/meminfo (trocável em teste)
#
# SAÍDA: 0 em warn/off; em enforce, 1 quando alguma checagem reprova.
# POSIX sh + awk: roda no busybox da imagem do Redis, sem depender da imagem da
# aplicação (o arquivo de compose e a imagem nem sempre são da mesma versão).
# ============================================================================
set -eu

MODE="${SIZING_CHECK_MODE:-warn}"
# Por que 1.5 e não 1.0: limite é teto de ANOMALIA, não consumo esperado. Em
# regime a stack usa cerca de um quarto da soma dos tetos; exigir soma <= RAM
# obrigaria ou a tetos apertados (kill por um pico legítimo, já que não há swap
# por container) ou a um host com o triplo do necessário. 1.5 tolera um ou dois
# containers no teto ao mesmo tempo. Quem quer a garantia forte usa 1.0.
MAX_OVERCOMMIT="${SIZING_MAX_OVERCOMMIT:-1.5}"
BASELINE_MIB="${SIZING_BASELINE_MIB:-3072}"
MEMINFO="${MEMINFO_PATH:-/proc/meminfo}"

if [ "${MODE}" = "off" ]; then
    echo "sizing-check: desligado (SIZING_CHECK_MODE=off)."
    exit 0
fi

# "1g" "768m" "512mb" "1536M" "2G" "1073741824" → MiB inteiro. Vazio/ilegível → 0.
to_mib() {
    printf '%s\n' "${1:-}" | awk '{
        v = tolower($0); gsub(/[ \t]/, "", v)
        n = v; sub(/[a-z]+$/, "", n)
        u = v; sub(/^[0-9.]+/, "", u)
        if (n == "" || n !~ /^[0-9.]+$/) { print 0; exit }
        if (u == "g" || u == "gb" || u == "gib") m = n * 1024
        else if (u == "m" || u == "mb" || u == "mib") m = n
        else if (u == "k" || u == "kb" || u == "kib") m = n / 1024
        else if (u == "" || u == "b") m = n / 1048576
        else m = 0
        printf "%d\n", m
    }'
}

meminfo_mib() {
    awk -v key="$1:" '$1 == key { printf "%d\n", $2 / 1024; found = 1 } END { if (!found) print 0 }' "${MEMINFO}"
}

if [ ! -r "${MEMINFO}" ]; then
    echo "sizing-check: ${MEMINFO} ilegível — sem como conferir. Seguindo." >&2
    exit 0
fi

MEM_TOTAL=$(meminfo_mib MemTotal)
MEM_AVAIL=$(meminfo_mib MemAvailable)
SWAP_TOTAL=$(meminfo_mib SwapTotal)
SWAP_FREE=$(meminfo_mib SwapFree)

if [ "${MEM_TOTAL}" -le 0 ]; then
    echo "sizing-check: MemTotal ausente em ${MEMINFO} — sem como conferir. Seguindo." >&2
    exit 0
fi

echo "sizing-check: memória do host — total ${MEM_TOTAL} MiB, disponível agora ${MEM_AVAIL} MiB, swap ${SWAP_TOTAL} MiB (livre ${SWAP_FREE} MiB)."
echo "sizing-check: limites configurados:"

SUM=0
OLDIFS="${IFS}"
IFS='
'
for entry in ${SIZING_LIMITS:-}; do
    IFS="${OLDIFS}"
    entry=$(printf '%s' "${entry}" | tr -d ' \t\r')
    [ -n "${entry}" ] || continue
    name="${entry%%=*}"
    spec="${entry#*=}"
    limit="${spec%x*}"
    replicas="${spec##*x}"
    case "${replicas}" in ''|*[!0-9]*) replicas=1 ;; esac
    mib=$(to_mib "${limit}")
    if [ "${mib}" -le 0 ]; then
        echo "  ! ${name}: limite '${limit}' ilegível — ignorado na soma." >&2
        continue
    fi
    sub=$((mib * replicas))
    SUM=$((SUM + sub))
    printf '  %-28s %6s x %s = %6d MiB\n' "${name}" "${limit}" "${replicas}" "${sub}"
done
IFS="${OLDIFS}"

PROBLEMS=0
warn() {
    PROBLEMS=$((PROBLEMS + 1))
    echo "sizing-check: AVISO — $*" >&2
}

RATIO=$(awk -v s="${SUM}" -v t="${MEM_TOTAL}" 'BEGIN { printf "%.2f", s / t }')
echo "sizing-check: soma dos limites = ${SUM} MiB = ${RATIO}x a RAM do host."

OVER=$(awk -v s="${SUM}" -v t="${MEM_TOTAL}" -v m="${MAX_OVERCOMMIT}" 'BEGIN { print (s > t * m) ? 1 : 0 }')
if [ "${OVER}" = "1" ]; then
    warn "a soma dos limites (${SUM} MiB) passa de ${MAX_OVERCOMMIT}x a RAM do host (${MEM_TOTAL} MiB). Limite é teto de anomalia: se vários containers chegarem perto do teto ao mesmo tempo, o host fica sem memória. Use um perfil menor (compose/sizing/), reduza réplicas/concorrência ou aumente a RAM."
fi

if [ "${BASELINE_MIB}" -gt 0 ] && [ "${MEM_AVAIL}" -gt 0 ] && [ "${MEM_AVAIL}" -lt "${BASELINE_MIB}" ]; then
    warn "o host tem só ${MEM_AVAIL} MiB disponíveis AGORA, menos que os ~${BASELINE_MIB} MiB que esta stack usa em regime. Outra carga (outra stack, ou memória retomada pelo hipervisor) já ocupa a máquina."
fi

if [ "${SWAP_TOTAL}" -gt 0 ]; then
    SWAP_USED=$((SWAP_TOTAL - SWAP_FREE))
    HEAVY=$(awk -v u="${SWAP_USED}" -v t="${SWAP_TOTAL}" 'BEGIN { print (u > t * 0.5) ? 1 : 0 }')
    if [ "${HEAVY}" = "1" ]; then
        warn "o host já está com ${SWAP_USED} de ${SWAP_TOTAL} MiB de swap em uso antes de a stack subir. Swap cheio é sintoma de falta de RAM, e é o que transforma pressão de memória em travamento."
    fi
fi

REDIS_MAX_MIB=$(to_mib "${REDIS_MAXMEMORY:-}")
REDIS_LIM_MIB=$(to_mib "${REDIS_MEMORY_LIMIT:-}")
if [ "${REDIS_MAX_MIB}" -gt 0 ] && [ "${REDIS_LIM_MIB}" -gt 0 ]; then
    TIGHT=$(awk -v a="${REDIS_MAX_MIB}" -v b="${REDIS_LIM_MIB}" 'BEGIN { print (a > b * 0.75) ? 1 : 0 }')
    if [ "${TIGHT}" = "1" ]; then
        warn "REDIS_MAXMEMORY (${REDIS_MAX_MIB} MiB) passa de 75% do limite do container (REDIS_MEMORY_LIMIT, ${REDIS_LIM_MIB} MiB). O Redis precisa de folga acima do maxmemory (buffers, fragmentação, cópia do AOF/RDB): assim ele é morto pelo limite ANTES de começar a expirar chaves. Suba REDIS_MEMORY_LIMIT para ~1,5x o maxmemory."
    fi
fi

if [ "${PROBLEMS}" -eq 0 ]; then
    echo "sizing-check: ok."
    exit 0
fi

if [ "${MODE}" = "enforce" ]; then
    echo "sizing-check: ${PROBLEMS} problema(s) e SIZING_CHECK_MODE=enforce — a stack NÃO vai subir. Corrija, ou use SIZING_CHECK_MODE=warn para subir assim mesmo." >&2
    exit 1
fi

echo "sizing-check: ${PROBLEMS} aviso(s). Subindo assim mesmo (SIZING_CHECK_MODE=warn; use enforce para recusar)." >&2
exit 0
