package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	chatPath = "/v1/chat/completions"
	testID   = "0123456789abcdef0123456789abcdef"
	stream   = `{"model":"support-default","messages":[{"role":"user","content":"hello"}],"stream":true}`
	nonSSE   = `{"model":"support-default","messages":[{"role":"user","content":"hello"}]}`
)

func setupGateway(t *testing.T, budget time.Duration, providers ...*httptest.Server) *httptest.Server {
	t.Helper()
	t.Setenv("TEST_GATEWAY_KEY", "gateway-test")
	t.Setenv("TEST_PROVIDER_KEY", "provider-test")
	config := Config{Alias: "support-default", KeyEnv: "TEST_GATEWAY_KEY", RequestTimeout: "3s"}
	for i, provider := range providers {
		name := fmt.Sprintf("provider-%d", i+1)
		config.Providers = append(config.Providers, Provider{
			Name: name, BaseURL: provider.URL + "/v1", Model: "model-" + name,
			Timeout: budget.String(), TokenEnv: "TEST_PROVIDER_KEY",
		})
	}
	handler, err := New(config, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	return server
}

func call(t *testing.T, ctx context.Context, server *httptest.Server, payload, key, contentType string) *http.Response {
	t.Helper()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, server.URL+chatPath, strings.NewReader(payload))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", contentType)
	req.Header.Set("X-Request-ID", testID)
	resp, err := (&http.Client{Timeout: 4 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = resp.Body.Close() })
	return resp
}

func upstream(t *testing.T, handler http.HandlerFunc) *httptest.Server {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	return server
}

func responseBody(t *testing.T, r *http.Response) string {
	t.Helper()
	body, err := io.ReadAll(r.Body)
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

func streamOK(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "text/event-stream")
	_, _ = fmt.Fprint(w, "data: {\"fixture\":true}\r\n\r\ndata: [DONE]\r\n\r\n")
}

func TestFailoverBeforeCommit(t *testing.T) {
	for _, mode := range []string{"503", "429", "timeout", "partial", "content-type", "redirect", "invalid-event", "empty-stream", "error-envelope", "connection-refused"} {
		t.Run(mode, func(t *testing.T) {
			primary := upstream(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != chatPath {
					t.Error("followed the provider redirect")
					w.WriteHeader(500)
					return
				}
				switch mode {
				case "503":
					w.WriteHeader(503)
				case "429":
					w.WriteHeader(429)
				case "timeout":
					_, _ = io.Copy(io.Discard, r.Body)
					<-r.Context().Done()
				case "partial":
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = fmt.Fprint(w, ": heartbeat\n\ndata: {")
					_ = http.NewResponseController(w).Flush()
				case "content-type":
					w.Header().Set("Content-Type", "application/json")
					_, _ = fmt.Fprint(w, "{}")
				case "redirect":
					http.Redirect(w, r, "/should-not-follow", http.StatusTemporaryRedirect)
				case "invalid-event":
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = fmt.Fprint(w, "data: malformed\n\n")
				case "empty-stream":
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
				case "error-envelope":
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = fmt.Fprint(w, "data: {\"error\":{\"message\":\"private detail\"}}\n\n")
				}
			})
			if mode == "connection-refused" {
				primary.Close()
			}
			var secondaryCalls atomic.Int32
			secondary := upstream(t, func(w http.ResponseWriter, r *http.Request) {
				secondaryCalls.Add(1)
				var chat map[string]any
				if err := json.NewDecoder(r.Body).Decode(&chat); err != nil ||
					chat["model"] != "model-provider-2" || r.URL.Path != chatPath ||
					r.Header.Get("Authorization") != "Bearer provider-test" ||
					r.Header.Get("X-Request-ID") != testID {
					t.Error("fallback request lost its alias rewrite, path, provider auth, or request ID")
				}
				streamOK(w)
			})
			gateway := setupGateway(t, 350*time.Millisecond, primary, secondary)
			resp := call(t, context.Background(), gateway, stream, "gateway-test", "application/json")
			if body := responseBody(t, resp); resp.StatusCode != 200 ||
				resp.Header.Get("X-Gateway-Provider") != "provider-2" ||
				resp.Header.Get("X-Request-ID") != testID || secondaryCalls.Load() != 1 ||
				body != "data: {\"fixture\":true}\r\n\r\ndata: [DONE]\r\n\r\n" {
				t.Fatalf("unexpected fallback response: status=%d headers=%v body=%q", resp.StatusCode, resp.Header, body)
			}
		})
	}
}

