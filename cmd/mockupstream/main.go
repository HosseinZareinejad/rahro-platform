package main

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"sync/atomic"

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

type mock struct {
	mode     string
	requests atomic.Int64
	canceled atomic.Int64
}

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	m := &mock{mode: httpapp.Env("MOCK_MODE", "ok")}
	switch m.mode {
	case "ok", "fail", "rate_limit", "reject", "timeout", "early_close", "cut", "hang_after":
	default:
		log.Error("unknown MOCK_MODE")
		os.Exit(1)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		jsonResponse(w, map[string]string{"status": "ok"})
	})
	if os.Getenv("MOCK_ENABLE_STATS") == "1" {
		mux.HandleFunc("GET /stats", func(w http.ResponseWriter, _ *http.Request) {
			jsonResponse(w, map[string]int64{"requests": m.requests.Load(), "canceled": m.canceled.Load()})
		})
	}
	mux.HandleFunc("POST /v1/chat/completions", m.complete)
	if err := httpapp.Serve(httpapp.Env("MOCK_ADDR", "127.0.0.1:8081"), mux, log); err != nil {
		log.Error("mock stopped", "error", err)
		os.Exit(1)
	}
}

func (m *mock) complete(w http.ResponseWriter, r *http.Request) {
	m.requests.Add(1)
	var request struct {
		Model  string `json:"model"`
		Stream bool   `json:"stream"`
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
	switch m.mode {
	case "fail":
		http.Error(w, "injected outage", 503)
		return
	case "rate_limit":
		w.Header().Set("Retry-After", "1")
		http.Error(w, "injected rate limit", 429)
		return
	case "reject":
		http.Error(w, "injected upstream rejection", 422)
		return
	case "timeout":
		<-r.Context().Done()
		m.canceled.Add(1)
		return
	}
	content := "mock completion"
	if request.Format.JSONSchema.Name == "evidence_selection" {
		var selection struct {
			Evidence []json.RawMessage `json:"evidence"`
		}
		if json.Unmarshal([]byte(request.Messages[len(request.Messages)-1].Content), &selection) != nil {
			http.Error(w, "invalid evidence fixture", http.StatusBadRequest)
			return
		}
		content = `{"picks":[]}`
		if len(selection.Evidence) != 0 {
			content = `{"picks":[1]}`
		}
	} else if request.Messages[0].Role == "system" {
		var fixture struct {
			Questions []string `json:"questions"`
			Answer    answer   `json:"grounded_answer"`
			Abstain   answer   `json:"abstention"`
		}
		if json.Unmarshal([]byte(request.Messages[0].Content), &fixture) == nil && fixture.Abstain.Abstain {
			selected := fixture.Abstain
			question := strings.TrimSpace(request.Messages[len(request.Messages)-1].Content)
			for _, known := range fixture.Questions {
				if question == known {
					selected = fixture.Answer
					break
				}
			}
			encoded, _ := json.Marshal(selected)
			content = string(encoded)
		}
	}
	if !request.Stream {
		jsonResponse(w, map[string]any{
			"id": "mock-completion", "object": "chat.completion", "model": request.Model,
			"choices": []any{map[string]any{"index": 0, "finish_reason": "stop",
				"message": map[string]string{"role": "assistant", "content": content}}},
		})
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	controller := http.NewResponseController(w)
	if m.mode == "early_close" {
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
			if m.mode == "cut" {
				return
			}
			if m.mode == "hang_after" {
				<-r.Context().Done()
				m.canceled.Add(1)
				return
			}
		}
	}
	_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
	_ = controller.Flush()
}

func jsonResponse(w http.ResponseWriter, value any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(value)
}
