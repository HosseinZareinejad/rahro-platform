// Command mockupstream is a deterministic OpenAI-compatible provider for tests,
// demos and load tests. It never calls a model: every response is canned.
package main

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"rahro.dev/llm-gateway/internal/httpapp"
)

type citation struct {
	ChunkID string `json:"chunk_id"`
	Quote   string `json:"quote"`
}

type answer struct {
	Text    string     `json:"answer"`
	Sources []citation `json:"citations"`
	Abstain bool       `json:"abstain"`
	Reason  *string    `json:"abstain_reason"`
}

// behavior can change at runtime through POST /control (stats mode only), so
// outage demos do not need container restarts.
type behavior struct {
	Mode      string  `json:"mode"`
	DelayMS   int     `json:"delay_ms"`
	ChunkMS   int     `json:"chunk_delay_ms"`
	ErrorRate float64 `json:"error_rate"`
}

var modes = map[string]bool{"ok": true, "fail": true, "rate_limit": true, "reject": true, "timeout": true,
	"early_close": true, "cut": true, "hang_after": true}

type mock struct {
	mu       sync.RWMutex
	behavior behavior
	requests atomic.Int64
	canceled atomic.Int64
	injected atomic.Int64
}

func envInt(name string) int {
	value, _ := strconv.Atoi(os.Getenv(name))
	return max(value, 0)
}

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	rate, _ := strconv.ParseFloat(os.Getenv("MOCK_ERROR_RATE"), 64)
	m := &mock{behavior: behavior{
		Mode: httpapp.Env("MOCK_MODE", "ok"), DelayMS: envInt("MOCK_DELAY_MS"),
		ChunkMS: envInt("MOCK_CHUNK_DELAY_MS"), ErrorRate: rate,
	}}
	if !modes[m.behavior.Mode] || rate < 0 || rate > 1 {
		log.Error("invalid MOCK_MODE or MOCK_ERROR_RATE")
		os.Exit(1)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		jsonResponse(w, map[string]string{"status": "ok"})
	})
	if os.Getenv("MOCK_ENABLE_STATS") == "1" {
		mux.HandleFunc("GET /stats", func(w http.ResponseWriter, _ *http.Request) {
			m.mu.RLock()
			current := m.behavior
			m.mu.RUnlock()
			jsonResponse(w, map[string]any{"requests": m.requests.Load(), "canceled": m.canceled.Load(),
				"injected_errors": m.injected.Load(), "behavior": current})
		})
		mux.HandleFunc("POST /control", func(w http.ResponseWriter, r *http.Request) {
			var next behavior
			if json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&next) != nil || !modes[next.Mode] ||
				next.ErrorRate < 0 || next.ErrorRate > 1 || next.DelayMS < 0 || next.ChunkMS < 0 {
				http.Error(w, "invalid behavior", http.StatusBadRequest)
				return
			}
			m.mu.Lock()
			m.behavior = next
			m.mu.Unlock()
			jsonResponse(w, next)
		})
	}
	mux.HandleFunc("POST /v1/chat/completions", m.complete)
	if err := httpapp.Serve(httpapp.Env("MOCK_ADDR", "127.0.0.1:8081"), mux, log); err != nil {
		log.Error("mock stopped", "error", err)
		os.Exit(1)
	}
}

// failNow spreads injected errors evenly and reproducibly: request n fails when
// floor(n*rate) advances, so 30% means exactly 3 of every 10 requests.
func failNow(n int64, rate float64) bool {
	return rate > 0 && int64(float64(n)*rate) != int64(float64(n-1)*rate)
}

func sleep(r *http.Request, ms int) bool {
	if ms == 0 {
		return true
	}
	timer := time.NewTimer(time.Duration(ms) * time.Millisecond)
	defer timer.Stop()
	select {
	case <-r.Context().Done():
		return false
	case <-timer.C:
		return true
	}
}

