package gateway

import (
	"context"
	"encoding/json"
	"math"
	"time"
	"unicode/utf8"

	"github.com/redis/go-redis/v9"
)

type usage struct {
	PromptTokens     int64 `json:"prompt_tokens"`
	CompletionTokens int64 `json:"completion_tokens"`
	TotalTokens      int64 `json:"total_tokens"`
}

func (u usage) valid() bool {
	return u.PromptTokens >= 0 && u.CompletionTokens >= 0 && u.PromptTokens+u.CompletionTokens > 0
}

// parseUsage reads the OpenAI usage object from a completion or a final chunk.
func parseUsage(data []byte) (usage, bool) {
	var envelope struct {
		Usage *usage `json:"usage"`
	}
	if json.Unmarshal(data, &envelope) != nil || envelope.Usage == nil || !envelope.Usage.valid() {
		return usage{}, false
	}
	return *envelope.Usage, true
}

// estimateTokens reserves quota before the call: about four bytes of UTF-8
// per token for the prompt (Persian text is two bytes per letter) plus the
// requested output budget, or 512 when the client sets none. Reconciliation
// replaces the estimate with reported usage afterwards.
func estimateTokens(messages []json.RawMessage, payload map[string]json.RawMessage) int64 {
	var size int
	for _, message := range messages {
		var m struct {
			Content any `json:"content"`
		}
		if json.Unmarshal(message, &m) == nil {
			if text, ok := m.Content.(string); ok {
				size += len(text)
				continue
			}
		}
		size += utf8.RuneCount(message)
	}
	output := int64(512)
	for _, field := range []string{"max_tokens", "max_completion_tokens"} {
		var value int64
		if raw, ok := payload[field]; ok && json.Unmarshal(raw, &value) == nil && value > 0 {
			output = value
		}
	}
	return int64(math.Ceil(float64(size)/4)) + output + 4*int64(len(messages))
}

// costMicroUSD returns the cost in millionths of a dollar and whether a price
// is configured. Unknown prices are reported as unknown, never billed as zero.
func costMicroUSD(pricing map[string]Price, provider, model string, u usage) (int64, bool) {
	price, ok := pricing[provider+"/"+model]
	if !ok {
		return 0, false
	}
	// One token at $p per million tokens costs p micro-dollars.
	micro := float64(u.PromptTokens)*price.InputPerMTok + float64(u.CompletionTokens)*price.OutputPerMTok
	return int64(math.Round(micro)), true
}

type ledger struct {
	client redis.Cmdable
	prefix string
	now    func() time.Time
}

type ledgerEntry struct {
	tenant, provider, model string
	usage                   usage
	usageKnown              bool
	cost                    int64
	priceKnown              bool
	cacheHit                bool
}

// record adds one request to the tenant's daily hash. Usage, cost and unknown
// counts stay separate so a missing price never looks like a free request.
func (l *ledger) record(ctx context.Context, e ledgerEntry) error {
	key := l.prefix + "ledger:" + e.tenant + ":" + l.now().UTC().Format("2006-01-02")
	pipe := l.client.TxPipeline()
	pipe.HIncrBy(ctx, key, "requests", 1)
	switch {
	case e.cacheHit:
		pipe.HIncrBy(ctx, key, "cache_hits", 1)
	case !e.usageKnown:
		pipe.HIncrBy(ctx, key, "usage_unknown", 1)
	default:
		pipe.HIncrBy(ctx, key, "prompt_tokens", e.usage.PromptTokens)
		pipe.HIncrBy(ctx, key, "completion_tokens", e.usage.CompletionTokens)
		if e.priceKnown {
			pipe.HIncrBy(ctx, key, "cost_micro_usd", e.cost)
		} else {
			pipe.HIncrBy(ctx, key, "price_unknown", 1)
		}
	}
	pipe.Expire(ctx, key, 35*24*time.Hour)
	_, err := pipe.Exec(ctx)
	return err
}
