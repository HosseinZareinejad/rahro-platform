package gateway

import (
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
)

// Labels are bounded by configuration: alias, provider, model and tenant come
// from the config file; outcome and status class from fixed code paths. No
// request IDs, user IDs or prompt content.
type metrics struct {
	registry      *prometheus.Registry
	requests      *prometheus.CounterVec
	duration      *prometheus.HistogramVec
	ttft          *prometheus.HistogramVec
	overhead      prometheus.Histogram
	attempts      *prometheus.CounterVec
	upstream      *prometheus.HistogramVec
	fallbacks     *prometheus.CounterVec
	circuit       *prometheus.GaugeVec
	transitions   *prometheus.CounterVec
	rateLimited   *prometheus.CounterVec
	limiterErrors prometheus.Counter
	cache         *prometheus.CounterVec
	tokens        *prometheus.CounterVec
	cost          *prometheus.CounterVec
	unknown       *prometheus.CounterVec
	inflight      prometheus.Gauge
}

var latencyBuckets = []float64{.001, .0025, .005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30, 60}

func newMetrics() *metrics {
	m := &metrics{registry: prometheus.NewRegistry()}
	ns := "rahro_gateway"
	m.requests = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "requests_total",
		Help: "Chat completion requests by alias, stream flag and status class."}, []string{"alias", "stream", "code"})
	m.duration = prometheus.NewHistogramVec(prometheus.HistogramOpts{Namespace: ns, Name: "request_duration_seconds",
		Help: "Time from request receipt to the last byte written.", Buckets: latencyBuckets}, []string{"alias", "stream"})
	m.ttft = prometheus.NewHistogramVec(prometheus.HistogramOpts{Namespace: ns, Name: "ttft_seconds",
		Help: "Time from request receipt to the first committed SSE frame.", Buckets: latencyBuckets}, []string{"alias"})
	m.overhead = prometheus.NewHistogram(prometheus.HistogramOpts{Namespace: ns, Name: "overhead_seconds",
		Help:    "Non-streaming single-attempt requests: total gateway time minus the upstream round trip (request sent to body read).",
		Buckets: []float64{.0001, .00025, .0005, .001, .0025, .005, .01, .025, .05, .1}})
	m.attempts = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "upstream_attempts_total",
		Help: "Provider attempts by outcome."}, []string{"provider", "outcome"})
	m.upstream = prometheus.NewHistogramVec(prometheus.HistogramOpts{Namespace: ns, Name: "upstream_duration_seconds",
		Help: "Provider attempt duration.", Buckets: latencyBuckets}, []string{"provider"})
	m.fallbacks = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "fallbacks_total",
		Help: "Successful responses served after at least one earlier failed or skipped target."}, []string{"alias", "provider"})
	m.circuit = prometheus.NewGaugeVec(prometheus.GaugeOpts{Namespace: ns, Name: "circuit_state",
		Help: "Circuit state per provider: 0 closed, 1 open, 2 half-open."}, []string{"provider"})
	m.transitions = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "circuit_transitions_total",
		Help: "Circuit state changes."}, []string{"provider", "state"})
	m.rateLimited = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "ratelimit_rejections_total",
		Help: "Requests rejected by the tenant quota."}, []string{"tenant", "reason"})
	m.limiterErrors = prometheus.NewCounter(prometheus.CounterOpts{Namespace: ns, Name: "ratelimit_errors_total",
		Help: "Quota checks that failed because Redis was unavailable."})
	m.cache = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "cache_requests_total",
		Help: "Response cache results: hit, miss, bypass or error."}, []string{"result"})
	m.tokens = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "tokens_total",
		Help: "Provider-reported tokens."}, []string{"tenant", "provider", "model", "type"})
	m.cost = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "cost_usd_total",
		Help: "Cost from configured prices."}, []string{"tenant", "provider", "model"})
	m.unknown = prometheus.NewCounterVec(prometheus.CounterOpts{Namespace: ns, Name: "usage_unknown_total",
		Help: "Responses whose usage or price is unknown."}, []string{"provider", "reason"})
	m.inflight = prometheus.NewGauge(prometheus.GaugeOpts{Namespace: ns, Name: "inflight_requests",
		Help: "Chat requests in progress."})
	m.registry.MustRegister(m.requests, m.duration, m.ttft, m.overhead, m.attempts, m.upstream, m.fallbacks,
		m.circuit, m.transitions, m.rateLimited, m.limiterErrors, m.cache, m.tokens, m.cost, m.unknown, m.inflight,
		collectors.NewGoCollector(), collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}))
	return m
}

func statusClass(code int) string {
	return [...]string{"0xx", "1xx", "2xx", "3xx", "4xx", "5xx"}[min(code/100, 5)]
}