func (m *mock) complete(w http.ResponseWriter, r *http.Request) {
	n := m.requests.Add(1)
	m.mu.RLock()
	b := m.behavior
	m.mu.RUnlock()
	var request struct {
		Model   string `json:"model"`
		Stream  bool   `json:"stream"`
		Options struct {
			IncludeUsage bool `json:"include_usage"`
		} `json:"stream_options"`
		Format struct {
			JSONSchema struct {
				Name string `json:"name"`
			} `json:"json_schema"`
		} `json:"response_format"`
		Messages []struct {
			Role    string `json:"role"`
			Content string `json:"content"`
		} `json:"messages"`
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&request) != nil || len(request.Messages) == 0 {
		http.Error(w, "invalid mock request", http.StatusBadRequest)
		return
	}
	if !sleep(r, b.DelayMS) {
		m.canceled.Add(1)
		return
	}
	if failNow(n, b.ErrorRate) {
		m.injected.Add(1)
		http.Error(w, "injected error", http.StatusServiceUnavailable)
		return
	}
	switch b.Mode {
	case "fail":
		http.Error(w, "injected outage", http.StatusServiceUnavailable)
		return
	case "rate_limit":
		w.Header().Set("Retry-After", "1")
		http.Error(w, "injected rate limit", http.StatusTooManyRequests)
		return
	case "reject":
		http.Error(w, "injected upstream rejection", http.StatusUnprocessableEntity)
		return
	case "timeout":
		<-r.Context().Done()
		m.canceled.Add(1)
		return
	}
	content, ok := m.content(request.Format.JSONSchema.Name, request.Messages[0].Role, request.Messages[0].Content,
		request.Messages[len(request.Messages)-1].Content)
	if !ok {
		http.Error(w, "invalid evidence fixture", http.StatusBadRequest)
		return
	}
	prompt := 0
	for _, message := range request.Messages {
		prompt += len(message.Content)
	}
	usage := map[string]int{"prompt_tokens": prompt/4 + 1, "completion_tokens": len(content)/4 + 1}
	usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
	if !request.Stream {
		jsonResponse(w, map[string]any{
			"id": "mock-completion", "object": "chat.completion", "model": request.Model,
			"choices": []any{map[string]any{"index": 0, "finish_reason": "stop",
				"message": map[string]string{"role": "assistant", "content": content}}},
			"usage": usage,
		})
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	controller := http.NewResponseController(w)
	if b.Mode == "early_close" {
		_, _ = fmt.Fprint(w, ": heartbeat\r\n\r\ndata: {")
		_ = controller.Flush()
		return
	}
	runes := []rune(content)
	middle := (len(runes) + 1) / 2
	for index, delta := range []string{string(runes[:middle]), string(runes[middle:]), ""} {
		finish := any(nil)
		if index == 2 {
			finish = "stop"
		}
		data, _ := json.Marshal(map[string]any{
			"id": "mock-completion", "object": "chat.completion.chunk", "model": request.Model,
			"choices": []any{map[string]any{"index": 0, "finish_reason": finish,
				"delta": map[string]string{"content": delta}}},
		})
		if _, err := fmt.Fprintf(w, "data: %s\n\n", data); err != nil || controller.Flush() != nil {
			return
		}
		if index == 0 {
			if b.Mode == "cut" {
				return
			}
			if b.Mode == "hang_after" {
				<-r.Context().Done()
				m.canceled.Add(1)
				return
			}
		}
		if index < 2 && !sleep(r, b.ChunkMS) {
			m.canceled.Add(1)
			return
		}
	}
	if request.Options.IncludeUsage {
		data, _ := json.Marshal(map[string]any{"id": "mock-completion", "object": "chat.completion.chunk",
			"model": request.Model, "choices": []any{}, "usage": usage})
		_, _ = fmt.Fprintf(w, "data: %s\n\n", data)
	}
	_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
	_ = controller.Flush()
}

// content returns the canned completion for a request shape.
func (m *mock) content(schema, firstRole, system, last string) (string, bool) {
	switch schema {
	case "evidence_selection":
		var selection struct {
			Evidence []json.RawMessage `json:"evidence"`
		}
		if json.Unmarshal([]byte(last), &selection) != nil {
			return "", false
		}
		if len(selection.Evidence) != 0 {
			return `{"picks":[1]}`, true
		}
		return `{"picks":[]}`, true
	case "handoff_summary":
		// Labeled as mock output so a reader never mistakes it for a model summary.
		return "{\"reason\":\"mock_summary\",\"what_was_tried\":\"خلاصهٔ آزمایشی ارائه\u200cدهندهٔ ساختگی\"," +
			"\"suggested_next_action\":\"بررسی پرونده توسط کارشناس\"," +
			"\"transcript_summary\":\"[mock] این خلاصه را ارائه\u200cدهندهٔ آزمایشی ساخته است، نه مدل زبانی.\"}", true
	}
	if firstRole == "system" {
		var fixture struct {
			Questions []string `json:"questions"`
			Answer    answer   `json:"grounded_answer"`
			Abstain   answer   `json:"abstention"`
		}
		if json.Unmarshal([]byte(system), &fixture) == nil && fixture.Abstain.Abstain {
			selected := fixture.Abstain
			for _, known := range fixture.Questions {
				if strings.TrimSpace(last) == known {
					selected = fixture.Answer
					break
				}
			}
			encoded, _ := json.Marshal(selected)
			return string(encoded), true
		}
	}
	return "mock completion", true
}

func jsonResponse(w http.ResponseWriter, value any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(value)
}
