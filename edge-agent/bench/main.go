// Bancada do agente: servidor de ingestão falso e gerador de syslog.
// Quem monta os cenários é o run.sh.
package main

import (
	"bytes"
	"compress/gzip"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"math/big"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

func main() {
	if len(os.Args) < 2 {
		log.Fatal("uso: bench servidor|gerador [opções]")
	}
	fs := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	switch os.Args[1] {
	case "servidor":
		s := &server{seen: map[int]bool{}, batches: map[string]bool{}}
		fs.StringVar(&s.ca, "ca", "/shared/ca.pem", "onde gravar o certificado")
		fs.StringVar(&s.host, "host", "servidor", "nome no certificado")
		fs.StringVar(&s.agent, "agente", "", "URL das métricas do agente")
		fs.DurationVar(&s.delay, "demora", 5*time.Millisecond, "tempo até confirmar um lote")
		fs.IntVar(&s.rpm, "rpm", 600, "requisições por minuto, como o limite do CentralOps")
		fs.DurationVar(&s.downAt, "cai-em", 0, "derruba o servidor tanto tempo depois do primeiro lote")
		fs.DurationVar(&s.downFor, "cai-por", 0, "por quanto tempo")
		_ = fs.Parse(os.Args[2:])
		s.run()
	case "gerador":
		addr := fs.String("addr", "agente:514", "destino")
		eps := fs.Int("eps", 10000, "eventos por segundo")
		secs := fs.Float64("seg", 40, "duração")
		sources := fs.Int("fontes", 1, "sockets de origem")
		_ = fs.Parse(os.Args[2:])
		generate(*addr, *eps, *secs, *sources)
	}
}

// ── servidor falso ──────────────────────────────────────────────────────────

type server struct {
	ca, host, agent string
	delay           time.Duration
	rpm             int
	downAt, downFor time.Duration

	mu       sync.Mutex
	first    sync.Once
	http     *http.Server
	window   time.Time
	inWindow int
	seen     map[int]bool    // seq já recebida
	batches  map[string]bool // X-CentralOps-Batch-Id já gravado
	stats    stats
}

type stats struct {
	Posts      int `json:"posts"`
	Raw        int `json:"recebidos"`          // eventos em lotes aceitos, com repetição
	Unique     int `json:"unicos"`             // seq distintas
	Resent     int `json:"dup_mesmo_lote"`     // repetidos sob o mesmo id: o servidor deduplica
	DupOther   int `json:"dup_outro_lote"`     // repetidos sob outro id: passariam como novos
	Limited    int `json:"r429"`               // recusas por limite de requisições
	KernelDrop int `json:"descartes_kernel"`   // do agente
	QueueBytes int `json:"fila_bytes"`         // do agente
	RSS        int `json:"rss_mb"`             // do agente
	CPU        int `json:"cpu_ms"`             // do agente, acumulado
	Lost       int `json:"perdidos_no_agente"` // do agente
}

func (s *server) run() {
	cert := s.certificate()
	go func() {
		for range time.Tick(time.Second) {
			s.report()
		}
	}()
	for {
		s.http = &http.Server{Handler: s, ErrorLog: log.New(io.Discard, "", 0),
			TLSConfig: &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS12}}
		err := s.http.ListenAndServeTLS("", "")
		if !errors.Is(err, http.ErrServerClosed) {
			log.Fatal(err)
		}
		time.Sleep(s.downFor)
		log.Print("servidor de volta")
	}
}

