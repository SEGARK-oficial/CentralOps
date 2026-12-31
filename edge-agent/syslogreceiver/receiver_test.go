package syslogreceiver

import (
	"context"
	"errors"
	"fmt"
	"net"
	"slices"
	"testing"
	"time"

	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/component/componenttest"
	"go.opentelemetry.io/collector/confmap"
	"go.opentelemetry.io/collector/consumer"
	"go.opentelemetry.io/collector/consumer/consumertest"
	"go.opentelemetry.io/collector/pdata/plog"
	"go.opentelemetry.io/collector/receiver/receivertest"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"
)

const lostMetric = "centralops_agent_lost_events"

func load(t *testing.T, conf map[string]any) *Config {
	t.Helper()
	cfg := createDefaultConfig().(*Config)
	if err := confmap.NewFromStringMap(conf).Unmarshal(cfg); err != nil {
		t.Fatal(err)
	}
	if err := cfg.Validate(); err != nil {
		t.Fatal(err)
	}
	return cfg
}

// start sobe o receptor nas portas livres do loopback.
func start(t *testing.T, cfg *Config, next consumer.Logs) (*syslogReceiver, *componenttest.Telemetry) {
	t.Helper()
	tel := componenttest.NewTelemetry()
	set := receivertest.NewNopSettings(Type)
	set.TelemetrySettings = tel.NewTelemetrySettings()
	set.ID = component.NewID(Type)
	r, err := newSyslogReceiver(t.Context(), set, cfg, next)
	if err != nil {
		t.Fatal(err)
	}
	if err := r.Start(t.Context(), componenttest.NewNopHost()); err != nil {
		t.Fatal(err)
	}
	return r, tel
}

func freeTCPAddr(t *testing.T) string {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().String()
}

func send(t *testing.T, network, addr string, lines ...string) {
	t.Helper()
	c, err := net.Dial(network, addr)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	for _, l := range lines {
		if _, err := c.Write([]byte(l)); err != nil {
			t.Fatal(err)
		}
	}
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(5 * time.Second); time.Now().Before(end); time.Sleep(5 * time.Millisecond) {
		if ok() {
			return
		}
	}
	t.Fatal("não aconteceu: ", what)
}

type line struct{ body, transport, peer string }

func lines(batches []plog.Logs) (out []line) {
	for _, b := range batches {
		for _, rl := range b.ResourceLogs().All() {
			for _, sl := range rl.ScopeLogs().All() {
				for _, r := range sl.LogRecords().All() {
					tr, _ := r.Attributes().Get("net.transport")
					ip, _ := r.Attributes().Get("net.peer.ip")
					out = append(out, line{r.Body().Str(), tr.Str(), ip.Str()})
				}
			}
		}
	}
	return out
}

// UDP e TCP saem no MESMO lote, com origem e transporte, e a linha segue crua.
func TestUDPAndTCPShareTheBatch(t *testing.T) {
	addr := freeTCPAddr(t)
	cfg := load(t, map[string]any{
		"udp":   map[string]any{"endpoint": "127.0.0.1:0", "sockets": 1},
		"tcp":   map[string]any{"listen_address": addr},
		"batch": map[string]any{"max_events": 4, "flush_interval": "1h"},
	})
	sink := &consumertest.LogsSink{}
	r, _ := start(t, cfg, sink)
	defer func() { _ = r.Shutdown(context.Background()) }()

	send(t, "udp", r.conns[0].LocalAddr().String(), "<13>um\r\n", "\n", "<13>dois \x00")
	send(t, "tcp", addr, "<13>três\n<13>quatro\n")
	eventually(t, "um lote de 4", func() bool { return sink.LogRecordCount() == 4 })
	if n := len(sink.AllLogs()); n != 1 {
		t.Fatalf("queria 1 lote, vieram %d", n)
	}
	got := lines(sink.AllLogs())
	for _, want := range []line{
		{"<13>um", "IP.UDP", "127.0.0.1"}, {"<13>dois ", "IP.UDP", "127.0.0.1"},
		{"<13>três", "IP.TCP", "127.0.0.1"}, {"<13>quatro", "IP.TCP", "127.0.0.1"},
	} {
		if !slices.Contains(got, want) {
			t.Errorf("faltou %+v em %+v", want, got)
		}
	}
}

func TestBatchLimits(t *testing.T) {
	for name, tc := range map[string]struct {
		batch map[string]any
		want  []int
	}{
		"eventos": {map[string]any{"max_events": 2, "flush_interval": "1h"}, []int{2, 2}},
		"bytes":   {map[string]any{"max_bytes": 25, "flush_interval": "1h"}, []int{3}},
		"tempo":   {map[string]any{"flush_interval": "20ms"}, []int{4}},
	} {
		t.Run(name, func(t *testing.T) {
			cfg := load(t, map[string]any{"udp": map[string]any{"endpoint": "127.0.0.1:0", "sockets": 1}, "batch": tc.batch})
			sink := &consumertest.LogsSink{}
			b := newBatcher(cfg.Batch, sink, componenttest.NewNopTelemetrySettings().Logger, nil)
			for range 4 {
				b.addUDP([]byte("dez bytes!"), "192.0.2.10", time.Now())
			}
			b.start(t.Context())
			defer b.close()
			eventually(t, name, func() bool {
				var got []int
				for _, l := range sink.AllLogs() {
					got = append(got, l.LogRecordCount())
				}
				return slices.Equal(got, tc.want)
			})
		})
	}
}

