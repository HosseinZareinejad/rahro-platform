package gateway

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"sort"
	"strings"
	"time"
)

// Provider is one OpenAI-compatible upstream. Model is only used by the legacy
// single-alias format, where every provider serves the alias with its own model.
type Provider struct {
	Name         string        `json:"name"`
	BaseURL      string        `json:"base_url"`
	Model        string        `json:"model,omitempty"`
	Timeout      string        `json:"timeout"`
	TokenEnv     string        `json:"token_env,omitempty"`
	Capabilities *Capabilities `json:"capabilities,omitempty"`
	endpoint     string
	timeout      time.Duration
	token        string
	caps         Capabilities
}

// Capabilities lets routing skip providers that cannot serve a request shape.
type Capabilities struct {
	Stream      bool `json:"stream"`
	JSONSchema  bool `json:"json_schema"`
	Tools       bool `json:"tools"`
	StreamUsage bool `json:"stream_usage"`
}

type Target struct {
	Provider string `json:"provider"`
	Model    string `json:"model"`
	provider *Provider
}

type Route struct {
	Chain    []Target `json:"chain"`
	revision string
}

type KeySpec struct {
	KeyEnv        string   `json:"key_env"`
	Tenant        string   `json:"tenant"`
	RPM           int64    `json:"rpm"`
	TPM           int64    `json:"tpm"`
	AllowedModels []string `json:"allowed_models"`
	AllowCache    bool     `json:"allow_cache"`
	key           string
	allowed       map[string]bool
}

// Price is USD per million tokens. Source and AsOf record where it came from;
// a missing entry means the cost is reported as unknown, never as zero.
type Price struct {
	InputPerMTok  float64 `json:"input_per_mtok"`
	OutputPerMTok float64 `json:"output_per_mtok"`
	Source        string  `json:"source"`
	AsOf          string  `json:"as_of"`
}

type CacheSpec struct {
	Enabled bool     `json:"enabled"`
	TTL     string   `json:"ttl"`
	Models  []string `json:"models"`
	ttl     time.Duration
	models  map[string]bool
}

type BreakerSpec struct {
	Failures int    `json:"failures"`
	OpenFor  string `json:"open_for"`
	openFor  time.Duration
}

type RetrySpec struct {
	AttemptsPerProvider int    `json:"attempts_per_provider"`
	MaxAttempts         int    `json:"max_attempts"`
	Backoff             string `json:"backoff"`
	MaxBackoff          string `json:"max_backoff"`
	backoff, maxBackoff time.Duration
}

type RedisSpec struct {
	AddrEnv string `json:"addr_env"`
	// OnError is "deny" (fail closed, protects budgets) or "allow" (fail open).
	OnError   string `json:"on_error"`
	KeyPrefix string `json:"key_prefix"`
	addr      string
}

type Config struct {
	// Legacy single-alias format (phase 1 and 2 configs).
	Alias  string `json:"alias,omitempty"`
	KeyEnv string `json:"key_env,omitempty"`

	RequestTimeout string `json:"request_timeout"`
	// ConnectTimeout bounds DNS resolution plus TCP connect for one upstream
	// attempt, so a vanished host fails over quickly. Default 5s.
	ConnectTimeout string            `json:"connect_timeout,omitempty"`
	Providers      []Provider        `json:"providers"`
	Models         map[string]*Route `json:"models,omitempty"`
	Keys           []KeySpec         `json:"keys,omitempty"`
	Pricing        map[string]Price  `json:"pricing,omitempty"`
	Cache          *CacheSpec        `json:"cache,omitempty"`
	Breaker        *BreakerSpec      `json:"breaker,omitempty"`
	Retry          *RetrySpec        `json:"retry,omitempty"`
	Redis          *RedisSpec        `json:"redis,omitempty"`
	timeout        time.Duration
	connectTimeout time.Duration
	providers      map[string]*Provider
	revision       string
}

func ReadConfig(reader io.Reader) (Config, error) {
	const maxConfig = 64 << 10
	raw, err := io.ReadAll(io.LimitReader(reader, maxConfig+1))
	if err != nil {
		return Config{}, err
	}
	if len(raw) > maxConfig {
		return Config{}, errors.New("configuration exceeds 64 KiB")
	}
	var config Config
	decoder := json.NewDecoder(strings.NewReader(string(raw)))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&config); err != nil {
		return Config{}, err
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return Config{}, errors.New("configuration must contain one JSON object")
	}
	sum := sha256.Sum256(raw)
	config.revision = hex.EncodeToString(sum[:8])
	return config, nil
}

