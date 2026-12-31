package centralopsexporter

import (
	"bytes"
	"context"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/klauspost/compress/gzip"
	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/component/componenttest"
	"go.opentelemetry.io/collector/exporter"
	"go.opentelemetry.io/collector/exporter/exportertest"
	"go.opentelemetry.io/collector/extension/xextension/storage"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/plog"
	"go.uber.org/zap"
)

const testToken = "coi_1_teste"

var storageID = component.MustNewID("file_storage")

// ── servidor falso ──────────────────────────────────────────────────────────

type post struct {
	id       string
	body     string // corpo comprimido, para comparar os bytes
	messages []string
	status   int
	at       time.Time
}

// ingest imita o endpoint: reply decide o status; o corpo de sucesso é o real.
type ingest struct {
	*httptest.Server
	mu    sync.Mutex
	posts []post
	reply func(w http.ResponseWriter, p post) (status int)
}

func newIngest(t *testing.T, reply func(http.ResponseWriter, post) int) *ingest {
	s := &ingest{reply: reply}
	s.Server = httptest.NewTLSServer(http.HandlerFunc(s.handle))
	t.Cleanup(s.Close)
	return s
}

func (s *ingest) handle(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	p := post{id: r.Header.Get("X-CentralOps-Batch-Id"), body: string(raw), at: time.Now()}
	if zr, err := gzip.NewReader(bytes.NewReader(raw)); err == nil {
		lines, _ := io.ReadAll(zr)
		for l := range strings.SplitSeq(strings.TrimSuffix(string(lines), "\n"), "\n") {
			var e event
			if json.Unmarshal([]byte(l), &e) == nil {
				p.messages = append(p.messages, e.Message)
			}
		}
	}
	if r.Header.Get("Authorization") != "Bearer "+testToken {
		p.status = http.StatusUnauthorized
	} else {
		s.mu.Lock()
		reply := s.reply
		s.mu.Unlock()
		p.status = reply(w, p)
	}
	s.mu.Lock()
	s.posts = append(s.posts, p)
	s.mu.Unlock()
	w.WriteHeader(p.status)
	if p.status == http.StatusOK {
		fmt.Fprintf(w, `{"accepted":%d}`, len(p.messages))
	}
}

func (s *ingest) setReply(reply func(http.ResponseWriter, post) int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.reply = reply
}

func (s *ingest) all() []post {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.posts)
}

func (s *ingest) accepted() []post {
	return slices.DeleteFunc(s.all(), func(p post) bool { return p.status != http.StatusOK })
}

func always(status int) func(http.ResponseWriter, post) int {
	return func(http.ResponseWriter, post) int { return status }
}

// firstThen responde uma vez com first e depois sempre 200.
func firstThen(first func(http.ResponseWriter) int) func(http.ResponseWriter, post) int {
	var once sync.Once
	return func(w http.ResponseWriter, _ post) int {
		status := http.StatusOK
		once.Do(func() { status = first(w) })
		return status
	}
}

