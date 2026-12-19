package gateway

import (
	"context"
	"errors"
	"time"

	"github.com/redis/go-redis/v9"
)

// Two token buckets per tenant, refilled continuously over one minute: one for
// requests (cost 1) and one for tokens (cost = estimated prompt + max output).
// The script checks and debits both atomically, so replicas sharing Redis share
// the quota. Time comes from the caller to keep the script deterministic.
var reserveScript = redis.NewScript(`
local now = tonumber(ARGV[1])
local result = {1, 0}
local function level(key, capacity)
  local state = redis.call('HMGET', key, 'tokens', 'ts')
  local tokens = tonumber(state[1]) or capacity
  local ts = tonumber(state[2]) or now
  local rate = capacity / 60000
  return math.min(capacity, tokens + math.max(0, now - ts) * rate), rate
end
local buckets = {}
for i = 1, 2 do
  local capacity = tonumber(ARGV[i * 2])
  local cost = tonumber(ARGV[i * 2 + 1])
  if capacity > 0 then
    if cost > capacity then
      return {0, -1}
    end
    local tokens, rate = level(KEYS[i], capacity)
    buckets[i] = tokens
    if tokens < cost then
      result[1] = 0
      result[2] = math.max(result[2], math.ceil((cost - tokens) / rate))
    end
  end
end
if result[1] == 1 then
  for i = 1, 2 do
    local capacity = tonumber(ARGV[i * 2])
    if capacity > 0 then
      local cost = tonumber(ARGV[i * 2 + 1])
      redis.call('HSET', KEYS[i], 'tokens', buckets[i] - cost, 'ts', now)
      redis.call('PEXPIRE', KEYS[i], 120000)
    end
  end
end
return result
`)

// Positive delta charges more tokens, negative refunds. Overruns may push the
// bucket below zero so the next requests wait; refunds never exceed capacity.
var adjustScript = redis.NewScript(`
local now = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local delta = tonumber(ARGV[3])
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1]) or capacity
local ts = tonumber(state[2]) or now
tokens = math.min(capacity, tokens + math.max(0, now - ts) * capacity / 60000)
tokens = math.max(-capacity, math.min(capacity, tokens - delta))
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('PEXPIRE', KEYS[1], 120000)
return 1
`)

var errExceedsLimit = errors.New("request exceeds the tenant's per-minute token limit")

type limiter struct {
	client redis.Scripter
	prefix string
	now    func() time.Time
}

func (l *limiter) reserve(ctx context.Context, key KeySpec, tokens int64) (bool, time.Duration, error) {
	if key.RPM == 0 && key.TPM == 0 {
		return true, 0, nil
	}
	keys := []string{l.prefix + "rl:rpm:" + key.Tenant, l.prefix + "rl:tpm:" + key.Tenant}
	values, err := reserveScript.Run(ctx, l.client, keys,
		l.now().UnixMilli(), key.RPM, 1, key.TPM, tokens).Int64Slice()
	if err != nil {
		return false, 0, err
	}
	if values[1] < 0 {
		return false, 0, errExceedsLimit
	}
	return values[0] == 1, time.Duration(values[1]) * time.Millisecond, nil
}

func (l *limiter) adjust(ctx context.Context, key KeySpec, delta int64) error {
	if key.TPM == 0 || delta == 0 {
		return nil
	}
	return adjustScript.Run(ctx, l.client, []string{l.prefix + "rl:tpm:" + key.Tenant},
		l.now().UnixMilli(), key.TPM, delta).Err()
}
