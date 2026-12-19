package gateway

import (
	"strings"
	"testing"
)

func TestConfigValidation(t *testing.T) {
	t.Setenv("AITEST_KEY", "local-test-key")
	const base = `{
		"alias":"support-default","request_timeout":"3s","key_env":"AITEST_KEY",
		"providers":[{"name":"mock","base_url":"http://127.0.0.1:8081/v1/","model":"m","timeout":"2s"}]
	}`
	for _, tc := range []struct {
		name, input string
		valid       bool
	}{
		{"valid", base, true},
		{"trailing", base + "null", false},
		{"unknown-field", strings.Replace(base, `"alias":`, `"aliass":`, 1), false},
		{"missing-key", strings.Replace(base, "AITEST_KEY", "AITEST_MISSING", 1), false},
		{"invalid-url", strings.Replace(base, "http://", "ftp://", 1), false},
		{"url-credentials", strings.Replace(base, "127.0.0.1", "test:secret@127.0.0.1", 1), false},
		{"provider-exceeds-deadline", strings.Replace(base, `"2s"`, `"4s"`, 1), false},
		{"too-large", base + strings.Repeat(" ", 64<<10), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			config, err := ReadConfig(strings.NewReader(tc.input))
			if err == nil {
				config, err = config.resolve()
			}
			if (err == nil) != tc.valid {
				t.Fatalf("unexpected result valid=%t error=%v", tc.valid, err)
			}
			if tc.valid && config.Providers[0].endpoint != "http://127.0.0.1:8081/v1/chat/completions" {
				t.Fatalf("unexpected provider endpoint %s", config.Providers[0].endpoint)
			}
		})
	}
}
