package gateway

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"regexp"
	"strings"
	"time"
)

const (
	maxRequest  = 64 << 10
	maxResponse = 1 << 20
)

var identifier = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`)
var requestIDPattern = regexp.MustCompile(`^[a-f0-9]{32}$`)

type server struct {
	config Config
	client *http.Client
	logger *slog.Logger
}

func New(config Config, logger *slog.Logger) (http.Handler, error) {
	config, err := config.resolve()
	if err != nil {
		return nil, err
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.MaxIdleConnsPerHost = 20
	s := server{
		config: config, logger: logger,
		client: &http.Client{
			Transport: transport,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", health)
	mux.HandleFunc("GET /readyz", health)
	mux.HandleFunc("GET /v1/models", s.models)
	mux.HandleFunc("POST /v1/chat/completions", s.chat)
	return mux, nil
}

func health(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

func (s server) authorized(w http.ResponseWriter, r *http.Request) bool {
	token, found := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	got, want := sha256.Sum256([]byte(token)), sha256.Sum256([]byte(s.config.key))
	if found && subtle.ConstantTimeCompare(got[:], want[:]) == 1 {
		return true
	}
	w.Header().Set("WWW-Authenticate", "Bearer")
	writeError(w, 401, "unauthorized", "Valid gateway credentials are required.")
	return false
}

func (s server) models(w http.ResponseWriter, r *http.Request) {
	if s.authorized(w, r) {
		models := []map[string]string{{"id": s.config.Alias, "object": "model", "owned_by": "rahro"}}
		writeJSON(w, 200, map[string]any{"object": "list", "data": models})
	}
}

func (s server) chat(w http.ResponseWriter, r *http.Request) {
	id := r.Header.Get("X-Request-ID")
	if !requestIDPattern.MatchString(id) {
		var random [16]byte
		if _, err := rand.Read(random[:]); err != nil {
			writeError(w, 500, "internal_error", "Could not create request ID.")
			return
		}
		id = hex.EncodeToString(random[:])
	}
	w.Header().Set("X-Request-ID", id)
	w.Header().Set("Cache-Control", "no-store")
	if !s.authorized(w, r) {
		return
	}
	if responseType(r.Header.Get("Content-Type")) != "application/json" {
		writeError(w, 415, "unsupported_media_type", "Send an application/json chat request.")
		return
	}
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxRequest))
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			writeError(w, 413, "request_too_large", "Request exceeds 64 KiB.")
			return
		}
		writeError(w, 400, "invalid_request", "Could not read request body.")
		return
	}
	var payload map[string]json.RawMessage
	var model string
	var messages []json.RawMessage
	if json.Unmarshal(raw, &payload) != nil ||
		json.Unmarshal(payload["model"], &model) != nil || !identifier.MatchString(model) ||
		json.Unmarshal(payload["messages"], &messages) != nil || len(messages) == 0 {
		writeError(w, 400, "invalid_request", "A model alias and nonempty messages array are required.")
		return
	}
	for _, message := range messages {
		if !isJSONObject(message) {
			writeError(w, 400, "invalid_request", "Each message must be a JSON object.")
			return
		}
	}
	var stream bool
	if value, ok := payload["stream"]; ok && (bytes.Equal(value, []byte("null")) || json.Unmarshal(value, &stream) != nil) {
		writeError(w, 400, "invalid_request", "The stream field must be a boolean.")
		return
	}
	if model != s.config.Alias {
		writeError(w, 404, "model_not_found", "Model alias is not configured.")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), s.config.timeout)
	defer cancel()
	controller := http.NewResponseController(w)
	if deadline, ok := ctx.Deadline(); ok {
		_ = controller.SetWriteDeadline(deadline.Add(time.Second))
	}
	log := s.logger.With("request_id", id, "alias", model, "stream", stream)
	allTimedOut := true
	for _, provider := range s.config.Providers {
		if ctx.Err() != nil {
			break
		}
		payload["model"], _ = json.Marshal(provider.Model)
		body, err := json.Marshal(payload)
		if err != nil {
			writeError(w, 500, "internal_error", "Could not build provider request.")
			return
		}
		start := time.Now()
		result := s.attempt(ctx, w, controller, provider, id, body, stream)
		log.Info("provider_attempt", "provider", provider.Name, "outcome", result.outcome,
			"status", result.status, "elapsed_ms", time.Since(start).Milliseconds())
		if result.committed || r.Context().Err() != nil {
			return
		}
		if !result.retry {
			writeError(w, result.status, "upstream_rejected", "The upstream provider rejected the request.")
			return
		}
		allTimedOut = allTimedOut && result.outcome == "timeout"
	}
	if r.Context().Err() != nil {
		return
	}
	if errors.Is(ctx.Err(), context.DeadlineExceeded) || allTimedOut {
		writeError(w, 504, "upstream_timeout", "No provider answered within the deadline.")
		return
	}
	writeError(w, 502, "upstream_unavailable", "No configured provider returned a valid response.")
}

type attemptResult struct {
	outcome   string
	status    int
	retry     bool
	committed bool
}

func (s server) attempt(ctx context.Context, w http.ResponseWriter, controller *http.ResponseController,
	p Provider, id string, body []byte, stream bool) attemptResult {
	ctx, cancel := context.WithTimeout(ctx, p.timeout)
	defer cancel()
	failure := func(outcome string) attemptResult {
		if errors.Is(ctx.Err(), context.DeadlineExceeded) {
			outcome = "timeout"
		} else if errors.Is(ctx.Err(), context.Canceled) {
			outcome = "cancelled"
		}
		return attemptResult{outcome: outcome, retry: true}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.endpoint, bytes.NewReader(body))
	if err != nil {
		return failure("invalid_provider_request")
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Request-ID", id)
	if stream {
		req.Header.Set("Accept", "text/event-stream")
	} else {
		req.Header.Set("Accept", "application/json")
	}
	if p.token != "" {
		req.Header.Set("Authorization", "Bearer "+p.token)
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return failure("connection_error")
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		switch {
		case resp.StatusCode == 408 || resp.StatusCode == 429 || resp.StatusCode >= 500:
			return attemptResult{outcome: "retryable_status", status: resp.StatusCode, retry: true}
		case resp.StatusCode >= 400 && resp.StatusCode < 500:
			return attemptResult{outcome: "rejected_status", status: resp.StatusCode}
		default:
			return attemptResult{outcome: "unexpected_status", status: resp.StatusCode, retry: true}
		}
	}
	if !stream {
		data, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
		if err != nil {
			return failure("incomplete_json")
		}
		if len(data) > maxResponse || responseType(resp.Header.Get("Content-Type")) != "application/json" || !validCompletion(data) {
			return failure("invalid_json")
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Gateway-Provider", p.Name)
		if _, err := w.Write(data); err != nil {
			return attemptResult{outcome: "client_write_failed", committed: true, status: 200}
		}
		return attemptResult{outcome: "success", committed: true, status: 200}
	}
	if responseType(resp.Header.Get("Content-Type")) != "text/event-stream" {
		return failure("invalid_stream_type")
	}
	reader := bufio.NewReader(resp.Body)
	committed := false
	for {
		event, err := readEvent(reader)
		if err != nil || (len(event.data) != 0 && !event.validData()) {
			if committed {
				result := failure("incomplete_stream")
				return attemptResult{outcome: result.outcome, committed: true, status: 200}
			}
			return failure("invalid_first_event")
		}
		if !committed {
			if len(event.data) == 0 {
				continue
			}
			if event.done() {
				return failure("empty_stream")
			}
			w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
			w.Header().Set("X-Accel-Buffering", "no")
			w.Header().Set("X-Gateway-Provider", p.Name)
			committed = true
		}
		if _, err := w.Write(event.frame); err != nil || controller.Flush() != nil {
			return attemptResult{outcome: "client_write_failed", committed: true, status: 200}
		}
		if event.done() {
			return attemptResult{outcome: "success", committed: true, status: 200}
		}
	}
}

func responseType(header string) string {
	mediaType, _, _ := mime.ParseMediaType(header)
	return mediaType
}

func writeJSON(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}

func writeError(w http.ResponseWriter, status int, code, message string) {
	writeJSON(w, status, map[string]any{"error": map[string]string{
		"type": "gateway_error", "code": code, "message": message,
	}})
}
