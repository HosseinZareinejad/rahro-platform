package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

type clock struct {
	mu  sync.Mutex
	now time.Time
}

func (c *clock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *clock) Advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.now = c.now.Add(d)
}

func newClock() *clock { return &clock{now: time.Unix(1_800_000_000, 0)} }

type counter struct{ n atomic.Int64 }

// completionServer answers non-streaming and streaming requests with usage.
func completionServer(t *testing.T, hits *counter, status func(n int64) int) *httptest.Server {
	t.Helper()
	return upstream(t, func(w http.ResponseWriter, r *http.Request) {
		n := hits.n.Add(1)
		if code := status(n); code != 200 {
			w.WriteHeader(code)
			return
		}
		var req struct {
			Model         string          `json:"model"`
			Stream        bool            `json:"stream"`
			StreamOptions json.RawMessage `json:"stream_options"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		if !req.Stream {
			w.Header().Set("Content-Type", "application/json")
			_, _ = fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}`, req.Model)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\n")
		if len(req.StreamOptions) != 0 {
			_, _ = fmt.Fprint(w, "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":30,\"completion_tokens\":5,\"total_tokens\":35}}\n\n")
		}
		_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
	})
}

func always(code int) func(int64) int { return func(int64) int { return code } }

type harness struct {
	server *httptest.Server
	redis  *miniredis.Miniredis
	client *redis.Client
	clock  *clock
}

func build(t *testing.T, config Config, mr *miniredis.Miniredis, c *clock) *harness {
	t.Helper()
	h := &harness{redis: mr, clock: c}
	options := Options{Now: c.Now}
	if mr != nil {
		t.Setenv("TEST_REDIS", mr.Addr())
		h.client = redis.NewClient(&redis.Options{Addr: mr.Addr(), MaxRetries: -1, DialTimeout: 200 * time.Millisecond})
		t.Cleanup(func() { _ = h.client.Close() })
		options.Redis = h.client
		if config.Redis == nil {
			config.Redis = &RedisSpec{AddrEnv: "TEST_REDIS"}
		}
	}
	handler, err := NewWithOptions(config, slog.New(slog.NewTextHandler(io.Discard, nil)), options)
	if err != nil {
		t.Fatal(err)
	}
	h.server = httptest.NewServer(handler)
	t.Cleanup(h.server.Close)
	return h
}

func baseConfig(t *testing.T, providers ...*httptest.Server) Config {
	t.Helper()
	t.Setenv("KEY_A", "tenant-a-key")
	t.Setenv("KEY_B", "tenant-b-key")
	config := Config{RequestTimeout: "3s", Models: map[string]*Route{"support-default": {}}}
	for i, p := range providers {
		name := fmt.Sprintf("p%d", i+1)
		config.Providers = append(config.Providers, Provider{Name: name, BaseURL: p.URL + "/v1", Timeout: "1s"})
		config.Models["support-default"].Chain = append(config.Models["support-default"].Chain, Target{Provider: name, Model: "m" + name})
	}
	config.Keys = []KeySpec{
		{KeyEnv: "KEY_A", Tenant: "tenant-a", AllowCache: true},
		{KeyEnv: "KEY_B", Tenant: "tenant-b", AllowCache: true},
	}
	return config
}