func (c Config) resolve() (Config, error) {
	var err error
	c.timeout, err = parseTimeout(c.RequestTimeout, 2*time.Minute)
	if err != nil {
		return Config{}, fmt.Errorf("request timeout: %w", err)
	}
	c.connectTimeout = 5 * time.Second
	if c.ConnectTimeout != "" {
		if c.connectTimeout, err = parseTimeout(c.ConnectTimeout, 30*time.Second); err != nil {
			return Config{}, fmt.Errorf("connect timeout: %w", err)
		}
	}
	if len(c.Providers) < 1 || len(c.Providers) > 8 {
		return Config{}, errors.New("configure one to eight providers")
	}
	c.Providers = append([]Provider(nil), c.Providers...)
	c.providers = make(map[string]*Provider)
	for i := range c.Providers {
		p := &c.Providers[i]
		if !identifier.MatchString(p.Name) || c.providers[p.Name] != nil {
			return Config{}, errors.New("each provider needs a distinct valid name")
		}
		c.providers[p.Name] = p
		u, err := url.Parse(p.BaseURL)
		if err != nil || u.Hostname() == "" || u.User != nil || u.ForceQuery || u.RawQuery != "" ||
			u.Fragment != "" || (u.Scheme != "http" && u.Scheme != "https") {
			return Config{}, fmt.Errorf("provider %s needs an HTTP(S) base URL without credentials, query or fragment", p.Name)
		}
		p.endpoint = strings.TrimRight(u.String(), "/") + "/chat/completions"
		p.timeout, err = parseTimeout(p.Timeout, c.timeout)
		if err != nil {
			return Config{}, fmt.Errorf("provider %s: %w", p.Name, err)
		}
		if p.TokenEnv != "" {
			p.token, err = readToken(p.TokenEnv)
			if err != nil {
				return Config{}, err
			}
		}
		p.caps = Capabilities{Stream: true, JSONSchema: true, Tools: true, StreamUsage: true}
		if p.Capabilities != nil {
			p.caps = *p.Capabilities
		}
	}
	if err := c.resolveRoutes(); err != nil {
		return Config{}, err
	}
	if err := c.resolveKeys(); err != nil {
		return Config{}, err
	}
	return c, c.resolvePolicies()
}

func (c *Config) resolveRoutes() error {
	if c.Alias != "" {
		if len(c.Models) != 0 {
			return errors.New("use either the legacy alias or models, not both")
		}
		if !identifier.MatchString(c.Alias) || len(c.Providers) > 4 {
			return errors.New("configure a valid alias and one to four providers")
		}
		route := &Route{}
		for _, p := range c.Providers {
			route.Chain = append(route.Chain, Target{Provider: p.Name, Model: p.Model})
		}
		c.Models = map[string]*Route{c.Alias: route}
	}
	if len(c.Models) == 0 {
		return errors.New("configure at least one model alias")
	}
	for alias, route := range c.Models {
		if !identifier.MatchString(alias) || route == nil || len(route.Chain) == 0 || len(route.Chain) > 4 {
			return fmt.Errorf("model %q needs a valid name and a chain of one to four targets", alias)
		}
		seen := map[string]bool{}
		for i := range route.Chain {
			target := &route.Chain[i]
			target.provider = c.providers[target.Provider]
			if target.provider == nil || strings.TrimSpace(target.Model) == "" || seen[target.Provider] {
				return fmt.Errorf("model %q: each target needs a known, distinct provider and a model", alias)
			}
			seen[target.Provider] = true
		}
		encoded, _ := json.Marshal(route.Chain)
		sum := sha256.Sum256(append([]byte(alias+"\x00"), encoded...))
		route.revision = hex.EncodeToString(sum[:8])
	}
	return nil
}