func (s *server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	s.first.Do(func() {
		if s.downFor > 0 {
			time.AfterFunc(s.downAt, func() { log.Print("servidor fora"); _ = s.http.Close() })
		}
	})
	raw, err := io.ReadAll(r.Body)
	if err != nil {
		return
	}
	if !s.allow() {
		w.Header().Set("Retry-After", strconv.Itoa(1+int(time.Until(s.window)/time.Second)))
		w.WriteHeader(http.StatusTooManyRequests)
		return
	}
	zr, err := gzip.NewReader(bytes.NewReader(raw))
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	body, err := io.ReadAll(zr)
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	var seqs []int
	for l := range bytes.SplitSeq(bytes.TrimSuffix(body, []byte("\n")), []byte("\n")) {
		if !json.Valid(l) {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		seqs = append(seqs, seqOf(l))
	}
	time.Sleep(s.delay)
	s.store(r.Header.Get("X-CentralOps-Batch-Id"), seqs)
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"accepted":%d}`, len(seqs))
}

func seqOf(line []byte) int {
	_, rest, _ := bytes.Cut(line, []byte("seq="))
	end := bytes.IndexFunc(rest, func(r rune) bool { return r < '0' || r > '9' })
	n, err := strconv.Atoi(string(rest[:max(end, 0)]))
	if err != nil {
		log.Fatalf("evento sem seq: %s", line)
	}
	return n
}

func (s *server) store(id string, seqs []int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	resent := s.batches[id]
	s.batches[id] = true
	s.stats.Posts++
	s.stats.Raw += len(seqs)
	for _, n := range seqs {
		switch {
		case resent:
			s.stats.Resent++
		case s.seen[n]:
			s.stats.DupOther++
		default:
			s.seen[n] = true
			s.stats.Unique++
		}
	}
}

// allow imita a janela fixa de 60 s do TokenRateLimiter.
func (s *server) allow() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if now := time.Now(); now.After(s.window) {
		s.window, s.inWindow = now.Add(time.Minute), 0
	}
	s.inWindow++
	if s.inWindow > s.rpm {
		s.stats.Limited++
		return false
	}
	return true
}

func (s *server) report() {
	m := map[string]float64{}
	if resp, err := (&http.Client{Timeout: 800 * time.Millisecond}).Get(s.agent); err == nil {
		text, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		for l := range strings.SplitSeq(string(text), "\n") {
			name, value, ok := strings.Cut(l, " ")
			if v, err := strconv.ParseFloat(value, 64); ok && err == nil && name != "#" {
				name, _, _ = strings.Cut(name, "{")
				m[name] += v
			}
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	st := s.stats
	st.KernelDrop = int(m["centralops_agent_udp_kernel_drops"])
	st.Lost = int(m["centralops_agent_lost_events"])
	st.QueueBytes = int(m["otelcol_exporter_queue_size"])
	st.RSS = int(m["otelcol_process_memory_rss"] / 1e6)
	st.CPU = int(m["otelcol_process_cpu_seconds"] * 1000)
	out, _ := json.Marshal(st)
	fmt.Println(string(out))
}

func (s *server) certificate() tls.Certificate {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		log.Fatal(err)
	}
	tmpl := &x509.Certificate{SerialNumber: big.NewInt(1), DNSNames: []string{s.host}, NotAfter: time.Now().Add(24 * time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign | x509.KeyUsageDigitalSignature}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		log.Fatal(err)
	}
	if err := os.WriteFile(s.ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o644); err != nil {
		log.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}
}

// ── gerador ─────────────────────────────────────────────────────────────────

func generate(addr string, eps int, secs float64, sources int) {
	conns := make([]net.Conn, sources)
	for i := range conns {
		c, err := net.Dial("udp", addr)
		if err != nil {
			log.Fatal(err)
		}
		conns[i] = c
	}
	total := int(float64(eps) * secs)
	start := time.Now()
	size := 0
	for n := range total {
		if n%20 == 0 { // rajadas de 20, como a bancada do receptor do servidor
			if lead := time.Duration(float64(n)/float64(eps)*1e9) - time.Since(start); lead > 0 {
				time.Sleep(lead)
			}
		}
		line := fortigate(n)
		size = len(line)
		_, _ = conns[n%sources].Write(line) // agente fora do ar também conta como enviado
	}
	took := time.Since(start).Seconds()
	fmt.Printf(`{"enviados":%d,"eps":%.0f,"bytes_por_linha":%d}`+"\n", total, float64(total)/took, size)
}

func fortigate(n int) []byte {
	return fmt.Appendf(nil, `<189>date=2026-12-31 time=11:20:%02d devname="FGT-01" devid="FGT60F0000000000" eventtime=1798715624163 tz="-0300" logid="0000000013" type="traffic" subtype="forward" level="notice" vd="root" srcip=10.1.%d.%d srcport=%d srcintf="internal" srcintfrole="lan" dstip=203.0.113.%d dstport=443 dstintf="wan1" dstintfrole="wan" sessionid=%d proto=6 action="close" policyid=12 policytype="policy" service="HTTPS" trandisp="snat" transip=198.51.100.7 transport=%d duration=61 sentbyte=4321 rcvdbyte=98765 sentpkt=22 rcvdpkt=81 appcat="unscanned" seq=%d.`,
		n%60, n%250, n%253, 1024+n%60000, n%253, n, n%60000, n)
}
