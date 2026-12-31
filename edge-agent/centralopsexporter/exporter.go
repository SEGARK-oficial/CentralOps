package centralopsexporter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/config/configoptional"
	"go.opentelemetry.io/collector/config/configretry"
	"go.opentelemetry.io/collector/config/configstorage"
	"go.opentelemetry.io/collector/consumer/consumererror"
	"go.opentelemetry.io/collector/exporter"
	"go.opentelemetry.io/collector/exporter/exporterhelper"
	"go.opentelemetry.io/collector/exporter/exporterhelper/xexporterhelper"
	"go.opentelemetry.io/collector/pdata/plog"
	"go.opentelemetry.io/otel/metric"
	"go.uber.org/zap"
)

var errTooLarge = errors.New("servidor respondeu 413")

// maxRetryInterval também é o teto do Retry-After: o exporterhelper corta nele o
// que o servidor pedir. O CentralOps pede no máximo 60 s.
const maxRetryInterval = time.Minute

type logsExporter struct {
	exporter.Logs // fila, retentativa e métricas do exporterhelper

	cfg      *Config
	settings component.TelemetrySettings
	agent    string
	client   *http.Client
	stop     context.CancelFunc
	stopped  context.Context
	rejected metric.Int64Counter
}

func newLogsExporter(ctx context.Context, set exporter.Settings, cfg *Config) (exporter.Logs, error) {
	e := &logsExporter{cfg: cfg, settings: set.TelemetrySettings, agent: set.BuildInfo.Command + "/" + set.BuildInfo.Version}
	e.stopped, e.stop = context.WithCancel(context.Background())
	var err error
	e.rejected, err = set.MeterProvider.Meter(Type.String()).Int64Counter("centralops_agent_rejected_events",
		metric.WithDescription("Eventos que o servidor recusou dentro de um lote aceito (207)."))
	if err != nil {
		return nil, err
	}

	retry := configretry.NewDefaultBackOffConfig()
	retry.InitialInterval = time.Second
	retry.MaxInterval = maxRetryInterval
	retry.MaxElapsedTime = 0 // sem limite

	queue := exporterhelper.NewDefaultQueueConfig()
	queue.Sizer = exporterhelper.RequestSizerTypeBytes
	queue.QueueSize = cfg.Queue.MaxBytes
	queue.NumConsumers = cfg.Queue.Consumers
	queue.BlockOnOverflow = true
	queue.StorageID = configoptional.Some(configstorage.ID(cfg.Queue.Storage))
	queue.Batch = configoptional.None[exporterhelper.BatchConfig]()

	e.Logs, err = xexporterhelper.NewLogsRequest(ctx, set, newBatch, e.push,
		exporterhelper.WithStart(e.startClient),
		exporterhelper.WithRetry(retry),
		// O timeout é por POST (cliente HTTP), não pelo lote: um 413 vira vários POSTs.
		exporterhelper.WithTimeout(exporterhelper.TimeoutConfig{}),
		xexporterhelper.WithQueueBatch(configoptional.Some(queue),
			xexporterhelper.QueueBatchSettings{Encoding: encoding{set.Logger}}))
	return e, err
}

func (e *logsExporter) startClient(ctx context.Context, host component.Host) error {
	if e.cfg.TokenEnv != "" && os.Getenv(e.cfg.TokenEnv) == "" {
		return fmt.Errorf("variável de ambiente %s (token de ingestão) está vazia", e.cfg.TokenEnv)
	}
	client, err := e.cfg.ToClient(ctx, host.GetExtensions(), e.settings)
	if err != nil {
		return err
	}
	// Seguir um 302 trocaria o POST por GET, e o 200 da página de destino
	// apagaria da fila um lote que ninguém gravou.
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	e.client = client
	return nil
}

// Start protege os lotes em voo durante a retomada da fila (ver guard.go).
func (e *logsExporter) Start(ctx context.Context, host component.Host) error {
	g := &recoveryGuard{}
	if err := e.Logs.Start(ctx, guardedHost{Host: host, storage: e.cfg.Queue.Storage, guard: g}); err != nil {
		return err
	}
	return g.release(ctx)
}

// Shutdown interrompe os POSTs em andamento; os lotes deles continuam em disco.
func (e *logsExporter) Shutdown(ctx context.Context) error {
	e.stop()
	return e.Logs.Shutdown(ctx)
}

