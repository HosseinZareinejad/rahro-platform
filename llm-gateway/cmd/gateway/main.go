package main

import (
	"log/slog"
	"os"

	"rahro.dev/llm-gateway/internal/gateway"
	"rahro.dev/llm-gateway/internal/httpapp"
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	file, err := os.Open(httpapp.Env("GATEWAY_CONFIG", "configs/local.json"))
	if err != nil {
		log.Error("open gateway config", "error", err)
		os.Exit(1)
	}
	config, err := gateway.ReadConfig(file)
	_ = file.Close()
	if err != nil {
		log.Error("read gateway config", "error", err)
		os.Exit(1)
	}
	handler, err := gateway.New(config, log)
	if err != nil {
		log.Error("validate gateway config", "error", err)
		os.Exit(1)
	}
	if err := httpapp.Serve(httpapp.Env("GATEWAY_ADDR", "127.0.0.1:8080"), handler, log); err != nil {
		log.Error("gateway stopped", "error", err)
		os.Exit(1)
	}
}
