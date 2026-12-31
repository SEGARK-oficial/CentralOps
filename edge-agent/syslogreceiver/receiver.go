package syslogreceiver

import (
	"context"
	"errors"
	"net"
	"net/netip"
	"sync"
	"time"

	"github.com/open-telemetry/opentelemetry-collector-contrib/receiver/tcplogreceiver"
	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/consumer"
	"go.opentelemetry.io/collector/receiver"
	"go.opentelemetry.io/otel/metric"
	"go.uber.org/zap"
)

const (
	maxDatagram = 64 << 10
	// shutdownGrace: quanto o encerramento espera uma fila cheia abrir espaço
	// antes de desistir do que só existe em memória. Cabe nos 10 s do Docker.
	shutdownGrace = 5 * time.Second
)

type syslogReceiver struct {
	cfg      *Config
	settings receiver.Settings
	batcher  *batcher
	tcp      receiver.Logs // nil sem o bloco tcp
	conns    []*net.UDPConn
	readers  sync.WaitGroup
	cancel   context.CancelFunc
	received metric.Int64Counter
	meter    metric.Meter
}

func newSyslogReceiver(ctx context.Context, set receiver.Settings, cfg *Config, next consumer.Logs) (*syslogReceiver, error) {
	r := &syslogReceiver{cfg: cfg, settings: set, meter: set.MeterProvider.Meter(Type.String())}
	var errR, errL error
	r.received, errR = r.meter.Int64Counter("centralops_agent_udp_received_datagrams",
		metric.WithDescription("Datagramas syslog lidos do socket."))
	lost, errL := r.meter.Int64Counter("centralops_agent_lost_events",
		metric.WithDescription("Eventos perdidos entre a memória e a fila em disco."))
	if err := errors.Join(errR, errL); err != nil {
		return nil, err
	}
	r.batcher = newBatcher(cfg.Batch, next, set.Logger, lost)
	if tcpCfg := cfg.TCP.Get(); tcpCfg != nil {
		sink, err := consumer.NewLogs(r.batcher.consumeTCP, consumer.WithCapabilities(consumer.Capabilities{MutatesData: true}))
		if err != nil {
			return nil, err
		}
		f := tcplogreceiver.NewFactory()
		tcpSet := set
		tcpSet.ID = component.NewIDWithName(f.Type(), set.ID.String())
		if r.tcp, err = f.CreateLogs(ctx, tcpSet, tcpCfg, sink); err != nil {
			return nil, err
		}
	}
	return r, nil
}

func (r *syslogReceiver) Start(_ context.Context, host component.Host) error {
	ctx, cancel := context.WithCancel(context.Background())
	r.cancel = cancel
	r.batcher.start(ctx)
	if r.tcp != nil {
		if err := r.tcp.Start(ctx, host); err != nil {
			return err
		}
	}
	udp := r.cfg.UDP.Get()
	if udp == nil {
		return nil
	}
	endpoint := udp.Endpoint
	for range udp.Sockets {
		conn, err := listenUDP(ctx, endpoint, udp.Sockets > 1)
		if err != nil {
			return err
		}
		r.conns = append(r.conns, conn)
		endpoint = conn.LocalAddr().String() // porta 0: os demais usam a que saiu
		r.setReceiveBuffer(conn, udp.ReceiveBufferBytes)
	}
	if err := r.observeDrops(); err != nil {
		return err
	}
	for _, conn := range r.conns {
		r.readers.Go(func() { r.read(conn) })
	}
	return nil
}

// setReceiveBuffer registra o que o kernel DEU, não o que foi pedido: acima de
// rmem_max ele corta sem erro, e o corte só aparece como perda numa rajada.
func (r *syslogReceiver) setReceiveBuffer(conn *net.UDPConn, want int) {
	got, err := setReceiveBuffer(conn, want)
	log := r.settings.Logger.With(zap.Stringer("endpoint", conn.LocalAddr()),
		zap.Int("requested_bytes", want), zap.Int("effective_bytes", got))
	switch {
	case err != nil:
		log.Warn("não foi possível ajustar o buffer do socket UDP", zap.Error(err))
	case got < want:
		log.Warn("buffer do socket UDP menor que o pedido: aumente net.core.rmem_max ou dê CAP_NET_ADMIN ao agente")
	default:
		log.Info("socket UDP pronto")
	}
}

func (r *syslogReceiver) observeDrops() error {
	_, err := r.meter.Int64ObservableCounter("centralops_agent_udp_kernel_drops",
		metric.WithDescription("Datagramas que o kernel descartou por buffer cheio."),
		metric.WithInt64Callback(func(_ context.Context, o metric.Int64Observer) error {
			var total int64
			for _, conn := range r.conns {
				n, err := kernelDrops(conn)
				if err != nil {
					// Socket fechado ou sistema sem o contador: melhor não ter a
					// série do que publicar um zero que ninguém mediu.
					return nil
				}
				total += int64(n)
			}
			o.Observe(total)
			return nil
		}))
	return err
}

func (r *syslogReceiver) read(conn *net.UDPConn) {
	buf := make([]byte, maxDatagram) // um por socket, reaproveitado a cada leitura
	var lastAddr netip.Addr
	var peer string
	for {
		n, from, err := conn.ReadFromUDPAddrPort(buf)
		if errors.Is(err, net.ErrClosed) {
			return
		}
		if err != nil {
			r.settings.Logger.Warn("erro de leitura no socket UDP", zap.Error(err))
			time.Sleep(10 * time.Millisecond) // erro persistente não vira laço quente
			continue
		}
		r.received.Add(context.Background(), 1)
		line := trimLine(buf[:n])
		if len(line) == 0 {
			continue
		}
		if a := from.Addr(); a != lastAddr {
			lastAddr, peer = a, a.Unmap().String()
		}
		r.batcher.addUDP(line, peer, time.Now())
	}
}

// trimLine tira só o terminador; o resto da linha é do servidor.
func trimLine(b []byte) []byte {
	for len(b) > 0 && (b[len(b)-1] == '\n' || b[len(b)-1] == '\r' || b[len(b)-1] == 0) {
		b = b[:len(b)-1]
	}
	return b
}

func (r *syslogReceiver) Shutdown(ctx context.Context) error {
	if r.cancel == nil {
		return nil // nunca subiu
	}
	defer time.AfterFunc(shutdownGrace, r.cancel).Stop()
	for _, conn := range r.conns {
		_ = conn.Close()
	}
	var err error
	if r.tcp != nil {
		err = r.tcp.Shutdown(ctx)
	}
	r.readers.Wait()
	r.batcher.close()
	r.cancel()
	return err
}
