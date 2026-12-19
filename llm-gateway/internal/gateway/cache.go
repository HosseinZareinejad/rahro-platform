package gateway

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"time"

	"github.com/redis/go-redis/v9"
)

const maxCacheEntry = 256 << 10

// cachePolicy decides eligibility. Only a request that is explicitly marked
// public, uses an allowlisted alias, has temperature 0, does not stream and
// carries no tools can be cached. Everything else is a BYPASS.
func cachePolicy(config Config, key KeySpec, alias string, payload map[string]json.RawMessage, stream bool, r *http.Request) bool {
	spec := config.Cache
	if spec == nil || !spec.Enabled || !key.AllowCache || !spec.models[alias] || stream {
		return false
	}
	if r.Header.Get("X-Gateway-Cache") != "public" {
		return false
	}
	for _, field := range []string{"tools", "tool_choice", "functions", "function_call", "n", "logprobs"} {
		if _, ok := payload[field]; ok {
			return false
		}
	}
	var temperature float64
	raw, ok := payload["temperature"]
	return ok && json.Unmarshal(raw, &temperature) == nil && temperature == 0
}

// cacheKey scopes the entry by tenant, alias, routing revision, KB version and
// the canonical request (keys sorted, whitespace removed).
func cacheKey(prefix, tenant, alias, revision, kbVersion string, payload map[string]json.RawMessage) (string, error) {
	canonical := make(map[string]any, len(payload))
	for field, raw := range payload {
		if field == "stream" || field == "stream_options" {
			continue
		}
		// Decoding numbers as float64 makes 0 and 0.0 the same key.
		var value any
		if err := json.Unmarshal(raw, &value); err != nil {
			return "", err
		}
		canonical[field] = value
	}
	encoded, err := json.Marshal(map[string]any{
		"tenant": tenant, "alias": alias, "routing": revision, "kb": kbVersion, "request": canonical,
	})
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(encoded)
	return prefix + "cache:" + hex.EncodeToString(sum[:]), nil
}

type cachedResponse struct {
	Provider string          `json:"provider"`
	Body     json.RawMessage `json:"body"`
}

type responseCache struct {
	client redis.Cmdable
	ttl    time.Duration
}

func (c *responseCache) get(ctx context.Context, key string) (*cachedResponse, error) {
	raw, err := c.client.Get(ctx, key).Bytes()
	if err == redis.Nil {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var entry cachedResponse
	if err := json.Unmarshal(raw, &entry); err != nil {
		return nil, nil
	}
	return &entry, nil
}

func (c *responseCache) put(ctx context.Context, key, provider string, body []byte) error {
	if len(body) > maxCacheEntry {
		return nil
	}
	encoded, err := json.Marshal(cachedResponse{Provider: provider, Body: body})
	if err != nil {
		return err
	}
	return c.client.Set(ctx, key, encoded, c.ttl).Err()
}
