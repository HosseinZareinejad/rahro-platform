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
	"math"
	mrand "math/rand/v2"
	"mime"
	"net"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus/promhttp"
	"github.com/redis/go-redis/v9"
)

const (
	maxRequest  = 64 << 10
	maxResponse = 1 << 20
)

var identifier = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`)
var requestIDPattern = regexp.MustCompile(`^[a-f0-9]{32}$`)

// Options injects dependencies for tests and for sharing one Redis client.
type Options struct {
	Redis redis.UniversalClient
	Now   func() time.Time
	// Dial replaces the upstream dialer (tests). The connect timeout still applies.
	Dial func(ctx context.Context, network, address string) (net.Conn, error)
}

type server struct {
	config   Config
	client   *http.Client
	logger   *slog.Logger
	metrics  *metrics
	breakers map[string]*breaker
	redis    redis.UniversalClient
	limiter  *limiter
	cache    *responseCache
	ledger   *ledger
	now      func() time.Time
}

func New(config Config, logger *slog.Logger) (http.Handler, error) {
	return NewWithOptions(config, logger, Options{})
}

func NewWithOptions(config Config, logger *slog.Logger, options Options) (http.Handler, error) {
	config, err := config.resolve()
	if err != nil {
		return nil, err
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	dial := options.Dial
	if dial == nil {
		dial = (&net.Dialer{KeepAlive: 30 * time.Second}).DialContext
	}
	connectTimeout := config.connectTimeout
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		ctx, cancel := context.WithTimeout(ctx, connectTimeout)
		defer cancel()
		return dial(ctx, network, address)
	}
	transport.MaxIdleConns = 512
	transport.MaxIdleConnsPerHost = 256
	s := &server{
		config: config, logger: logger, metrics: newMetrics(), breakers: map[string]*breaker{},
		now: time.Now,
		client: &http.Client{
			Transport: transport,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}
	if options.Now != nil {
		s.now = options.Now
	}
	for _, p := range config.Providers {
		name := p.Name
		s.metrics.circuit.WithLabelValues(name).Set(0)
		s.breakers[name] = newBreaker(config.Breaker.Failures, config.Breaker.openFor, func(state circuitState) {
			s.metrics.circuit.WithLabelValues(name).Set(float64(state))
			s.metrics.transitions.WithLabelValues(name, state.String()).Inc()
			logger.Warn("circuit_state", "provider", name, "state", state.String())
		})
		s.breakers[name].now = s.now
	}
	if config.Redis != nil {
		s.redis = options.Redis
		if s.redis == nil {
			s.redis = redis.NewClient(&redis.Options{
				Addr: config.Redis.addr, DialTimeout: 500 * time.Millisecond,
				ReadTimeout: 300 * time.Millisecond, WriteTimeout: 300 * time.Millisecond,
				PoolSize: 64, MaxRetries: 1,
			})
		}
		s.limiter = &limiter{client: s.redis, prefix: config.Redis.KeyPrefix, now: s.now}
		s.ledger = &ledger{client: s.redis, prefix: config.Redis.KeyPrefix, now: s.now}
		if config.Cache != nil && config.Cache.Enabled {
			s.cache = &responseCache{client: s.redis, ttl: config.Cache.ttl}
		}
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", health)
	mux.HandleFunc("GET /readyz", s.ready)
	mux.Handle("GET /metrics", promhttp.HandlerFor(s.metrics.registry, promhttp.HandlerOpts{}))
	mux.HandleFunc("GET /v1/models", s.models)
	mux.HandleFunc("POST /v1/chat/completions", s.chat)
	return mux, nil
}

func health(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

// ready reports the loaded configuration and, when quotas depend on Redis in
// fail-closed mode, Redis reachability. Provider health is per request.
func (s *server) ready(w http.ResponseWriter, r *http.Request) {
	if s.redis != nil && s.config.Redis.OnError == "deny" {
		ctx, cancel := context.WithTimeout(r.Context(), time.Second)
		defer cancel()
		if err := s.redis.Ping(ctx).Err(); err != nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "redis_unavailable"})
			return
		}
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok", "config_revision": s.config.revision})
}

func (s *server) authorized(w http.ResponseWriter, r *http.Request) (KeySpec, bool) {
	token, found := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	got := sha256.Sum256([]byte(token))
	match := -1
	for i, key := range s.config.Keys {
		want := sha256.Sum256([]byte(key.key))
		if subtle.ConstantTimeCompare(got[:], want[:]) == 1 {
			match = i
		}
	}
	if found && match >= 0 {
		return s.config.Keys[match], true
	}
	w.Header().Set("WWW-Authenticate", "Bearer")
	writeError(w, 401, "unauthorized", "Valid gateway credentials are required.")
	return KeySpec{}, false
}

func (s *server) models(w http.ResponseWriter, r *http.Request) {
	key, ok := s.authorized(w, r)
	if !ok {
		return
	}
	models := []map[string]string{}
	for _, alias := range s.config.aliases() {
		if key.allowed[alias] {
			models = append(models, map[string]string{"id": alias, "object": "model", "owned_by": "rahro"})
		}
	}
	writeJSON(w, 200, map[string]any{"object": "list", "data": models})
}

type recorder struct {
	http.ResponseWriter
	code int
}

func (r *recorder) WriteHeader(code int) {
	if r.code == 0 {
		r.code = code
	}
	r.ResponseWriter.WriteHeader(code)
}

func (r *recorder) Write(data []byte) (int, error) {
	if r.code == 0 {
		r.code = 200
	}
	return r.ResponseWriter.Write(data)
}

func (r *recorder) Unwrap() http.ResponseWriter { return r.ResponseWriter }

func (s *server) chat(rw http.ResponseWriter, r *http.Request) {
	received := s.now()
	w := &recorder{ResponseWriter: rw}
	alias, streamLabel := "unknown", "false"
	s.metrics.inflight.Inc()
	defer func() {
		s.metrics.inflight.Dec()
		s.metrics.requests.WithLabelValues(alias, streamLabel, statusClass(w.code)).Inc()
		s.metrics.duration.WithLabelValues(alias, streamLabel).Observe(s.now().Sub(received).Seconds())
	}()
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
	key, ok := s.authorized(w, r)
	if !ok {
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
	route := s.config.Models[model]
	if route == nil {
		writeError(w, 404, "model_not_found", "Model alias is not configured.")
		return
	}
	if !key.allowed[model] {
		writeError(w, 403, "model_not_allowed", "This key may not use the model alias.")
		return
	}
	alias, streamLabel = model, strconv.FormatBool(stream)
	ctx, cancel := context.WithTimeout(r.Context(), s.config.timeout)
	defer cancel()
	log := s.logger.With("request_id", id, "alias", model, "tenant", key.Tenant, "stream", stream)

	estimate := estimateTokens(messages, payload)
	reserved := false
	if s.limiter != nil {
		allowed, wait, err := s.limiter.reserve(ctx, key, estimate)
		switch {
		case errors.Is(err, errExceedsLimit):
			s.metrics.rateLimited.WithLabelValues(key.Tenant, "request_too_large").Inc()
			writeError(w, 429, "request_exceeds_quota", "The request needs more tokens than the per-minute quota allows.")
			return
		case err != nil:
			s.metrics.limiterErrors.Inc()
			log.Warn("quota_check_failed", "error", err.Error(), "on_error", s.config.Redis.OnError)
			if s.config.Redis.OnError == "deny" {
				writeError(w, 503, "quota_unavailable", "Quota service is unavailable.")
				return
			}
		case !allowed:
			s.metrics.rateLimited.WithLabelValues(key.Tenant, "quota").Inc()
			w.Header().Set("Retry-After", strconv.Itoa(int(math.Ceil(wait.Seconds()))))
			writeError(w, 429, "rate_limited", "Tenant quota exceeded.")
			return
		default:
			reserved = true
		}
	}
	// settle replaces the reservation with reported usage, refunds it when no
	// provider produced output, and keeps it when usage is unknown.
	settle := func(delta int64) {
		if reserved && delta != 0 {
			bg, done := context.WithTimeout(context.Background(), 500*time.Millisecond)
			defer done()
			if err := s.limiter.adjust(bg, key, delta); err != nil {
				s.metrics.limiterErrors.Inc()
			}
		}
	}

	cacheable, cacheID := false, ""
	if s.config.Cache != nil && s.config.Cache.Enabled {
		w.Header().Set("X-Cache", "BYPASS")
		if s.cache != nil && cachePolicy(s.config, key, model, payload, stream, r) {
			cacheID, err = cacheKey(s.config.Redis.KeyPrefix, key.Tenant, model, route.revision, r.Header.Get("X-KB-Version"), payload)
			if err == nil {
				entry, err := s.cache.get(ctx, cacheID)
				switch {
				case err != nil:
					s.metrics.cache.WithLabelValues("error").Inc()
				case entry != nil:
					s.metrics.cache.WithLabelValues("hit").Inc()
					settle(-estimate)
					s.account(log, ledgerEntry{tenant: key.Tenant, provider: entry.Provider, cacheHit: true})
					w.Header().Set("X-Cache", "HIT")
					w.Header().Set("X-Gateway-Provider", entry.Provider)
					w.Header().Set("Content-Type", "application/json")
					_, _ = w.Write(entry.Body)
					return
				default:
					cacheable = true
					s.metrics.cache.WithLabelValues("miss").Inc()
					w.Header().Set("X-Cache", "MISS")
				}
			}
		} else {
			s.metrics.cache.WithLabelValues("bypass").Inc()
		}
	}

	controller := http.NewResponseController(w)
	if deadline, ok := ctx.Deadline(); ok {
		_ = controller.SetWriteDeadline(deadline.Add(time.Second))
	}
	_, clientUsage := payload["stream_options"]
	attemptsLeft := s.config.Retry.MaxAttempts
	allTimedOut, tried, degraded, circuitOpen := true, 0, false, false
	for _, target := range route.Chain {
		p := target.provider
		if reason := incompatible(p, stream, payload); reason != "" {
			s.metrics.attempts.WithLabelValues(p.Name, "skipped_"+reason).Inc()
			degraded = true
			continue
		}
		cb := s.breakers[p.Name]
		for try := 1; try <= s.config.Retry.AttemptsPerProvider && attemptsLeft > 0 && ctx.Err() == nil; try++ {
			if !cb.allow() {
				s.metrics.attempts.WithLabelValues(p.Name, "circuit_open").Inc()
				degraded, circuitOpen = true, true
				break
			}
			attemptsLeft--
			tried++
			payload["model"], _ = json.Marshal(target.Model)
			if stream && !clientUsage && p.caps.StreamUsage {
				payload["stream_options"] = json.RawMessage(`{"include_usage":true}`)
			} else if !clientUsage {
				delete(payload, "stream_options")
			}
			body, err := json.Marshal(payload)
			if err != nil {
				cb.release()
				writeError(w, 500, "internal_error", "Could not build provider request.")
				return
			}
			start := s.now()
			result := s.attempt(ctx, w, controller, p, id, body, stream, received, model)
			elapsed := s.now().Sub(start)
			s.metrics.attempts.WithLabelValues(p.Name, result.outcome).Inc()
			s.metrics.upstream.WithLabelValues(p.Name).Observe(elapsed.Seconds())
			log.Info("provider_attempt", "provider", p.Name, "try", try, "outcome", result.outcome,
				"status", result.status, "elapsed_ms", elapsed.Milliseconds())
			switch {
			case result.outcome == "success":
				cb.success()
			case r.Context().Err() != nil && !result.committed:
				cb.release()
			case !result.retry && !result.committed:
				cb.success() // the provider answered; the request itself was rejected
			default:
				cb.failure()
			}
			if result.outcome == "success" && (degraded || tried > 1) {
				s.metrics.fallbacks.WithLabelValues(model, p.Name).Inc()
			}
			if result.outcome == "success" && !stream {
				s.writeCompletion(w, log, key, p.Name, target.Model, result, cacheable, cacheID, estimate, settle)
				if tried == 1 {
					s.metrics.overhead.Observe(math.Max(0, s.now().Sub(received).Seconds()-result.upstream.Seconds()))
				}
				return
			}
			if result.committed {
				s.finishStream(log, key, p.Name, target.Model, result, estimate, settle)
				return
			}
			if r.Context().Err() != nil {
				settle(-estimate)
				return
			}
			if !result.retry {
				settle(-estimate)
				writeError(w, result.status, "upstream_rejected", "The upstream provider rejected the request.")
				return
			}
			allTimedOut = allTimedOut && result.outcome == "timeout"
			degraded = true
			if try < s.config.Retry.AttemptsPerProvider {
				if !s.backoff(ctx, try, result.retryAfter) {
					break
				}
			}
		}
	}
	settle(-estimate)
	if r.Context().Err() != nil {
		return
	}
	switch {
	case errors.Is(ctx.Err(), context.DeadlineExceeded) || (tried > 0 && allTimedOut):
		writeError(w, 504, "upstream_timeout", "No provider answered within the deadline.")
	case tried == 0 && circuitOpen:
		w.Header().Set("Retry-After", strconv.Itoa(int(math.Ceil(s.config.Breaker.openFor.Seconds()))))
		writeError(w, 503, "providers_unavailable", "Every provider circuit is open.")
	case tried == 0:
		writeError(w, 422, "no_compatible_provider", "No configured provider supports this request.")
	default:
		writeError(w, 502, "upstream_unavailable", "No configured provider returned a valid response.")
	}
}

// backoff sleeps before retrying the same provider: exponential with full
// jitter, or the provider's Retry-After when it fits within max_backoff.
func (s *server) backoff(ctx context.Context, try int, retryAfter time.Duration) bool {
	wait := s.config.Retry.backoff << (try - 1)
	wait = time.Duration(mrand.Int64N(int64(wait) + 1))
	if retryAfter > 0 && retryAfter <= s.config.Retry.maxBackoff {
		wait = retryAfter
	}
	wait = min(wait, s.config.Retry.maxBackoff)
	if deadline, ok := ctx.Deadline(); ok && time.Until(deadline) <= wait {
		return false
	}
	timer := time.NewTimer(wait)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

func incompatible(p *Provider, stream bool, payload map[string]json.RawMessage) string {
	if stream && !p.caps.Stream {
		return "stream"
	}
	if _, ok := payload["tools"]; ok && !p.caps.Tools {
		return "tools"
	}
	if raw, ok := payload["response_format"]; ok && bytes.Contains(raw, []byte(`"json_schema"`)) && !p.caps.JSONSchema {
		return "json_schema"
	}
	return ""
}

func (s *server) writeCompletion(w http.ResponseWriter, log *slog.Logger, key KeySpec, provider, model string,
	result attemptResult, cacheable bool, cacheID string, estimate int64, settle func(int64)) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("X-Gateway-Provider", provider)
	entry := ledgerEntry{tenant: key.Tenant, provider: provider, model: model, usage: result.usage, usageKnown: result.usageKnown}
	if result.usageKnown {
		entry.cost, entry.priceKnown = costMicroUSD(s.config.Pricing, provider, model, result.usage)
		settle(result.usage.PromptTokens + result.usage.CompletionTokens - estimate)
		if entry.priceKnown {
			w.Header().Set("X-Gateway-Cost-USD", strconv.FormatFloat(float64(entry.cost)/1e6, 'f', 6, 64))
		} else {
			w.Header().Set("X-Gateway-Cost-USD", "unknown")
		}
	} else {
		w.Header().Set("X-Gateway-Cost-USD", "unknown")
	}
	if _, err := w.Write(result.body); err != nil {
		log.Info("client_write_failed", "provider", provider)
	}
	if cacheable {
		bg, done := context.WithTimeout(context.Background(), 300*time.Millisecond)
		if err := s.cache.put(bg, cacheID, provider, result.body); err != nil {
			s.metrics.cache.WithLabelValues("error").Inc()
		}
		done()
	}
	s.account(log, entry)
}

func (s *server) finishStream(log *slog.Logger, key KeySpec, provider, model string, result attemptResult,
	estimate int64, settle func(int64)) {
	entry := ledgerEntry{tenant: key.Tenant, provider: provider, model: model, usage: result.usage, usageKnown: result.usageKnown}
	if result.usageKnown {
		entry.cost, entry.priceKnown = costMicroUSD(s.config.Pricing, provider, model, result.usage)
		settle(result.usage.PromptTokens + result.usage.CompletionTokens - estimate)
	}
	s.account(log, entry)
}

// account updates metrics and the Redis ledger. Ledger failures never fail the request.
func (s *server) account(log *slog.Logger, e ledgerEntry) {
	switch {
	case e.cacheHit:
	case !e.usageKnown:
		s.metrics.unknown.WithLabelValues(e.provider, "usage").Inc()
	default:
		s.metrics.tokens.WithLabelValues(e.tenant, e.provider, e.model, "prompt").Add(float64(e.usage.PromptTokens))
		s.metrics.tokens.WithLabelValues(e.tenant, e.provider, e.model, "completion").Add(float64(e.usage.CompletionTokens))
		if e.priceKnown {
			s.metrics.cost.WithLabelValues(e.tenant, e.provider, e.model).Add(float64(e.cost) / 1e6)
		} else {
			s.metrics.unknown.WithLabelValues(e.provider, "price").Inc()
		}
	}
	if s.ledger == nil {
		return
	}
	bg, done := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer done()
	if err := s.ledger.record(bg, e); err != nil {
		log.Warn("ledger_write_failed", "error", err.Error())
	}
}

type attemptResult struct {
	outcome    string
	status     int
	retry      bool
	committed  bool
	body       []byte
	usage      usage
	usageKnown bool
	upstream   time.Duration
	retryAfter time.Duration
}

func (s *server) attempt(ctx context.Context, w http.ResponseWriter, controller *http.ResponseController,
	p *Provider, id string, body []byte, stream bool, received time.Time, alias string) attemptResult {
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
	sent := s.now()
	resp, err := s.client.Do(req)
	if err != nil {
		return failure("connection_error")
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != 200 {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 64<<10))
		switch {
		case resp.StatusCode == 408 || resp.StatusCode == 429 || resp.StatusCode >= 500:
			result := attemptResult{outcome: "retryable_status", status: resp.StatusCode, retry: true}
			if seconds, err := strconv.Atoi(resp.Header.Get("Retry-After")); err == nil && seconds >= 0 {
				result.retryAfter = time.Duration(seconds) * time.Second
			}
			return result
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
		u, known := parseUsage(data)
		return attemptResult{outcome: "success", status: 200, body: data, usage: u, usageKnown: known,
			upstream: s.now().Sub(sent)}
	}
	if responseType(resp.Header.Get("Content-Type")) != "text/event-stream" {
		return failure("invalid_stream_type")
	}
	reader := bufio.NewReader(resp.Body)
	committed := false
	var u usage
	known := false
	for {
		event, err := readEvent(reader)
		if err != nil || (len(event.data) != 0 && !event.validData()) {
			if committed {
				result := failure("incomplete_stream")
				return attemptResult{outcome: result.outcome, committed: true, status: 200, usage: u, usageKnown: known}
			}
			return failure("invalid_first_event")
		}
		first := !committed
		if first {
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
		if parsed, ok := parseUsage(event.data); ok {
			u, known = parsed, true
		}
		if _, err := w.Write(event.frame); err != nil || controller.Flush() != nil {
			return attemptResult{outcome: "client_write_failed", committed: true, status: 200, usage: u, usageKnown: known}
		}
		if first {
			s.metrics.ttft.WithLabelValues(alias).Observe(s.now().Sub(received).Seconds())
		}
		if event.done() {
			return attemptResult{outcome: "success", committed: true, status: 200, usage: u, usageKnown: known}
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