// ConsumeLogs só volta com o lote gravado em disco. A fila cheia já bloqueia no
// exporterhelper; aqui o disco cheio passa a bloquear também, em vez de descartar.
func (e *logsExporter) ConsumeLogs(ctx context.Context, logs plog.Logs) error {
	for {
		err := e.Logs.ConsumeLogs(ctx, logs)
		if err == nil || consumererror.IsPermanent(err) {
			return err
		}
		select {
		case <-ctx.Done():
			return err
		case <-time.After(time.Second):
		}
	}
}

// push envia o lote. Erro nunca é "permanente" para o exporterhelper: isso
// apagaria o lote da fila. 400, 401, 404… são retentados até alguém corrigir.
func (e *logsExporter) push(ctx context.Context, r xexporterhelper.Request) error {
	b := r.(*batch)
	for len(b.pending) > 0 {
		p := b.pending[0]
		err := e.post(ctx, p)
		switch {
		case err == nil:
			b.pending = b.pending[1:]
		case errors.Is(err, errTooLarge) && p.Items > 1:
			first, second, serr := p.split()
			if serr != nil {
				return serr
			}
			e.settings.Logger.Warn("lote recusado por tamanho, dividindo",
				zap.String("batch_id", p.ID), zap.Int("events", p.Items), zap.Int("bytes", len(p.body)))
			b.pending = append([]part{first, second}, b.pending[1:]...)
		default:
			return fmt.Errorf("lote %s: %w", p.ID, err)
		}
	}
	return nil
}

func (e *logsExporter) post(ctx context.Context, p part) error {
	token, err := e.token()
	if err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	defer context.AfterFunc(e.stopped, cancel)()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, e.cfg.Endpoint, bytes.NewReader(p.body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/x-ndjson")
	req.Header.Set("Content-Encoding", "gzip")
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("User-Agent", e.agent)
	req.Header.Set("X-CentralOps-Batch-Id", p.ID)
	resp, err := e.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	if err != nil {
		return err
	}
	switch {
	case resp.StatusCode/100 == 2:
		return e.confirm(ctx, p, body)
	case resp.StatusCode == http.StatusRequestEntityTooLarge:
		return errTooLarge
	case resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden:
		err = fmt.Errorf("token de ingestão recusado (%s); a fila continua em disco até o token ser trocado", resp.Status)
	default:
		err = fmt.Errorf("servidor respondeu %s: %.200q", resp.Status, body)
	}
	if wait := retryAfter(resp.Header.Get("Retry-After")); wait > 0 {
		return exporterhelper.NewThrottleRetry(err, wait)
	}
	return err
}

// confirm só aceita o 2xx que veio mesmo do endpoint de ingestão: um proxy que
// responda 200 com uma página qualquer não pode esvaziar a fila.
func (e *logsExporter) confirm(ctx context.Context, p part, body []byte) error {
	var r struct {
		Accepted    *int64 `json:"accepted"`
		ParseErrors int64  `json:"parse_errors"`
		TypeErrors  int64  `json:"type_errors"`
		Oversized   int64  `json:"oversized"`
		Detail      string `json:"error_detail"`
	}
	if err := json.Unmarshal(body, &r); err != nil || r.Accepted == nil {
		return fmt.Errorf("resposta 2xx não é do endpoint de ingestão: %.200q", body)
	}
	if n := r.ParseErrors + r.TypeErrors + r.Oversized; n > 0 {
		e.rejected.Add(ctx, n)
		e.settings.Logger.Warn("servidor recusou eventos do lote",
			zap.String("batch_id", p.ID), zap.Int64("events", n), zap.String("detail", r.Detail))
	}
	return nil
}

func (e *logsExporter) token() (string, error) {
	if e.cfg.TokenEnv != "" {
		return os.Getenv(e.cfg.TokenEnv), nil
	}
	raw, err := os.ReadFile(e.cfg.TokenFile)
	if err != nil {
		return "", err
	}
	token := strings.TrimSpace(string(raw))
	if token == "" {
		return "", fmt.Errorf("arquivo de token %s está vazio", e.cfg.TokenFile)
	}
	return token, nil
}

// retryAfter aceita as duas formas da RFC 9110: segundos ou data.
func retryAfter(v string) time.Duration {
	if s, err := strconv.Atoi(v); err == nil {
		return time.Duration(s) * time.Second
	}
	if at, err := http.ParseTime(v); err == nil {
		return time.Until(at)
	}
	return 0
}