func (s *ingest) caFile(t testing.TB) string {
	path := filepath.Join(t.TempDir(), "ca.pem")
	block := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: s.Certificate().Raw})
	if err := os.WriteFile(path, block, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// ── disco falso ─────────────────────────────────────────────────────────────

var errDead = errors.New("processo morto")

// disk é o estado que sobrevive ao processo; cada client é uma vida do agente.
type disk struct {
	mu   sync.Mutex
	data map[string][]byte
}

func (d *disk) clone() *disk {
	d.mu.Lock()
	defer d.mu.Unlock()
	return &disk{data: maps.Clone(d.data)}
}

// life é a extensão de armazenamento de UMA vida. fail(n) decide se a n-ésima
// operação falha, o que simula tanto morte (falha dali em diante) quanto disco cheio.
type life struct {
	component.StartFunc
	component.ShutdownFunc
	disk *disk
	fail func(n int) error
	n    int
}

func (l *life) GetClient(context.Context, component.Kind, component.ID, string) (storage.Client, error) {
	return l, nil
}

func (l *life) Batch(_ context.Context, ops ...*storage.Operation) error {
	l.disk.mu.Lock()
	defer l.disk.mu.Unlock()
	l.n++
	if l.fail != nil {
		if err := l.fail(l.n); err != nil {
			return err
		}
	}
	for _, op := range ops {
		switch op.Type {
		case storage.Get:
			op.Value = slices.Clone(l.disk.data[op.Key])
		case storage.Set:
			l.disk.data[op.Key] = slices.Clone(op.Value)
		case storage.Delete:
			delete(l.disk.data, op.Key)
		}
	}
	return nil
}

func (l *life) Get(ctx context.Context, key string) ([]byte, error) {
	op := storage.GetOperation(key)
	err := l.Batch(ctx, op)
	return op.Value, err
}

func (l *life) Set(ctx context.Context, key string, value []byte) error {
	return l.Batch(ctx, storage.SetOperation(key, value))
}

func (l *life) Delete(ctx context.Context, key string) error {
	return l.Batch(ctx, storage.DeleteOperation(key))
}

func (*life) Close(context.Context) error { return nil }

type host map[component.ID]component.Component

func (h host) GetExtensions() map[component.ID]component.Component { return h }

// ── montagem ────────────────────────────────────────────────────────────────

func testConfig(endpoint, caFile string) *Config {
	cfg := createDefaultConfig().(*Config)
	cfg.Endpoint = endpoint + "/api/ingest/traffic"
	cfg.TLS.CAFile = caFile
	cfg.TokenEnv = "CENTRALOPS_INGEST_TOKEN"
	cfg.Queue.Storage = storageID
	return cfg
}

func startExporter(t testing.TB, cfg *Config, ext component.Component) (exporter.Logs, error) {
	t.Helper()
	set := exportertest.NewNopSettings(Type)
	set.Logger = zap.NewNop()
	e, err := NewFactory().CreateLogs(t.Context(), set, cfg)
	if err != nil {
		t.Fatal(err)
	}
	var h component.Host = componenttest.NewNopHost()
	if ext != nil {
		h = host{storageID: ext}
	}
	err = e.Start(t.Context(), h)
	o := &onceExporter{Logs: e}
	t.Cleanup(func() { _ = o.Shutdown(context.Background()) })
	return o, err
}

// onceExporter: o exporterhelper entra em pânico num segundo Shutdown, e há teste
// que encerra a primeira vida antes do Cleanup.
type onceExporter struct {
	exporter.Logs
	once sync.Once
}

func (o *onceExporter) Shutdown(ctx context.Context) (err error) {
	o.once.Do(func() { err = o.Logs.Shutdown(ctx) })
	return err
}

// run sobe um exportador com disco novo, já pronto para uso.
func run(t testing.TB, s *ingest) exporter.Logs {
	t.Helper()
	e, err := startExporter(t, testConfig(s.URL, s.caFile(t)), &life{disk: &disk{data: map[string][]byte{}}})
	if err != nil {
		t.Fatal(err)
	}
	return e
}

func makeLogs(messages ...string) plog.Logs {
	logs := plog.NewLogs()
	recs := logs.ResourceLogs().AppendEmpty().ScopeLogs().AppendEmpty().LogRecords()
	for _, m := range messages {
		r := recs.AppendEmpty()
		r.Body().SetStr(m)
		r.SetObservedTimestamp(pcommon.NewTimestampFromTime(time.Now()))
		r.Attributes().PutStr("net.peer.ip", "192.0.2.10")
		r.Attributes().PutStr("net.transport", "IP.UDP")
	}
	return logs
}

func numbered(prefix string, n int) []string {
	out := make([]string, n)
	for i := range out {
		out[i] = fmt.Sprintf("<189>%s seq=%d", prefix, i)
	}
	return out
}

func eventually(t testing.TB, what string, limit time.Duration, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(limit); time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
		if ok() {
			return
		}
	}
	t.Fatalf("não aconteceu em %s: %s", limit, what)
}

