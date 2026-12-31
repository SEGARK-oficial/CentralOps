// Package syslogreceiver recebe syslog por UDP e TCP/TLS e entrega em lotes.
//
// O UDP é próprio porque o udp_log do contrib (v0.167.0) abre um socket só, sem
// SO_REUSEPORT, sem SO_RCVBUF e sem contar o que o kernel descarta. O TCP/TLS é o
// tcp_log do contrib, inteiro; só o agrupamento em lotes muda.
//
// A linha segue crua para o servidor: quem interpreta syslog é ele, num lugar só.
package syslogreceiver

import (
	"context"
	"errors"
	"time"

	"github.com/open-telemetry/opentelemetry-collector-contrib/receiver/tcplogreceiver"
	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/config/configoptional"
	"go.opentelemetry.io/collector/consumer"
	"go.opentelemetry.io/collector/receiver"
)

// Type é o nome do componente na configuração do Collector.
var Type = component.MustNewType("centralops_syslog")

// Config do receptor: ao menos um de udp e tcp.
type Config struct {
	UDP configoptional.Optional[UDPConfig] `mapstructure:"udp"`
	// TCP aceita as opções do tcp_log (listen_address, tls, max_log_size…).
	TCP   configoptional.Optional[tcplogreceiver.TCPLogConfig] `mapstructure:"tcp"`
	Batch BatchConfig                                          `mapstructure:"batch"`
}

// UDPConfig do receptor UDP.
type UDPConfig struct {
	Endpoint string `mapstructure:"endpoint"`
	// Sockets na mesma porta (SO_REUSEPORT, só Linux). O kernel escolhe o socket pelo
	// par de endereços: um remetente único cai sempre no mesmo.
	Sockets int `mapstructure:"sockets"`
	// ReceiveBufferBytes é o SO_RCVBUF pedido por socket. O kernel corta em
	// net.core.rmem_max, a menos que o processo tenha CAP_NET_ADMIN.
	ReceiveBufferBytes int `mapstructure:"receive_buffer_bytes"`
}

// BatchConfig: o lote sai no primeiro limite atingido. O servidor aceita 600
// requisições por minuto por integração, então lote pequeno demais vira 429.
type BatchConfig struct {
	MaxEvents     int           `mapstructure:"max_events"`
	MaxBytes      int           `mapstructure:"max_bytes"`
	FlushInterval time.Duration `mapstructure:"flush_interval"`
}

// Validate implementa xconfmap.Validator.
func (c *Config) Validate() error {
	var errs []error
	if !c.UDP.HasValue() && !c.TCP.HasValue() {
		errs = append(errs, errors.New("defina udp, tcp ou os dois"))
	}
	if u := c.UDP.Get(); u != nil {
		if u.Endpoint == "" {
			errs = append(errs, errors.New("udp.endpoint é obrigatório"))
		}
		if u.Sockets < 1 || u.ReceiveBufferBytes < 1 {
			errs = append(errs, errors.New("udp.sockets e udp.receive_buffer_bytes precisam ser maiores que zero"))
		}
	}
	if c.Batch.MaxEvents < 1 || c.Batch.MaxEvents > 20_000 {
		errs = append(errs, errors.New("batch.max_events precisa ficar entre 1 e 20000 (teto do servidor)"))
	}
	if c.Batch.MaxBytes < 1 || c.Batch.FlushInterval <= 0 {
		errs = append(errs, errors.New("batch.max_bytes e batch.flush_interval precisam ser maiores que zero"))
	}
	return errors.Join(errs...)
}

// NewFactory registra o receptor no Collector.
func NewFactory() receiver.Factory {
	return receiver.NewFactory(Type, createDefaultConfig,
		receiver.WithLogs(createLogs, component.StabilityLevelDevelopment))
}

func createDefaultConfig() component.Config {
	tcp := tcplogreceiver.NewFactory().CreateDefaultConfig().(*tcplogreceiver.TCPLogConfig)
	tcp.InputConfig.AddAttributes = true   // sem isto o IP da fonte se perde
	tcp.InputConfig.MaxLogSize = 64 * 1024 // o mesmo teto do receptor do servidor
	return &Config{
		UDP: configoptional.Default(UDPConfig{Endpoint: "0.0.0.0:514", Sockets: 2, ReceiveBufferBytes: 8 << 20}),
		TCP: configoptional.Default(*tcp),
		Batch: BatchConfig{
			MaxEvents:     5000,
			MaxBytes:      4 << 20,
			FlushInterval: time.Second,
		},
	}
}

func createLogs(ctx context.Context, set receiver.Settings, cfg component.Config, next consumer.Logs) (receiver.Logs, error) {
	return newSyslogReceiver(ctx, set, cfg.(*Config), next)
}