func (c *Config) resolveKeys() error {
	if len(c.Keys) == 0 {
		if c.KeyEnv == "" {
			return errors.New("configure keys or the legacy key_env")
		}
		c.Keys = []KeySpec{{KeyEnv: c.KeyEnv, Tenant: "default"}}
	} else if c.KeyEnv != "" {
		return errors.New("use either keys or the legacy key_env, not both")
	}
	c.Keys = append([]KeySpec(nil), c.Keys...)
	seen := map[string]bool{}
	for i := range c.Keys {
		k := &c.Keys[i]
		var err error
		if k.key, err = readToken(k.KeyEnv); err != nil {
			return err
		}
		if seen[k.key] || !identifier.MatchString(k.Tenant) || k.RPM < 0 || k.TPM < 0 {
			return errors.New("each key needs a distinct secret, a valid tenant and non-negative limits")
		}
		seen[k.key] = true
		k.allowed = map[string]bool{}
		for _, alias := range k.AllowedModels {
			if c.Models[alias] == nil {
				return fmt.Errorf("key for tenant %s allows unknown model %q", k.Tenant, alias)
			}
			k.allowed[alias] = true
		}
		if len(k.AllowedModels) == 0 {
			for alias := range c.Models {
				k.allowed[alias] = true
			}
		}
	}
	return nil
}

func (c *Config) resolvePolicies() error {
	for name, price := range c.Pricing {
		provider, model, ok := strings.Cut(name, "/")
		if !ok || c.providers[provider] == nil || model == "" || price.InputPerMTok < 0 || price.OutputPerMTok < 0 || price.Source == "" {
			return fmt.Errorf("pricing %q needs provider/model, non-negative prices and a source", name)
		}
	}
	if c.Cache != nil {
		var err error
		if c.Cache.ttl, err = parseTimeout(c.Cache.TTL, 24*time.Hour); err != nil {
			return fmt.Errorf("cache ttl: %w", err)
		}
		c.Cache.models = map[string]bool{}
		for _, alias := range c.Cache.Models {
			if c.Models[alias] == nil {
				return fmt.Errorf("cache allows unknown model %q", alias)
			}
			c.Cache.models[alias] = true
		}
		if c.Cache.Enabled && c.Redis == nil {
			return errors.New("the response cache needs redis")
		}
	}
	if c.Breaker == nil {
		c.Breaker = &BreakerSpec{Failures: 5, OpenFor: "10s"}
	}
	var err error
	if c.Breaker.openFor, err = parseTimeout(c.Breaker.OpenFor, 10*time.Minute); err != nil || c.Breaker.Failures < 1 {
		return errors.New("breaker needs failures >= 1 and a positive open_for")
	}
	if c.Retry == nil {
		c.Retry = &RetrySpec{AttemptsPerProvider: 1, Backoff: "50ms", MaxBackoff: "500ms"}
	}
	if c.Retry.AttemptsPerProvider < 1 || c.Retry.AttemptsPerProvider > 3 {
		return errors.New("retry attempts_per_provider must be between 1 and 3")
	}
	if c.Retry.MaxAttempts == 0 {
		c.Retry.MaxAttempts = 6
	}
	if c.Retry.backoff, err = parseTimeout(c.Retry.Backoff, 5*time.Second); err != nil {
		return fmt.Errorf("retry backoff: %w", err)
	}
	if c.Retry.maxBackoff, err = parseTimeout(c.Retry.MaxBackoff, 10*time.Second); err != nil {
		return fmt.Errorf("retry max_backoff: %w", err)
	}
	if c.Redis != nil {
		addr := os.Getenv(c.Redis.AddrEnv)
		if addr == "" {
			return fmt.Errorf("set the redis address in %s", c.Redis.AddrEnv)
		}
		c.Redis.addr = addr
		if c.Redis.OnError == "" {
			c.Redis.OnError = "deny"
		}
		if c.Redis.OnError != "deny" && c.Redis.OnError != "allow" {
			return errors.New(`redis on_error must be "deny" or "allow"`)
		}
		if c.Redis.KeyPrefix == "" {
			c.Redis.KeyPrefix = "rahro:gw:"
		}
	}
	return nil
}

func (c Config) aliases() []string {
	names := make([]string, 0, len(c.Models))
	for alias := range c.Models {
		names = append(names, alias)
	}
	sort.Strings(names)
	return names
}

func parseTimeout(value string, maximum time.Duration) (time.Duration, error) {
	timeout, err := time.ParseDuration(value)
	if err != nil || timeout <= 0 || timeout > maximum {
		return 0, fmt.Errorf("timeout must be positive and at most %s", maximum)
	}
	return timeout, nil
}

func readToken(name string) (string, error) {
	token := os.Getenv(name)
	if token == "" || strings.IndexFunc(token, func(r rune) bool { return r < 33 || r > 126 }) >= 0 {
		return "", fmt.Errorf("set a valid bearer token in %s", name)
	}
	return token, nil
}
