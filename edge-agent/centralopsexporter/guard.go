package centralopsexporter

import (
	"context"
	"maps"
	"sync"

	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/extension/xextension/storage"
)

// Ao religar, a fila do exporterhelper (v0.167.0, enqueueNotDispatchedReqs)
// APAGA do disco os lotes que estavam em voo e só depois os regrava no fim da
// fila. Um segundo kill -9 nesse intervalo perde os lotes, o que não é raro em
// laço de reinício. A guarda segura essa remoção até a fila terminar de subir:
// morrer no meio passa a custar um reenvio com o mesmo id, que o servidor
// deduplica, e não uma perda.
type recoveryGuard struct {
	mu       sync.Mutex
	client   storage.Client
	held     []*storage.Operation
	released bool
}

// release aplica a remoção segurada; a partir daqui a guarda é transparente.
func (g *recoveryGuard) release(ctx context.Context) error {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.released = true
	if len(g.held) == 0 {
		return nil
	}
	return g.client.Batch(ctx, g.held...)
}

// hold guarda ops se for a remoção em massa da retomada.
func (g *recoveryGuard) hold(ops []*storage.Operation) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.released {
		return false
	}
	for _, op := range ops {
		if op.Type != storage.Delete {
			return false
		}
	}
	g.held = append(g.held, ops...)
	return true
}

type guardedHost struct {
	component.Host
	storage component.ID
	guard   *recoveryGuard
}

func (h guardedHost) GetExtensions() map[component.ID]component.Component {
	exts := maps.Clone(h.Host.GetExtensions())
	if s, ok := exts[h.storage].(storage.Extension); ok {
		exts[h.storage] = guardedStorage{Extension: s, guard: h.guard}
	}
	return exts
}

type guardedStorage struct {
	storage.Extension
	guard *recoveryGuard
}

func (s guardedStorage) GetClient(ctx context.Context, kind component.Kind, id component.ID, name string) (storage.Client, error) {
	c, err := s.Extension.GetClient(ctx, kind, id, name)
	if err != nil {
		return nil, err
	}
	s.guard.client = c
	return guardedClient{Client: c, guard: s.guard}, nil
}

type guardedClient struct {
	storage.Client
	guard *recoveryGuard
}

func (c guardedClient) Batch(ctx context.Context, ops ...*storage.Operation) error {
	if c.guard.hold(ops) {
		return nil
	}
	return c.Client.Batch(ctx, ops...)
}