func post(t *testing.T, h *harness, key, body string, headers ...string) *http.Response {
	t.Helper()
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+chatPath, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	for i := 0; i+1 < len(headers); i += 2 {
		req.Header.Set(headers[i], headers[i+1])
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	return resp
}

const plain = `{"model":"support-default","messages":[{"role":"user","content":"hello"}],"max_tokens":16}`

func TestBreakerStateMachine(t *testing.T) {
	c := newClock()
	var states []string
	b := newBreaker(2, 10*time.Second, func(s circuitState) { states = append(states, s.String()) })
	b.now = c.Now
	b.failure()
	if !b.allow() {
		t.Fatal("one failure must not open the circuit")
	}
	b.failure()
	if b.allow() {
		t.Fatal("circuit should be open after two consecutive failures")
	}
	c.Advance(10 * time.Second)
	if !b.allow() || b.allow() {
		t.Fatal("half-open must admit exactly one probe")
	}
	b.failure()
	if b.allow() {
		t.Fatal("a failed probe must reopen the circuit")
	}
	c.Advance(10 * time.Second)
	if !b.allow() {
		t.Fatal("expected a second probe")
	}
	b.success()
	// Two calls on purpose: a closed circuit admits every request, not just one probe.
	first, second := b.allow(), b.allow()
	if !first || !second {
		t.Fatal("a successful probe must close the circuit")
	}
	want := "open,half_open,open,half_open,closed"
	if got := strings.Join(states, ","); got != want {
		t.Fatalf("transitions %s, want %s", got, want)
	}
}

func TestOpenCircuitIsSkippedThenProbed(t *testing.T) {
	var badHits, goodHits counter
	bad := completionServer(t, &badHits, always(503))
	good := completionServer(t, &goodHits, always(200))
	config := baseConfig(t, bad, good)
	config.Breaker = &BreakerSpec{Failures: 2, OpenFor: "5s"}
	h := build(t, config, nil, newClock())
	for i := 0; i < 4; i++ {
		resp := post(t, h, "tenant-a-key", plain)
		if resp.StatusCode != 200 || resp.Header.Get("X-Gateway-Provider") != "p2" {
			t.Fatalf("request %d: status %d provider %s", i, resp.StatusCode, resp.Header.Get("X-Gateway-Provider"))
		}
	}
	if badHits.n.Load() != 2 {
		t.Fatalf("open circuit should stop calls to p1 after two failures, got %d", badHits.n.Load())
	}
	h.clock.Advance(5 * time.Second)
	_ = post(t, h, "tenant-a-key", plain)
	if badHits.n.Load() != 3 {
		t.Fatalf("expected one half-open probe, got %d calls", badHits.n.Load())
	}
	metrics := scrape(t, h)
	for _, want := range []string{
		`rahro_gateway_circuit_state{provider="p1"} 1`,
		`rahro_gateway_upstream_attempts_total{outcome="circuit_open",provider="p1"} 2`,
		`rahro_gateway_fallbacks_total{alias="support-default",provider="p2"} 5`,
	} {
		if !strings.Contains(metrics, want) {
			t.Fatalf("missing metric %s", want)
		}
	}
}

func TestAllCircuitsOpenReturns503(t *testing.T) {
	var hits counter
	bad := completionServer(t, &hits, always(500))
	config := baseConfig(t, bad)
	config.Breaker = &BreakerSpec{Failures: 1, OpenFor: "30s"}
	h := build(t, config, nil, newClock())
	if resp := post(t, h, "tenant-a-key", plain); resp.StatusCode != 502 {
		t.Fatalf("first failure should exhaust with 502, got %d", resp.StatusCode)
	}
	resp := post(t, h, "tenant-a-key", plain)
	if resp.StatusCode != 503 || resp.Header.Get("Retry-After") != "30" || hits.n.Load() != 1 {
		t.Fatalf("status %d retry-after %q hits %d", resp.StatusCode, resp.Header.Get("Retry-After"), hits.n.Load())
	}
}

func TestSameProviderRetryHonoursRetryAfter(t *testing.T) {
	var hits counter
	flaky := upstream(t, func(w http.ResponseWriter, r *http.Request) {
		if hits.n.Add(1) == 1 {
			w.Header().Set("Retry-After", "0")
			w.WriteHeader(429)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprint(w, `{"choices":[{"index":0,"message":{"content":"ok"}}]}`)
	})
	config := baseConfig(t, flaky)
	config.Retry = &RetrySpec{AttemptsPerProvider: 2, Backoff: "10ms", MaxBackoff: "50ms"}
	h := build(t, config, nil, newClock())
	resp := post(t, h, "tenant-a-key", plain)
	if resp.StatusCode != 200 || hits.n.Load() != 2 {
		t.Fatalf("status %d after %d attempts", resp.StatusCode, hits.n.Load())
	}
}

func TestRequestQuotaReturnsRetryAfterAndRefills(t *testing.T) {
	var hits counter
	config := baseConfig(t, completionServer(t, &hits, always(200)))
	config.Keys[0].RPM = 2
	h := build(t, config, miniredis.RunT(t), newClock())
	for i := 0; i < 2; i++ {
		if resp := post(t, h, "tenant-a-key", plain); resp.StatusCode != 200 {
			t.Fatalf("request %d: %d", i, resp.StatusCode)
		}
	}
	resp := post(t, h, "tenant-a-key", plain)
	if resp.StatusCode != 429 || resp.Header.Get("Retry-After") != "30" {
		t.Fatalf("expected 429 with Retry-After 30, got %d %q", resp.StatusCode, resp.Header.Get("Retry-After"))
	}
	if resp := post(t, h, "tenant-b-key", plain); resp.StatusCode != 200 {
		t.Fatal("tenant B has its own quota")
	}
	h.clock.Advance(30 * time.Second)
	if resp := post(t, h, "tenant-a-key", plain); resp.StatusCode != 200 {
		t.Fatalf("one request should refill after 30 s, got %d", resp.StatusCode)
	}
	if hits.n.Load() != 4 {
		t.Fatalf("rejected requests must not reach the provider, got %d", hits.n.Load())
	}
}

func TestTokenReservationIsReconciled(t *testing.T) {
	var hits counter
	config := baseConfig(t, completionServer(t, &hits, always(200)))
	config.Keys[0].TPM = 1000
	mr := miniredis.RunT(t)
	h := build(t, config, mr, newClock())
	big := `{"model":"support-default","messages":[{"role":"user","content":"hi"}],"max_tokens":600}`
	if resp := post(t, h, "tenant-a-key", big); resp.StatusCode != 200 {
		t.Fatalf("first request: %d", resp.StatusCode)
	}
	// The provider reported 20 tokens, so the 600+ token reservation is refunded.
	tokens, _ := strconv.ParseFloat(mr.HGet("rahro:gw:rl:tpm:tenant-a", "tokens"), 64)
	if tokens < 970 || tokens > 990 {
		t.Fatalf("bucket should hold about 980 tokens after reconciliation, got %.1f", tokens)
	}
	if resp := post(t, h, "tenant-a-key", big); resp.StatusCode != 200 {
		t.Fatalf("second large request should fit after the refund, got %d", resp.StatusCode)
	}
	huge := `{"model":"support-default","messages":[{"role":"user","content":"hi"}],"max_tokens":5000}`
	if resp := post(t, h, "tenant-a-key", huge); resp.StatusCode != 429 {
		t.Fatalf("a request larger than the quota must be rejected, got %d", resp.StatusCode)
	}
}

func TestFailedRequestRefundsReservation(t *testing.T) {
	var hits counter
	config := baseConfig(t, completionServer(t, &hits, always(503)))
	config.Keys[0].TPM = 1000
	mr := miniredis.RunT(t)
	h := build(t, config, mr, newClock())
	big := `{"model":"support-default","messages":[{"role":"user","content":"hi"}],"max_tokens":600}`
	if resp := post(t, h, "tenant-a-key", big); resp.StatusCode != 502 {
		t.Fatalf("expected exhaustion, got %d", resp.StatusCode)
	}
	if tokens, _ := strconv.ParseFloat(mr.HGet("rahro:gw:rl:tpm:tenant-a", "tokens"), 64); tokens != 1000 {
		t.Fatalf("a failed request must return its reservation, bucket=%.1f", tokens)
	}
}

func TestQuotaIsSharedAcrossReplicas(t *testing.T) {
	var hits counter
	provider := completionServer(t, &hits, always(200))
	mr := miniredis.RunT(t)
	c := newClock()
	config := baseConfig(t, provider)
	config.Keys[0].RPM = 5
	replicas := []*harness{build(t, config, mr, c), build(t, config, mr, c)}
	var ok, limited atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			switch post(t, replicas[i%2], "tenant-a-key", plain).StatusCode {
			case 200:
				ok.Add(1)
			case 429:
				limited.Add(1)
			}
		}(i)
	}
	wg.Wait()
	if ok.Load() != 5 || limited.Load() != 7 {
		t.Fatalf("two replicas admitted %d and limited %d; want 5 and 7", ok.Load(), limited.Load())
	}
}