func TestMain(m *testing.M) {
	os.Setenv("CENTRALOPS_INGEST_TOKEN", testToken)
	if os.Getenv(childEnv) != "" {
		childMain()
		return
	}
	os.Exit(m.Run())
}

// ── contrato HTTP ───────────────────────────────────────────────────────────

// Nenhuma resposta que não seja o 2xx do endpoint tira o lote da fila, e a
// retentativa repete id e bytes.
func TestOnlyIngest2xxRemovesTheBatch(t *testing.T) {
	cases := map[string]func(http.ResponseWriter) int{
		"400":               func(http.ResponseWriter) int { return 400 },
		"401":               func(http.ResponseWriter) int { return 401 },
		"403":               func(http.ResponseWriter) int { return 403 },
		"404":               func(http.ResponseWriter) int { return 404 },
		"413 num evento só": func(http.ResponseWriter) int { return 413 },
		"500":               func(http.ResponseWriter) int { return 500 },
		"redirect": func(w http.ResponseWriter) int {
			w.Header().Set("Location", "/login")
			return 302
		},
		"2xx que não é do endpoint": func(w http.ResponseWriter) int {
			return 299 // sem corpo: só o 200 do servidor falso leva {"accepted": n}
		},
	}
	for name, first := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newIngest(t, firstThen(first))
			if err := run(t, s).ConsumeLogs(t.Context(), makeLogs("<13>a")); err != nil {
				t.Fatal(err)
			}
			eventually(t, "entrega depois da recusa", 10*time.Second, func() bool { return len(s.accepted()) == 1 })
			posts := s.all()
			if len(posts) != 2 || posts[0].id != posts[1].id || posts[0].body != posts[1].body {
				t.Fatalf("queria 2 POSTs iguais, veio %d: %q e %q", len(posts), posts[0].id, posts[1].id)
			}
		})
	}
}

func TestRetryAfterIsRespected(t *testing.T) {
	for name, value := range map[string]func() string{
		"segundos": func() string { return "3" },
		"data":     func() string { return time.Now().Add(4 * time.Second).UTC().Format(http.TimeFormat) },
	} {
		for _, status := range []int{429, 503} {
			t.Run(fmt.Sprint(name, status), func(t *testing.T) {
				t.Parallel()
				s := newIngest(t, firstThen(func(w http.ResponseWriter) int {
					w.Header().Set("Retry-After", value())
					return status
				}))
				if err := run(t, s).ConsumeLogs(t.Context(), makeLogs("<13>a")); err != nil {
					t.Fatal(err)
				}
				eventually(t, "entrega", 10*time.Second, func() bool { return len(s.accepted()) == 1 })
				posts := s.all()
				if gap := posts[1].at.Sub(posts[0].at); gap < 2900*time.Millisecond {
					t.Fatalf("voltou em %s, antes do Retry-After", gap)
				}
			})
		}
	}
}