// Fila cheia a jusante segura o TCP; quando ela abre, nada faltou.
func TestTCPBackpressureLosesNothing(t *testing.T) {
	const total = 500
	open := make(chan struct{})
	sink := &consumertest.LogsSink{}
	next, _ := consumer.NewLogs(func(ctx context.Context, l plog.Logs) error {
		<-open
		return sink.ConsumeLogs(ctx, l)
	})
	addr := freeTCPAddr(t)
	cfg := load(t, map[string]any{
		"tcp":   map[string]any{"listen_address": addr},
		"batch": map[string]any{"max_events": 10, "flush_interval": "10ms"},
	})
	r, _ := start(t, cfg, next)
	defer func() { _ = r.Shutdown(context.Background()) }()
	msgs := make([]string, total)
	for i := range msgs {
		msgs[i] = fmt.Sprintf("<13>seq=%d\n", i)
	}
	send(t, "tcp", addr, msgs...)
	time.Sleep(300 * time.Millisecond)
	if n := sink.LogRecordCount(); n != 0 {
		t.Fatalf("%d eventos passaram pela fila fechada", n)
	}
	close(open)
	eventually(t, "todos os eventos", func() bool { return sink.LogRecordCount() >= total })
	seen := map[string]bool{}
	for _, l := range lines(sink.AllLogs()) {
		seen[l.body] = true
	}
	if len(seen) != total {
		t.Fatalf("%d eventos distintos, queria %d", len(seen), total)
	}
}

func TestShutdownFlushesMemory(t *testing.T) {
	cfg := load(t, map[string]any{
		"udp":   map[string]any{"endpoint": "127.0.0.1:0", "sockets": 1},
		"batch": map[string]any{"flush_interval": "1h"},
	})
	sink := &consumertest.LogsSink{}
	r, tel := start(t, cfg, sink)
	send(t, "udp", r.conns[0].LocalAddr().String(), "<13>a", "<13>b")
	eventually(t, "leitura do socket", func() bool {
		return sum(t, tel, "centralops_agent_udp_received_datagrams") == 2
	})
	if err := r.Shutdown(t.Context()); err != nil {
		t.Fatal(err)
	}
	if n := sink.LogRecordCount(); n != 2 {
		t.Fatalf("o encerramento entregou %d de 2", n)
	}
}

// Encerrar com a fila cheia não pode travar o processo; o que só existia em
// memória é contado, não some calado.
func TestShutdownWithFullQueueCountsLoss(t *testing.T) {
	next, _ := consumer.NewLogs(func(ctx context.Context, _ plog.Logs) error {
		<-ctx.Done()
		return errors.New("fila cheia")
	})
	cfg := load(t, map[string]any{
		"udp":   map[string]any{"endpoint": "127.0.0.1:0", "sockets": 1},
		"batch": map[string]any{"max_events": 1},
	})
	r, tel := start(t, cfg, next)
	send(t, "udp", r.conns[0].LocalAddr().String(), "<13>a", "<13>b", "<13>c")
	eventually(t, "leitura do socket", func() bool {
		return sum(t, tel, "centralops_agent_udp_received_datagrams") == 3
	})
	began := time.Now()
	if err := r.Shutdown(t.Context()); err != nil {
		t.Fatal(err)
	}
	if took := time.Since(began); took > shutdownGrace+2*time.Second {
		t.Fatalf("encerrou em %s", took)
	}
	if n := sum(t, tel, lostMetric); n != 3 {
		t.Fatalf("contou %d perdidos, queria 3", n)
	}
}

func TestValidate(t *testing.T) {
	udp := map[string]any{"endpoint": "127.0.0.1:0"}
	for name, conf := range map[string]map[string]any{
		"sem fonte":           {},
		"udp sem porta":       {"udp": map[string]any{"endpoint": ""}},
		"zero sockets":        {"udp": map[string]any{"endpoint": "127.0.0.1:0", "sockets": 0}},
		"acima do servidor":   {"udp": udp, "batch": map[string]any{"max_events": 20001}},
		"sem intervalo":       {"udp": udp, "batch": map[string]any{"flush_interval": "0s"}},
		"lote de zero bytes":  {"udp": udp, "batch": map[string]any{"max_bytes": 0}},
		"lote de zero linhas": {"udp": udp, "batch": map[string]any{"max_events": 0}},
	} {
		cfg := createDefaultConfig().(*Config)
		if err := confmap.NewFromStringMap(conf).Unmarshal(cfg); err != nil {
			t.Fatal(err)
		}
		if cfg.Validate() == nil {
			t.Errorf("%s: aceito", name)
		}
	}
}

func sum(t *testing.T, tel *componenttest.Telemetry, name string) (total int64) {
	t.Helper()
	m, err := tel.GetMetric(name)
	if err != nil {
		return 0
	}
	for _, p := range m.Data.(metricdata.Sum[int64]).DataPoints {
		total += p.Value
	}
	return total
}
