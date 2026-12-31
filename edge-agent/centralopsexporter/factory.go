// Package centralopsexporter envia lotes de log ao endpoint de ingestão do
// CentralOps (POST /api/ingest/{stream}) com fila em disco.
//
// Garantia: um lote só sai do disco depois de um 2xx do servidor, e toda
// retentativa dele, inclusive depois de um kill -9, leva o mesmo
// X-CentralOps-Batch-Id e os mesmos bytes.
package centralopsexporter

import (
	"context"
	"errors"
	"net/url"
	"time"

	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/config/confighttp"
	"go.opentelemetry.io/collector/exporter"
)

// Type é o nome do componente na configuração do Collector.
var Type = component.MustNewType("centralops")

// minQueueBytes: um lote maior que a fila inteira esperaria por espaço para sempre.
const minQueueBytes = 64 << 20

// Config do exportador. Retentativa e bloqueio não são configuráveis de
// propósito: qualquer outro valor quebraria a garantia do pacote.
type Config struct {
	// endpoint (https://host/api/ingest/<stream>), tls, proxy_url, timeout…
	confighttp.ClientConfig `mapstructure:",squash"`

	// O token nunca é um valor da configuração: só o NOME da variável de ambiente
	// ou o caminho do arquivo. O arquivo é relido a cada envio (rotação sem reinício).
	TokenEnv  string `mapstructure:"token_env"`
	TokenFile string `mapstructure:"token_file"`

	Queue QueueConfig `mapstructure:"queue"`
}

// QueueConfig da fila em disco.
type QueueConfig struct {
	// Storage é a extensão file_storage, que precisa estar com fsync: true.
	Storage component.ID `mapstructure:"storage"`
	// MaxBytes de lotes já comprimidos. Cheia, a fila bloqueia quem entrega.
	MaxBytes int64 `mapstructure:"max_bytes"`
	// Consumers é o número de envios simultâneos.
	Consumers int `mapstructure:"consumers"`
}

// Validate implementa xconfmap.Validator.
func (c *Config) Validate() error {
	var errs []error
	if u, err := url.Parse(c.Endpoint); err != nil || u.Scheme != "https" || u.Host == "" {
		errs = append(errs, errors.New("endpoint precisa ser https://<host>/api/ingest/<stream>"))
	}
	if (c.TokenEnv == "") == (c.TokenFile == "") {
		errs = append(errs, errors.New("defina token_env ou token_file (um dos dois)"))
	}
	if c.Queue.Storage == (component.ID{}) {
		errs = append(errs, errors.New("queue.storage é obrigatório: sem disco não há garantia de entrega"))
	}
	if c.Queue.MaxBytes < minQueueBytes {
		errs = append(errs, errors.New("queue.max_bytes precisa ser de pelo menos 64 MiB"))
	}
	if c.Queue.Consumers < 1 {
		errs = append(errs, errors.New("queue.consumers precisa ser maior que zero"))
	}
	return errors.Join(errs...)
}

// NewFactory registra o exportador no Collector.
func NewFactory() exporter.Factory {
	return exporter.NewFactory(Type, createDefaultConfig,
		exporter.WithLogs(createLogs, component.StabilityLevelDevelopment))
}

func createDefaultConfig() component.Config {
	client := confighttp.NewDefaultClientConfig()
	client.Timeout = 60 * time.Second
	return &Config{
		ClientConfig: client,
		Queue:        QueueConfig{MaxBytes: 1 << 30, Consumers: 4},
	}
}

func createLogs(ctx context.Context, set exporter.Settings, cfg component.Config) (exporter.Logs, error) {
	return newLogsExporter(ctx, set, cfg.(*Config))
}
