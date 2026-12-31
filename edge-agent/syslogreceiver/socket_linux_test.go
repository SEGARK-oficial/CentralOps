package syslogreceiver

import (
	"fmt"
	"net"
	"testing"

	"go.opentelemetry.io/collector/consumer/consumertest"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// N sockets na mesma porta, todos lidos: remetentes com portas de origem
// diferentes se espalham e nenhum datagrama fica num socket sem leitor.
func TestReusePortReadsEverySocket(t *testing.T) {
	cfg := load(t, map[string]any{
		"udp":   map[string]any{"endpoint": "127.0.0.1:0", "sockets": 4},
		"batch": map[string]any{"flush_interval": "10ms"},
	})
	sink := &consumertest.LogsSink{}
	r, _ := start(t, cfg, sink)
	defer func() { _ = r.Shutdown(t.Context()) }()
	addr := r.conns[0].LocalAddr().String()
	for _, c := range r.conns {
		if c.LocalAddr().String() != addr {
			t.Fatalf("sockets em portas diferentes: %s e %s", c.LocalAddr(), addr)
		}
	}
	const senders = 64
	for i := range senders {
		send(t, "udp", addr, fmt.Sprint("<13>", i))
	}
	eventually(t, "todos os remetentes", func() bool { return sink.LogRecordCount() == senders })
}

// O log traz o tamanho que o kernel deu, e avisa quando é menor que o pedido.
func TestReceiveBufferLogsEffectiveSize(t *testing.T) {
	conn, err := listenUDP(t.Context(), "127.0.0.1:0", false)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	core, logs := observer.New(zap.InfoLevel)
	r := &syslogReceiver{}
	r.settings.Logger = zap.New(core)

	r.setReceiveBuffer(conn, 64<<10) // abaixo de qualquer rmem_max
	r.setReceiveBuffer(conn, 1<<40)  // não cabe num int de 32 bits: o kernel recusa ou corta
	entries := logs.All()
	if len(entries) != 2 || entries[0].Level != zap.InfoLevel || entries[1].Level != zap.WarnLevel {
		t.Fatalf("logs inesperados: %+v", entries)
	}
	if got := entries[0].ContextMap()["effective_bytes"]; got != int64(64<<10) {
		t.Fatalf("tamanho efetivo %v, queria 65536", got)
	}
}

// Com o buffer cheio e ninguém lendo, o descarte do kernel aparece na conta.
func TestKernelDropsAreCounted(t *testing.T) {
	conn, err := listenUDP(t.Context(), "127.0.0.1:0", false)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if _, err := setReceiveBuffer(conn, 4<<10); err != nil {
		t.Fatal(err)
	}
	if n, err := kernelDrops(conn); n != 0 || err != nil {
		t.Fatalf("contador começou em %d (%v)", n, err)
	}
	c, err := net.Dial("udp", conn.LocalAddr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	const sent = 200
	for range sent {
		if _, err := c.Write(make([]byte, 540)); err != nil {
			t.Fatal(err)
		}
	}
	drops, err := kernelDrops(conn)
	if err != nil || drops == 0 || drops >= sent {
		t.Fatalf("descartes = %d (%v), queria entre 1 e %d", drops, err, sent-1)
	}
}