func TestRedisOutageFailsClosedOrOpen(t *testing.T) {
	var hits counter
	provider := completionServer(t, &hits, always(200))
	for _, mode := range []string{"deny", "allow"} {
		t.Run(mode, func(t *testing.T) {
			config := baseConfig(t, provider)
			config.Keys[0].RPM = 100
			config.Redis = &RedisSpec{AddrEnv: "TEST_REDIS", OnError: mode}
			mr := miniredis.RunT(t)
			h := build(t, config, mr, newClock())
			mr.Close()
			resp := post(t, h, "tenant-a-key", plain)
			want := map[string]int{"deny": 503, "allow": 200}[mode]
			if resp.StatusCode != want {
				t.Fatalf("on_error=%s: status %d, want %d", mode, resp.StatusCode, want)
			}
			ready, _ := http.Get(h.server.URL + "/readyz")
			_ = ready.Body.Close()
			if wantReady := map[string]int{"deny": 503, "allow": 200}[mode]; ready.StatusCode != wantReady {
				t.Fatalf("readyz %d, want %d", ready.StatusCode, wantReady)
			}
		})
	}
}

func TestCachePolicyAndIsolation(t *testing.T) {
	var hits counter
	config := baseConfig(t, completionServer(t, &hits, always(200)))
	config.Cache = &CacheSpec{Enabled: true, TTL: "1m", Models: []string{"support-default"}}
	h := build(t, config, miniredis.RunT(t), newClock())
	faq := `{"model":"support-default","temperature":0,"messages":[{"role":"user","content":"faq"}]}`
	reordered := `{"messages":[{"content":"faq","role":"user"}],"temperature":0.0,"model":"support-default"}`
	cases := []struct {
		name, key, body, kb, public, want string
	}{
		{"first", "tenant-a-key", faq, "v2", "public", "MISS"},
		{"repeat", "tenant-a-key", faq, "v2", "public", "HIT"},
		{"canonical-json", "tenant-a-key", reordered, "v2", "public", "HIT"},
		{"other-tenant", "tenant-b-key", faq, "v2", "public", "MISS"},
		{"kb-version", "tenant-a-key", faq, "v3", "public", "MISS"},
		{"not-public", "tenant-a-key", faq, "v2", "", "BYPASS"},
		{"sampling", "tenant-a-key", strings.Replace(faq, `"temperature":0`, `"temperature":0.7`, 1), "v2", "public", "BYPASS"},
		{"stream", "tenant-a-key", strings.Replace(faq, `"temperature":0`, `"temperature":0,"stream":true`, 1), "v2", "public", "BYPASS"},
		{"tools", "tenant-a-key", strings.Replace(faq, `"temperature":0`, `"temperature":0,"tools":[]`, 1), "v2", "public", "BYPASS"},
	}
	for _, tc := range cases {
		resp := post(t, h, tc.key, tc.body, "X-KB-Version", tc.kb, "X-Gateway-Cache", tc.public)
		if got := resp.Header.Get("X-Cache"); got != tc.want || resp.StatusCode != 200 {
			t.Fatalf("%s: X-Cache=%s status=%d, want %s", tc.name, got, resp.StatusCode, tc.want)
		}
	}
	if hits.n.Load() != 7 {
		t.Fatalf("two hits should not reach the provider: %d calls", hits.n.Load())
	}
}

