package gateway

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"strings"
	"time"
)

type Provider struct {
	Name     string `json:"name"`
	BaseURL  string `json:"base_url"`
	Model    string `json:"model"`
	Timeout  string `json:"timeout"`
	TokenEnv string `json:"token_env,omitempty"`
	endpoint string
	timeout  time.Duration
	token    string
}

type Config struct {
	Alias          string     `json:"alias"`
	RequestTimeout string     `json:"request_timeout"`
	KeyEnv         string     `json:"key_env"`
	Providers      []Provider `json:"providers"`
	timeout        time.Duration
	key            string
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
	return config, nil
}

func (c Config) resolve() (Config, error) {
	if !identifier.MatchString(c.Alias) || len(c.Providers) < 1 || len(c.Providers) > 4 {
		return Config{}, errors.New("configure a valid alias and one to four providers")
	}
	var err error
	c.key, err = readToken(c.KeyEnv)
	if err != nil {
		return Config{}, err
	}
	c.timeout, err = parseTimeout(c.RequestTimeout, 2*time.Minute)
	if err != nil {
		return Config{}, fmt.Errorf("request timeout: %w", err)
	}
	c.Providers = append([]Provider(nil), c.Providers...)
	seen := make(map[string]bool)
	for i := range c.Providers {
		p := &c.Providers[i]
		if !identifier.MatchString(p.Name) || seen[p.Name] || strings.TrimSpace(p.Model) == "" {
			return Config{}, errors.New("each provider needs a distinct name and a model")
		}
		seen[p.Name] = true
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
	}
	return c, nil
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