func TestCommittedStreamDoesNotFailOver(t *testing.T) {
	primary := upstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprint(w, "data: {\"first\":true}\n\n")
		_ = http.NewResponseController(w).Flush()
		_, _ = fmt.Fprint(w, "data: {")
	})
	secondary := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
		t.Error("committed stream fell back")
		streamOK(w)
	})
	gateway := setupGateway(t, time.Second, primary, secondary)
	resp := call(t, context.Background(), gateway, stream, "gateway-test", "application/json")
	if body := responseBody(t, resp); resp.StatusCode != 200 || body != "data: {\"first\":true}\n\n" {
		t.Fatalf("expected one complete event and no DONE, got %d %q", resp.StatusCode, body)
	}
}

func TestCancellationReachesProvider(t *testing.T) {
	for _, committed := range []bool{false, true} {
		t.Run(fmt.Sprint(committed), func(t *testing.T) {
			reached := make(chan struct{})
			cancelled := make(chan struct{})
			primary := upstream(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				if committed {
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = fmt.Fprint(w, "data: {\"first\":true}\n\n")
					_ = http.NewResponseController(w).Flush()
				}
				close(reached)
				<-r.Context().Done()
				close(cancelled)
			})
			secondary := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
				t.Error("attempted fallback on a cancelled request")
				streamOK(w)
			})
			gateway := setupGateway(t, 2*time.Second, primary, secondary)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, gateway.URL+chatPath, strings.NewReader(stream))
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set("Authorization", "Bearer gateway-test")
			req.Header.Set("Content-Type", "application/json")
			headers := make(chan error, 1)
			go func() {
				resp, err := http.DefaultClient.Do(req)
				headers <- err
				if committed && resp != nil {
					_, _ = io.Copy(io.Discard, resp.Body)
				}
				if resp != nil {
					_ = resp.Body.Close()
				}
			}()
			select {
			case <-reached:
			case <-time.After(time.Second):
				t.Fatal("provider did not receive request")
			}
			if committed {
				select {
				case err := <-headers:
					if err != nil {
						t.Fatal(err)
					}
				case <-time.After(time.Second):
					t.Fatal("proxy buffered the first event")
				}
			}
			cancel()
			select {
			case <-cancelled:
			case <-time.After(time.Second):
				t.Fatal("provider did not see cancellation")
			}
		})
	}
}

func TestRequestRejection(t *testing.T) {
	never := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
		t.Error("invalid request reached the provider")
		w.WriteHeader(500)
	})
	gateway := setupGateway(t, time.Second, never)
	for _, tc := range []struct {
		name, body, key, media string
		status                 int
	}{
		{"auth", nonSSE, "wrong", "application/json", 401},
		{"media", nonSSE, "gateway-test", "text/plain", 415},
		{"malformed", "{", "gateway-test", "application/json", 400},
		{"trailing", nonSSE + "{}", "gateway-test", "application/json", 400},
		{"null", "null", "gateway-test", "application/json", 400},
		{"invalid-message", `{"model":"support-default","messages":[1]}`, "gateway-test", "application/json", 400},
		{"null-stream", strings.TrimSuffix(nonSSE, "}") + `,"stream":null}`, "gateway-test", "application/json", 400},
		{"alias", strings.Replace(nonSSE, "support-default", "unknown", 1), "gateway-test", "application/json", 404},
		{"limit", strings.Repeat("x", maxRequest+1), "gateway-test", "application/json", 413},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resp := call(t, context.Background(), gateway, tc.body, tc.key, tc.media)
			if body := responseBody(t, resp); resp.StatusCode != tc.status || !json.Valid([]byte(body)) {
				t.Fatalf("expected %d JSON, got %d %q", tc.status, resp.StatusCode, body)
			}
		})
	}
}