func TestUsageCostAndLedger(t *testing.T) {
	var hits, other counter
	priced := completionServer(t, &hits, always(200))
	unpriced := completionServer(t, &other, always(200))
	config := baseConfig(t, priced)
	config.Providers = append(config.Providers, Provider{Name: "p2", BaseURL: unpriced.URL + "/v1", Timeout: "1s"})
	config.Models["other"] = &Route{Chain: []Target{{Provider: "p2", Model: "free-guess"}}}
	config.Pricing = map[string]Price{"p1/mp1": {InputPerMTok: 0.5, OutputPerMTok: 1.5, Source: "test fixture", AsOf: "2026-12-19"}}
	mr := miniredis.RunT(t)
	h := build(t, config, mr, newClock())
	resp := post(t, h, "tenant-a-key", plain)
	// 12 * 0.5 / 1e6 + 8 * 1.5 / 1e6 = 0.000018 USD
	if got := resp.Header.Get("X-Gateway-Cost-USD"); got != "0.000018" {
		t.Fatalf("cost header %q", got)
	}
	resp = post(t, h, "tenant-a-key", strings.Replace(plain, "support-default", "other", 1))
	if got := resp.Header.Get("X-Gateway-Cost-USD"); got != "unknown" {
		t.Fatalf("an unpriced model must report unknown cost, got %q", got)
	}
	streamed := strings.Replace(plain, `"max_tokens":16`, `"max_tokens":16,"stream":true`, 1)
	_ = post(t, h, "tenant-a-key", streamed)
	day := "rahro:gw:ledger:tenant-a:" + h.clock.Now().UTC().Format("2006-01-02")
	want := map[string]string{"requests": "3", "prompt_tokens": "54", "completion_tokens": "21", "cost_micro_usd": "41", "price_unknown": "1"}
	for field, value := range want {
		if got := mr.HGet(day, field); got != value {
			t.Fatalf("ledger %s=%q, want %q", field, got, value)
		}
	}
}

