#!/bin/bash
# Bancada do agente em Docker: 2 CPUs e 1 GB somando agente, servidor falso e gerador.
#   docker build -t centralops-agent edge-agent
#   edge-agent/bench/run.sh carga <eps> [fontes]      40 s de carga (SEG muda a duração:
#                                                     SEG=0.5 com eps alto é uma rajada)
#   edge-agent/bench/run.sh queda <eps>               servidor fora por 30 s
#   edge-agent/bench/run.sh kill  <eps>               kill -9 escoando a fila, e religa
#   edge-agent/bench/run.sh kill-vivo <eps>           kill -9 com o gerador ainda enviando
#   edge-agent/bench/run.sh pausa <eps>               agente congelado por 1 s (snapshot de VM)
# Ambiente: IMAGE, SOCKETS (1), CPUS_AGENT (1.0), RCVBUF (212992, o rmem_max comum do
# Linux; o do Docker Desktop é maior), CAP=1 dá NET_ADMIN (buffer acima de rmem_max).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
mode=$1 eps=$2 sources=${3:-1}
image=${IMAGE:-centralops-agent} p=cops-agent-bench
work=$(mktemp -d)
clean() { docker rm -f $p-agente $p-rede $p-servidor $p-gerador >/dev/null 2>&1 || true
          docker volume rm $p-ca >/dev/null 2>&1 || true
          docker network rm $p >/dev/null 2>&1 || true; }
trap 'clean; rm -rf "$work"' EXIT
clean
(cd "$here/.." && CGO_ENABLED=0 GOOS=linux go build -o "$work/bench" ./bench)
docker network create $p >/dev/null
docker volume create $p-ca >/dev/null

secs=${SEG:-40} server=()
case $mode in
  carga) ;;
  queda) secs=45; server=(-cai-em 5s -cai-por 30s) ;;
  # A fila enche com o servidor fora; ele volta lento e o agente morre escoando.
  kill) secs=15; server=(-cai-em 1s -cai-por 20s -demora 400ms) ;;
  kill-vivo|pausa) secs=20 ;;
  *) echo "modo desconhecido: $mode" >&2; exit 2 ;;
esac

docker run -d --name $p-servidor --network $p --network-alias servidor --cpus 0.59 --memory 320m --memory-swap 320m \
  -v "$work/bench:/bench:ro" -v $p-ca:/shared alpine:3.20 /bench servidor -agente http://agente:8888/metrics ${server[@]+"${server[@]}"} >/dev/null
sleep 1
# A rede do agente vive em outro contêiner: religar um contêiner troca o MAC dele, e o
# gerador falaria com o endereço antigo por segundos. Num host, só o processo morre.
docker run -d --name $p-rede --network $p --network-alias agente --cpus 0.01 --memory 16m alpine:3.20 sleep 600 >/dev/null
docker run -d --name $p-agente --network container:$p-rede --cpus "${CPUS_AGENT:-1.0}" --memory 512m --memory-swap 512m \
  ${CAP:+--cap-add NET_ADMIN --user 0} -v $p-ca:/shared:ro -v "$here/config.yaml:/etc/centralops-agent/config.yaml:ro" \
  -e CENTRALOPS_INGEST_TOKEN=bancada -e SOCKETS="${SOCKETS:-1}" -e RCVBUF="${RCVBUF:-212992}" "$image" >/dev/null
sleep 2
last() { docker logs $p-servidor 2>/dev/null | tail -1; }
field() { last | sed -E "s/.*\"$1\":([0-9]+).*/\1/"; }

docker run -d --name $p-gerador --network $p --cpus 0.4 --memory 128m --memory-swap 128m \
  -v "$work/bench:/bench:ro" alpine:3.20 /bench gerador -addr agente:514 -eps "$eps" -seg $secs -fontes "$sources" >/dev/null
if [ "$mode" = kill-vivo ]; then
  sleep 10; docker kill -s KILL $p-agente >/dev/null; docker start $p-agente >/dev/null
fi
if [ "$mode" = pausa ]; then sleep 8; docker pause $p-agente >/dev/null; sleep 1; docker unpause $p-agente >/dev/null; fi
docker wait $p-gerador >/dev/null
if [ "$mode" = kill ]; then
  until docker logs $p-servidor 2>&1 | grep -q 'de volta'; do sleep 0.2; done
  sleep 1.5; before=$(last); docker kill -s KILL $p-agente >/dev/null; docker start $p-agente >/dev/null
  echo "no kill:  $before"
fi
# Escoou com a fila do agente vazia e a contagem parada. Só a contagem não basta: um
# lote pode estar esperando a próxima tentativa, a até 60 s.
prev=-1; for _ in $(seq 40); do
  sleep 3; now=$(field unicos)
  [ "$now" = "$prev" ] && [ "$(field fila_bytes)" = 0 ] && [ "$(field rss_mb)" != 0 ] && break
  prev=$now
done

sent=$(docker logs $p-gerador)
echo "== $mode $eps/s fontes=$sources sockets=${SOCKETS:-1} rcvbuf=${RCVBUF:-212992} cpus_agente=${CPUS_AGENT:-1.0}"
echo "gerador:  $sent"
echo "final:    $(last)"
docker logs $p-servidor 2>/dev/null >"$work/servidor.log"
python3 -I - "$sent" "$work/servidor.log" <<'PY'
import json, sys
sent = json.loads(sys.argv[1])["enviados"]
rows = [json.loads(l) for l in open(sys.argv[2]) if l.startswith("{")]
end, lost = rows[-1], sent - rows[-1]["unicos"]
peak = lambda k: max(r[k] for r in rows)
# CPU só dos segundos em que o agente trabalhou; religar zera o contador.
steps = [b["cpu_ms"] - a["cpu_ms"] for a, b in zip(rows, rows[1:]) if a["cpu_ms"] and b["posts"] > a["posts"] and b["cpu_ms"] > a["cpu_ms"]]
print(f"resumo:   perda={100 * lost / sent:.2f}% ({lost}) dup_mesmo_lote={end['dup_mesmo_lote']} dup_outro_lote={end['dup_outro_lote']}"
      f" cpu={sum(steps) / max(len(steps), 1) / 10:.0f}% de 1 CPU rss_pico={peak('rss_mb')}MB"
      f" fila_pico={peak('fila_bytes') / 1e6:.1f}MB descartes_kernel={peak('descartes_kernel')} r429={end['r429']}")
PY
docker inspect $p-agente --format 'agente:   status={{.State.Status}} oom={{.State.OOMKilled}} reinicios={{.RestartCount}}'
docker logs $p-agente 2>&1 | grep -o '"requested_bytes": [0-9]*, "effective_bytes": [0-9]*' | sort -u
docker logs $p-agente 2>&1 | grep -E 'perdido|ilegível|panic' | cut -c1-300 | sort | uniq -c | sort -rn | head -5 || true