func TestNonStreamingAndUpstreamErrors(t *testing.T) {
	for _, tc := range []struct {
		name, body     string
		incoming, want int
		fallback       bool
	}{
		{"json", `{"object":"chat.completion"}`, 200, 200, false},
		{"invalid-json", `{"object":`, 200, 200, true},
		{"error-envelope", `{"error":{"message":"private failure details"}}`, 200, 200, true},
		{"large-json", strings.Repeat(" ", maxResponse+1), 200, 200, true},
		{"upstream-reject", "private failure details", 422, 422, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			first := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.incoming)
				_, _ = fmt.Fprint(w, tc.body)
			})
			var falls atomic.Int32
			second := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
				falls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				_, _ = fmt.Fprint(w, `{"model":"fallback"}`)
			})
			gateway := setupGateway(t, 2*time.Second, first, second)
			resp := call(t, context.Background(), gateway, nonSSE, "gateway-test", "application/json")
			body := responseBody(t, resp)
			if resp.StatusCode != tc.want || (falls.Load() == 1) != tc.fallback ||
				strings.Contains(body, "private failure details") {
				t.Fatalf("unexpected status=%d fallback=%d body=%q", resp.StatusCode, falls.Load(), body)
			}
		})
	}
}

func TestExhaustedProviders(t *testing.T) {
	for _, tc := range []struct {
		mode string
		want int
	}{{"all-unavailable", 502}, {"all-timeout", 504}} {
		t.Run(tc.mode, func(t *testing.T) {
			provider := upstream(t, func(w http.ResponseWriter, r *http.Request) {
				if tc.want == 504 {
					_, _ = io.Copy(io.Discard, r.Body)
					<-r.Context().Done()
				} else {
					w.WriteHeader(503)
				}
			})
			gateway := setupGateway(t, 150*time.Millisecond, provider)
			resp := call(t, context.Background(), gateway, stream, "gateway-test", "application/json")
			if resp.StatusCode != tc.want {
				t.Fatalf("expected status %d, got %d %s", tc.want, resp.StatusCode, responseBody(t, resp))
			}
		})
	}
}

func TestSSEFrameSizeIsBounded(t *testing.T) {
	primary := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprint(w, "data: "+strings.Repeat("x", maxEventBytes)+"\n\n")
	})
	secondary := upstream(t, func(w http.ResponseWriter, _ *http.Request) { streamOK(w) })
	gateway := setupGateway(t, 2*time.Second, primary, secondary)
	resp := call(t, context.Background(), gateway, stream, "gateway-test", "application/json")
	if got := responseBody(t, resp); !strings.Contains(got, "[DONE]") || resp.Header.Get("X-Gateway-Provider") != "provider-2" {
		t.Fatalf("oversized event was not rejected before commitment (got %d bytes)", len(got))
	}
}

func TestOverallDeadlineExhaustsRemainingAttemptBudget(t *testing.T) {
	t.Setenv("TEST_GATEWAY_KEY", "gateway-test")
	waitForCancel := func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		<-r.Context().Done()
	}
	first := upstream(t, waitForCancel)
	secondStarted := make(chan struct{})
	second := upstream(t, func(w http.ResponseWriter, r *http.Request) {
		close(secondStarted)
		waitForCancel(w, r)
	})
	config := Config{
		Alias: "support-default", KeyEnv: "TEST_GATEWAY_KEY", RequestTimeout: "500ms",
		Providers: []Provider{
			{Name: "first", BaseURL: first.URL + "/v1", Model: "one", Timeout: "300ms"},
			{Name: "second", BaseURL: second.URL + "/v1", Model: "two", Timeout: "500ms"},
			{Name: "third", BaseURL: first.URL + "/v1", Model: "three", Timeout: "300ms"},
		},
	}
	handler, err := New(config, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	gateway := httptest.NewServer(handler)
	t.Cleanup(gateway.Close)
	start := time.Now()
	resp := call(t, context.Background(), gateway, stream, "gateway-test", "application/json")
	elapsed := time.Since(start)
	select {
	case <-secondStarted:
	default:
		t.Fatal("second attempt did not start")
	}
	if resp.StatusCode != 504 || elapsed > 720*time.Millisecond {
		t.Fatalf("shared deadline not enforced: status=%d duration=%s", resp.StatusCode, elapsed)
	}
}