func TestTokenFileIsReadAgain(t *testing.T) {
	s := newIngest(t, always(200))
	cfg := testConfig(s.URL, s.caFile(t))
	cfg.TokenEnv, cfg.TokenFile = "", filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(cfg.TokenFile, []byte("revogado\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	e, err := startExporter(t, cfg, &life{disk: &disk{data: map[string][]byte{}}})
	if err != nil {
		t.Fatal(err)
	}
	if err := e.ConsumeLogs(t.Context(), makeLogs("<13>a")); err != nil {
		t.Fatal(err)
	}
	eventually(t, "401 com o token velho", 5*time.Second, func() bool { return len(s.all()) > 0 })
	if err := os.WriteFile(cfg.TokenFile, []byte(testToken+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	eventually(t, "entrega com o token novo", 10*time.Second, func() bool { return len(s.accepted()) == 1 })
}

// ── divisão no 413 ──────────────────────────────────────────────────────────

func TestSplitOn413HasStableIDs(t *testing.T) {
	want := numbered("fw", 11)
	// O teto é de 3 eventos; "11" vira 0-4 e 5-10, e assim por diante.
	limit := func(p post) int {
		if len(p.messages) > 3 {
			return http.StatusRequestEntityTooLarge
		}
		return http.StatusOK
	}
	// Primeira vida: tudo que cabe é recusado com 503, então nada sai do disco.
	s := newIngest(t, func(_ http.ResponseWriter, p post) int {
		if status := limit(p); status != http.StatusOK {
			return status
		}
		return http.StatusServiceUnavailable
	})
	cfg, d := testConfig(s.URL, s.caFile(t)), &disk{data: map[string][]byte{}}
	e, err := startExporter(t, cfg, &life{disk: d})
	if err != nil {
		t.Fatal(err)
	}
	if err := e.ConsumeLogs(t.Context(), makeLogs(want...)); err != nil {
		t.Fatal(err)
	}
	eventually(t, "chegar ao primeiro pedaço que cabe", 5*time.Second, func() bool {
		posts := s.all()
		return len(posts) > 0 && posts[len(posts)-1].status == http.StatusServiceUnavailable
	})
	_ = e.Shutdown(t.Context())
	before := s.all()

	// Segunda vida sobre o MESMO disco: refaz a divisão do zero.
	failOnce := firstThen(func(http.ResponseWriter) int { return 503 })
	s.setReply(func(w http.ResponseWriter, p post) int {
		if status := limit(p); status != http.StatusOK {
			return status
		}
		if strings.HasSuffix(p.id, "-10") { // um 503 no meio não reenvia o que já foi aceito
			return failOnce(w, p)
		}
		return http.StatusOK
	})
	if _, err := startExporter(t, cfg, &life{disk: d.clone()}); err != nil {
		t.Fatal(err)
	}
	got := func() (m []string) {
		for _, p := range s.accepted() {
			m = append(m, p.messages...)
		}
		return m
	}
	eventually(t, "todos os pedaços", 10*time.Second, func() bool { return len(got()) >= len(want) })
	if !slices.Equal(got(), want) {
		t.Fatalf("eventos perdidos, repetidos ou fora de ordem: %q", got())
	}

	root := before[0].id
	bodies := map[string]string{}
	for _, p := range s.all() {
		if prev, seen := bodies[p.id]; seen && prev != p.body {
			t.Fatalf("id %s com dois corpos diferentes", p.id)
		}
		bodies[p.id] = p.body
	}
	for _, p := range before {
		if _, ok := bodies[p.id]; !ok {
			t.Fatalf("id %s não se repetiu depois da religada", p.id)
		}
	}
	ids := slices.Sorted(maps.Keys(bodies))
	wantIDs := []string{root, root + "-0", root + "-00", root + "-01", root + "-1", root + "-10", root + "-11"}
	if !slices.Equal(ids, wantIDs) {
		t.Fatalf("ids %q, queria %q", ids, wantIDs)
	}
	if n := len(root) + 1 + 15; n > 64 { // 2^15 > 20.000 eventos, o teto do servidor
		t.Fatalf("id derivado chega a %d caracteres", n)
	}
}

// ── fila ────────────────────────────────────────────────────────────────────

func TestFullQueueBlocksInsteadOfDropping(t *testing.T) {
	s := newIngest(t, always(503))
	cfg := testConfig(s.URL, s.caFile(t))
	cfg.Queue.MaxBytes = 400 // cabem poucos lotes de ~150 bytes
	e, err := startExporter(t, cfg, &life{disk: &disk{data: map[string][]byte{}}})
	if err != nil {
		t.Fatal(err)
	}
	const total = 10
	done := make(chan int, total)
	go func() {
		for i := range total {
			if e.ConsumeLogs(context.Background(), makeLogs(fmt.Sprint("<13>", i))) != nil {
				return
			}
			done <- i
		}
	}()
	time.Sleep(500 * time.Millisecond)
	if n := len(done); n == 0 || n == total {
		t.Fatalf("a fila devia aceitar alguns e bloquear; aceitou %d de %d", n, total)
	}
	s.setReply(always(200))
	eventually(t, "tudo entregue depois do bloqueio", 20*time.Second, func() bool { return len(s.accepted()) == total })
}

func TestDiskErrorBlocksInsteadOfDropping(t *testing.T) {
	s := newIngest(t, always(200))
	l := &life{disk: &disk{data: map[string][]byte{}}, fail: func(n int) error {
		if n == 2 { // 1 = leitura do estado na subida; 2 = gravação do lote
			return storage.ErrStorageFull
		}
		return nil
	}}
	e, err := startExporter(t, testConfig(s.URL, s.caFile(t)), l)
	if err != nil {
		t.Fatal(err)
	}
	if err := e.ConsumeLogs(t.Context(), makeLogs("<13>a")); err != nil {
		t.Fatal(err)
	}
	eventually(t, "entrega depois do erro de disco", 5*time.Second, func() bool { return len(s.accepted()) == 1 })
}

// O formato em disco é contrato entre versões: um item gravado hoje, com campo
// que esta versão não conhece, continua legível.
func TestQueueItemFormat(t *testing.T) {
	enc := encoding{zap.NewNop()}
	_, r, err := enc.Unmarshal([]byte(`{"id":"ABC","items":2,"novo":true}` + "\ncorpo\ncom quebra"))
	if err != nil {
		t.Fatal(err)
	}
	b := r.(*batch)
	if b.ID != "ABC" || b.ItemsCount() != 2 || string(b.body) != "corpo\ncom quebra" {
		t.Fatalf("item lido errado: %+v", b.part)
	}
	raw, err := enc.Marshal(t.Context(), r)
	if err != nil || string(raw) != `{"id":"ABC","items":2}`+"\ncorpo\ncom quebra" {
		t.Fatalf("item gravado errado: %q %v", raw, err)
	}
	if _, _, err := enc.Unmarshal([]byte("lixo")); err == nil {
		t.Fatal("lixo aceito como lote")
	}
}

func TestEventEncoding(t *testing.T) {
	s := newIngest(t, always(200))
	msg := "<189>a \"b\" \\ \u0085 \u2028 \x00 ção <x>"
	logs := makeLogs(msg)
	at := time.Date(2026, 12, 31, 10, 0, 0, 123456789, time.UTC)
	rec := logs.ResourceLogs().At(0).ScopeLogs().At(0).LogRecords().At(0)
	rec.SetObservedTimestamp(pcommon.NewTimestampFromTime(at))
	if err := run(t, s).ConsumeLogs(t.Context(), logs); err != nil {
		t.Fatal(err)
	}
	eventually(t, "entrega", 5*time.Second, func() bool { return len(s.accepted()) == 1 })
	zr, _ := gzip.NewReader(strings.NewReader(s.accepted()[0].body))
	line, _ := io.ReadAll(zr)
	want := `{"message":"<189>a \"b\" \\ \u0085 \u2028 \u0000 ção <x>","_agent":{"received_at":"2026-12-31T10:00:00.123456789Z","peer":"192.0.2.10","transport":"udp"}}` + "\n"
	if string(line) != want {
		t.Fatalf("\nveio  %s\nqueria %s", line, want)
	}
}

func TestValidate(t *testing.T) {
	ok := func() *Config { return testConfig("https://centralops.example.com", "") }
	if err := ok().Validate(); err != nil {
		t.Fatalf("configuração boa recusada: %v", err)
	}
	for name, change := range map[string]func(*Config){
		"http sem TLS":   func(c *Config) { c.Endpoint = "http://centralops.example.com/api/ingest/traffic" },
		"sem token":      func(c *Config) { c.TokenEnv = "" },
		"dois tokens":    func(c *Config) { c.TokenFile = "/run/secrets/token" },
		"sem disco":      func(c *Config) { c.Queue.Storage = component.ID{} },
		"fila minúscula": func(c *Config) { c.Queue.MaxBytes = 1 << 20 },
		"sem envio":      func(c *Config) { c.Queue.Consumers = 0 },
	} {
		cfg := ok()
		change(cfg)
		if cfg.Validate() == nil {
			t.Errorf("%s: aceito", name)
		}
	}
}