func TestStreamWithoutUsageIsCountedUnknown(t *testing.T) {
	provider := upstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"x\"}}]}\n\ndata: [DONE]\n\n")
	})
	config := baseConfig(t, provider)
	config.Providers[0].Capabilities = &Capabilities{Stream: true, JSONSchema: true}
	mr := miniredis.RunT(t)
	h := build(t, config, mr, newClock())
	_ = post(t, h, "tenant-a-key", strings.Replace(plain, `"max_tokens":16`, `"stream":true`, 1))
	day := "rahro:gw:ledger:tenant-a:" + h.clock.Now().UTC().Format("2006-01-02")
	if mr.HGet(day, "usage_unknown") != "1" || mr.HGet(day, "prompt_tokens") != "" {
		t.Fatal("a stream without usage must be recorded as unknown, not zero")
	}
}

func TestAliasesKeysAndCapabilities(t *testing.T) {
	var p1, p2 counter
	first := completionServer(t, &p1, always(200))
	second := completionServer(t, &p2, always(200))
	config := baseConfig(t, first, second)
	config.Providers[0].Capabilities = &Capabilities{Stream: true}
	config.Models["cheap"] = &Route{Chain: []Target{{Provider: "p2", Model: "small"}}}
	config.Keys[1].AllowedModels = []string{"cheap"}
	h := build(t, config, nil, newClock())
	schema := `{"model":"support-default","messages":[{"role":"user","content":"x"}],"response_format":{"type":"json_schema","json_schema":{"name":"s","schema":{}}}}`
	if resp := post(t, h, "tenant-a-key", schema); resp.Header.Get("X-Gateway-Provider") != "p2" || p1.n.Load() != 0 {
		t.Fatal("a provider without json_schema support must be skipped")
	}
	if resp := post(t, h, "tenant-b-key", plain); resp.StatusCode != 403 {
		t.Fatalf("tenant B may not use support-default, got %d", resp.StatusCode)
	}
	req, _ := http.NewRequest(http.MethodGet, h.server.URL+"/v1/models", nil)
	req.Header.Set("Authorization", "Bearer tenant-b-key")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	var listed struct {
		Data []struct{ ID string } `json:"data"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&listed)
	if len(listed.Data) != 1 || listed.Data[0].ID != "cheap" {
		t.Fatalf("tenant B should see only its alias: %+v", listed.Data)
	}
}

func TestNewConfigFormatValidation(t *testing.T) {
	t.Setenv("NEW_KEY", "new-format-key")
	base := `{"request_timeout":"3s",
		"providers":[{"name":"a","base_url":"http://127.0.0.1:1/v1","timeout":"1s"}],
		"models":{"support-default":{"chain":[{"provider":"a","model":"m"}]}},
		"keys":[{"key_env":"NEW_KEY","tenant":"t","rpm":10,"tpm":100}]}`
	for _, tc := range []struct {
		name, input string
		valid       bool
	}{
		{"valid", base, true},
		{"unknown-provider", strings.Replace(base, `"provider":"a"`, `"provider":"b"`, 1), false},
		{"both-formats", strings.Replace(base, `"request_timeout"`, `"alias":"x","request_timeout"`, 1), false},
		{"bad-allowed-model", strings.Replace(base, `"tpm":100`, `"tpm":100,"allowed_models":["nope"]`, 1), false},
		{"cache-without-redis", strings.Replace(base, `"request_timeout"`, `"cache":{"enabled":true,"ttl":"1m","models":[]},"request_timeout"`, 1), false},
		{"price-without-source", strings.Replace(base, `"request_timeout"`, `"pricing":{"a/m":{"input_per_mtok":1,"output_per_mtok":1}},"request_timeout"`, 1), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			config, err := ReadConfig(strings.NewReader(tc.input))
			if err == nil {
				_, err = config.resolve()
			}
			if (err == nil) != tc.valid {
				t.Fatalf("valid=%t err=%v", tc.valid, err)
			}
		})
	}
}

func scrape(t *testing.T, h *harness) string {
	t.Helper()
	resp, err := http.Get(h.server.URL + "/metrics")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(resp.Body)
	return string(body)
}

// A provider whose host no longer answers (for example a container that was
// removed) must fail within connect_timeout and fall back, instead of waiting
// for the provider's full timeout.
func TestConnectTimeoutFailsOverQuickly(t *testing.T) {
	var goodHits counter
	good := completionServer(t, &goodHits, always(200))
	config := baseConfig(t, good, good)
	config.Providers[0].BaseURL = "http://vanished.invalid:8080/v1"
	config.Providers[0].Timeout = "10s"
	config.RequestTimeout = "20s"
	config.ConnectTimeout = "200ms"
	var hung atomic.Int64
	var dialer net.Dialer
	dial := func(ctx context.Context, network, address string) (net.Conn, error) {
		if strings.HasPrefix(address, "vanished.invalid") {
			hung.Add(1)
			<-ctx.Done() // never resolves, like a stale DNS lookup
			return nil, ctx.Err()
		}
		return dialer.DialContext(ctx, network, address)
	}
	handler, err := NewWithOptions(config, slog.New(slog.NewTextHandler(io.Discard, nil)), Options{Dial: dial})
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	start := time.Now()
	resp := post(t, &harness{server: server}, "tenant-a-key", plain)
	elapsed := time.Since(start)
	if resp.StatusCode != 200 || resp.Header.Get("X-Gateway-Provider") != "p2" {
		t.Fatalf("status %d provider %q", resp.StatusCode, resp.Header.Get("X-Gateway-Provider"))
	}
	if hung.Load() != 1 || elapsed > 2*time.Second {
		t.Fatalf("dial attempts %d, elapsed %s; want one bounded attempt", hung.Load(), elapsed)
	}
}

func TestConnectTimeoutValidation(t *testing.T) {
	srv := httptest.NewServer(http.NotFoundHandler())
	t.Cleanup(srv.Close)
	config := baseConfig(t, srv)
	resolved, err := config.resolve()
	if err != nil || resolved.connectTimeout != 5*time.Second {
		t.Fatalf("default connect timeout %s, err %v", resolved.connectTimeout, err)
	}
	config.ConnectTimeout = "45s"
	if _, err := config.resolve(); err == nil {
		t.Fatal("a connect timeout above 30s must be rejected")
	}
}
