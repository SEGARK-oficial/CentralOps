package centralopsexporter

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync"
	"time"

	"github.com/klauspost/compress/gzip"
	"go.opentelemetry.io/collector/exporter/exporterhelper"
	"go.opentelemetry.io/collector/exporter/exporterhelper/xexporterhelper"
	"go.opentelemetry.io/collector/pdata/plog"
	"go.uber.org/zap"
)

// part é um corpo pronto para o POST, com o id que o identifica no servidor.
type part struct {
	ID    string `json:"id"`
	Items int    `json:"items"`
	body  []byte // NDJSON em gzip
}

// batch é o item da fila: o corpo gravado em disco É o corpo enviado, então
// retentativa e religada repetem os mesmos bytes na mesma ordem. O servidor
// deduplica por (id do lote, posição), logo as duas coisas têm de ser estáveis.
type batch struct {
	part
	// pending é o que falta confirmar. Só diverge de part depois de um 413; vive
	// em memória, porque o disco guarda sempre o lote inteiro.
	pending []part
}

func (b *batch) ItemsCount() int { return b.Items }
func (b *batch) BytesSize() int  { return len(b.body) }

// MergeSplit nunca é chamado: o batching do exporterhelper fica desligado porque
// juntaria lotes já gravados e trocaria o id entre uma tentativa e outra.
func (b *batch) MergeSplit(context.Context, int, exporterhelper.RequestSizerType, xexporterhelper.Request) ([]xexporterhelper.Request, error) {
	return nil, errors.New("centralops: lote gravado não pode ser juntado nem dividido pela fila")
}

type event struct {
	Message string    `json:"message"`
	Agent   agentMeta `json:"_agent"`
}

// agentMeta leva o que só a borda sabe. O instante de recepção em nanossegundos
// ainda separa duas linhas idênticas num servidor que não conheça o batch-id e
// deduplique pelo conteúdo do evento.
type agentMeta struct {
	ReceivedAt string `json:"received_at"`
	Peer       string `json:"peer,omitempty"`
	Transport  string `json:"transport,omitempty"`
}

var gzipWriters = sync.Pool{New: func() any {
	w, _ := gzip.NewWriterLevel(io.Discard, gzip.BestSpeed)
	return w
}}

func compress(fill func(io.Writer) error) ([]byte, error) {
	var out bytes.Buffer
	zw := gzipWriters.Get().(*gzip.Writer)
	defer gzipWriters.Put(zw)
	zw.Reset(&out)
	if err := errors.Join(fill(zw), zw.Close()); err != nil {
		return nil, err
	}
	return out.Bytes(), nil
}

func newBatch(_ context.Context, logs plog.Logs) (xexporterhelper.Request, error) {
	body, err := compress(func(w io.Writer) error { return writeNDJSON(w, logs) })
	if err != nil {
		return nil, err
	}
	p := part{ID: rand.Text(), Items: logs.LogRecordCount(), body: body}
	return &batch{part: p, pending: []part{p}}, nil
}

func writeNDJSON(w io.Writer, logs plog.Logs) error {
	var line bytes.Buffer
	enc := json.NewEncoder(&line)
	enc.SetEscapeHTML(false) // "<189>" viraria "\u003c189\u003e" em toda linha
	for _, rl := range logs.ResourceLogs().All() {
		for _, sl := range rl.ScopeLogs().All() {
			for _, rec := range sl.LogRecords().All() {
				line.Reset()
				if err := enc.Encode(toEvent(rec)); err != nil {
					return err
				}
				// Servidor até a v2.30 separa as linhas com str.splitlines(), que também
				// quebra em U+0085; o JSON permite esse caractere cru dentro de um texto.
				raw := line.Bytes()
				if bytes.Contains(raw, nel) {
					raw = bytes.ReplaceAll(raw, nel, []byte(`\u0085`))
				}
				if _, err := w.Write(raw); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

var nel = []byte("\u0085")

func toEvent(rec plog.LogRecord) event {
	at := rec.ObservedTimestamp()
	if at == 0 {
		at = rec.Timestamp()
	}
	e := event{Message: rec.Body().AsString()}
	e.Agent.ReceivedAt = at.AsTime().Format(time.RFC3339Nano)
	// Nomes que o tcp_log grava com add_attributes; o UDP usa os mesmos.
	if v, ok := rec.Attributes().Get("net.peer.ip"); ok {
		e.Agent.Peer = v.Str()
	}
	if v, ok := rec.Attributes().Get("net.transport"); ok {
		e.Agent.Transport = strings.ToLower(strings.TrimPrefix(v.Str(), "IP."))
	}
	return e
}

// split corta o lote ao meio, sempre no mesmo ponto. O id de cada metade é o do
// pai mais o caminho até ela: "X" vira "X-0" e "X-1", "X-0" vira "X-00" e
// "X-01". Só depende do lote gravado, então refazer a divisão depois de uma
// queda repete os ids. Cabe em 64 caracteres até 2^37 eventos (26 do id + "-").
func (p part) split() (first, second part, err error) {
	zr, err := gzip.NewReader(bytes.NewReader(p.body))
	if err != nil {
		return part{}, part{}, err
	}
	raw, err := io.ReadAll(zr)
	if err != nil {
		return part{}, part{}, err
	}
	half := p.Items / 2
	cut := 0
	for range half {
		cut += bytes.IndexByte(raw[cut:], '\n') + 1
	}
	prefix := p.ID
	if !strings.Contains(prefix, "-") {
		prefix += "-"
	}
	first = part{ID: prefix + "0", Items: half}
	second = part{ID: prefix + "1", Items: p.Items - half}
	for _, h := range []struct {
		dst *part
		src []byte
	}{{&first, raw[:cut]}, {&second, raw[cut:]}} {
		h.dst.body, err = compress(func(w io.Writer) error { _, werr := w.Write(h.src); return werr })
		if err != nil {
			return part{}, part{}, err
		}
	}
	return first, second, nil
}

// encoding é o formato do item em disco: um cabeçalho JSON, "\n" e o corpo.
// É um contrato entre versões do agente: campo novo no cabeçalho tem de ser
// opcional, senão a volta automática de versão perde a fila.
type encoding struct{ logger *zap.Logger }

func (encoding) Marshal(_ context.Context, r xexporterhelper.Request) ([]byte, error) {
	b, ok := r.(*batch)
	if !ok {
		return nil, fmt.Errorf("centralops: item inesperado %T", r)
	}
	head, err := json.Marshal(b.part)
	if err != nil {
		return nil, err
	}
	return append(append(head, '\n'), b.body...), nil
}

func (e encoding) Unmarshal(raw []byte) (context.Context, xexporterhelper.Request, error) {
	head, body, _ := bytes.Cut(raw, []byte{'\n'})
	p := part{body: body}
	if err := json.Unmarshal(head, &p); err != nil || p.ID == "" {
		// O exporterhelper apaga o item ilegível e só avisa em nível debug.
		e.logger.Error("item da fila ilegível: lote perdido", zap.Int("bytes", len(raw)), zap.Error(err))
		return nil, nil, errors.New("centralops: item da fila ilegível")
	}
	return context.Background(), &batch{part: p, pending: []part{p}}, nil
}
