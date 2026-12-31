package centralopsexporter

import (
	"bufio"
	"context"
	"fmt"
	"math/rand/v2"
	"net/http"
	"os"
	"os/exec"
	"slices"
	"testing"
	"time"

	"github.com/open-telemetry/opentelemetry-collector-contrib/extension/storage/filestorage"
	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/exporter/exportertest"
	"go.opentelemetry.io/collector/extension"
	"go.opentelemetry.io/collector/extension/extensiontest"
)

// O binário de teste vira o agente quando esta variável existe: é o único jeito
// de dar um kill -9 de verdade, com o bbolt e o fsync reais no caminho.
const childEnv = "AGENT_CHILD_ENDPOINT"

const batchesPerLife, eventsPerBatch = 12, 50

func fileStorage(dir string) (extension.Extension, error) {
	f := filestorage.NewFactory()
	cfg := f.CreateDefaultConfig().(*filestorage.Config)
	cfg.Directory, cfg.FSync = dir, true
	return f.Create(context.Background(), extensiontest.NewNopSettings(f.Type()), cfg)
}

func childMain() {
	die := func(err error) {
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}
	ext, err := fileStorage(os.Getenv("AGENT_CHILD_DIR"))
	die(err)
	cfg := testConfig(os.Getenv(childEnv), os.Getenv("AGENT_CHILD_CA"))
	set := exportertest.NewNopSettings(Type)
	set.ID = component.NewID(Type) // o nome do componente é o nome do arquivo da fila
	e, err := NewFactory().CreateLogs(context.Background(), set, cfg)
	die(err)
	die(e.Start(context.Background(), host{storageID: ext}))
	if life := os.Getenv("AGENT_CHILD_LIFE"); life != "" {
		for i := range batchesPerLife {
			die(e.ConsumeLogs(context.Background(), makeLogs(numbered(fmt.Sprintf("vida=%s lote=%d", life, i), eventsPerBatch)...)))
		}
	}
	fmt.Println("gravado")
	select {}
}

func spawn(t *testing.T, s *ingest, ca, dir, life string) *exec.Cmd {
	t.Helper()
	cmd := exec.Command(os.Args[0])
	cmd.Env = append(os.Environ(), childEnv+"="+s.URL, "AGENT_CHILD_CA="+ca, "AGENT_CHILD_DIR="+dir, "AGENT_CHILD_LIFE="+life)
	cmd.Stderr = os.Stderr
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })
	if line, err := bufio.NewReader(out).ReadString('\n'); line != "gravado\n" {
		t.Fatalf("agente filho não gravou: %q %v", line, err)
	}
	return cmd
}

// kill -9 no meio do envio, várias vidas seguidas sobre o mesmo disco: tudo que
// foi gravado chega, e um id nunca aparece com outro conteúdo.
func TestSameIDAndBytesAfterKill9(t *testing.T) {
	const lives = 4
	// Metade dos POSTs é gravada pelo servidor sem que o agente fique sabendo:
	// a resposta demora e o kill chega antes.
	s := newIngest(t, func(_ http.ResponseWriter, p post) int {
		time.Sleep(time.Duration(rand.IntN(40)) * time.Millisecond)
		if rand.IntN(3) == 0 {
			return http.StatusServiceUnavailable
		}
		return http.StatusOK
	})
	ca, dir := s.caFile(t), t.TempDir()
	for life := range lives {
		cmd := spawn(t, s, ca, dir, fmt.Sprint(life))
		time.Sleep(time.Duration(rand.IntN(60)) * time.Millisecond)
		if err := cmd.Process.Kill(); err != nil { // SIGKILL
			t.Fatal(err)
		}
		_ = cmd.Wait()
	}
	s.setReply(always(http.StatusOK))
	spawn(t, s, ca, dir, "") // última vida: só escoa

	want := lives * batchesPerLife
	contents := func() map[string]post {
		byID := map[string]post{}
		for _, p := range s.accepted() {
			byID[p.id] = p
		}
		return byID
	}
	t.Cleanup(func() { t.Logf("ids aceitos: %d de %d; POSTs: %d", len(contents()), want, len(s.all())) })
	eventually(t, "todos os lotes gravados chegarem", 30*time.Second, func() bool { return len(contents()) >= want })
	time.Sleep(200 * time.Millisecond) // um id a mais seria um lote renomeado
	if got := len(contents()); got != want {
		t.Fatalf("%d ids aceitos para %d lotes gravados", got, want)
	}
	bodies, repeated := map[string]string{}, 0
	for _, p := range s.all() {
		if prev, seen := bodies[p.id]; seen {
			repeated++
			if prev != p.body {
				t.Fatalf("lote %s voltou com outro conteúdo", p.id)
			}
		}
		bodies[p.id] = p.body
	}
	if repeated == 0 {
		t.Fatal("nenhum reenvio aconteceu: o teste não exercitou nada")
	}
	seen := map[string]bool{}
	for _, p := range contents() {
		for _, m := range p.messages {
			if seen[m] {
				t.Fatalf("evento repetido sob ids diferentes: %s", m)
			}
			seen[m] = true
		}
	}
	if len(seen) != want*eventsPerBatch {
		t.Fatalf("%d eventos distintos, queria %d", len(seen), want*eventsPerBatch)
	}
}

// Morre em CADA escrita da retomada. Sem recoveryGuard, os lotes em voo somem
// quando a morte cai entre a remoção e a regravação que o exporterhelper faz.
func TestCrashAtEveryRecoveryWrite(t *testing.T) {
	s := newIngest(t, always(http.StatusServiceUnavailable))
	cfg := testConfig(s.URL, s.caFile(t))

	// Vida 1: seis lotes gravados, quatro em voo (Consumers), nenhum aceito.
	first := &disk{data: map[string][]byte{}}
	e, err := startExporter(t, cfg, &life{disk: first})
	if err != nil {
		t.Fatal(err)
	}
	for i := range 6 {
		if err := e.ConsumeLogs(t.Context(), makeLogs(fmt.Sprint("<13>lote ", i))); err != nil {
			t.Fatal(err)
		}
	}
	eventually(t, "quatro lotes em voo", 5*time.Second, func() bool { return len(s.all()) >= cfg.Queue.Consumers })
	base := first.clone()

	for deadAfter := range 14 {
		t.Run(fmt.Sprintf("morte depois de %d operações", deadAfter), func(t *testing.T) {
			d := base.clone()
			// Vida 2: morre no meio da subida.
			dying := &life{disk: d, fail: func(n int) error {
				if n > deadAfter {
					return errDead
				}
				return nil
			}}
			refuse := newIngest(t, always(http.StatusServiceUnavailable))
			_, _ = startExporter(t, testConfig(refuse.URL, refuse.caFile(t)), dying)

			// Vida 3: sobe normal sobre o que sobrou no disco.
			ok := newIngest(t, always(http.StatusOK))
			if _, err := startExporter(t, testConfig(ok.URL, ok.caFile(t)), &life{disk: d.clone()}); err != nil {
				t.Fatal(err)
			}
			delivered := func() []string {
				var m []string
				for _, p := range ok.accepted() {
					m = append(m, p.messages...)
				}
				slices.Sort(m)
				return slices.Compact(m)
			}
			for end := time.Now().Add(2 * time.Second); len(delivered()) < 6 && time.Now().Before(end); {
				time.Sleep(5 * time.Millisecond)
			}
			if got := delivered(); len(got) != 6 {
				t.Fatalf("lotes perdidos na retomada: só chegaram %q", got)
			}
		})
	}
}

var _ component.Host = host{}
