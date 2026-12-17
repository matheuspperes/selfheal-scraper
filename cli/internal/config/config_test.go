package config_test

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/selfheal/cli/internal/config"
	"github.com/spf13/pflag"
)

func flagSet(args ...string) *pflag.FlagSet {
	fs := pflag.NewFlagSet("t", pflag.ContinueOnError)
	fs.String("api-url", "", "")
	fs.String("api-key", "", "")
	fs.String("demo-url", "", "")
	fs.Duration("timeout", 0, "")
	_ = fs.Parse(args)
	return fs
}

func writeCfg(t *testing.T, body string, mode os.FileMode) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(p, []byte(body), mode); err != nil {
		t.Fatal(err)
	}
	return p
}

func clearEnv(t *testing.T) {
	t.Helper()
	for _, k := range []string{config.EnvAPIURL, config.EnvAPIKey, config.EnvDemoURL, config.EnvTimeout} {
		t.Setenv(k, "")
	}
}

func TestPrecedenceFlagsOverEnvOverFile(t *testing.T) {
	clearEnv(t)
	file := writeCfg(t, "api_url: http://file:1\napi_key: key-from-file-0000\ndemo_url: http://demo-file:2\n", 0o600)
	t.Setenv(config.EnvAPIURL, "http://env:3")
	t.Setenv(config.EnvAPIKey, "key-from-env-00000")

	cfg, err := config.Load(flagSet("--api-url", "http://flag:4"), config.Options{ConfigFile: file})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.APIURL != "http://flag:4" || cfg.APIKey != "key-from-env-00000" || cfg.DemoURL != "http://demo-file:2" {
		t.Fatalf("precedência errada: %+v", cfg)
	}
	want := map[string]config.Source{"api_url": config.SourceFlag, "api_key": config.SourceEnv, "demo_url": config.SourceFile, "timeout": config.SourceDefault}
	for k, v := range want {
		if cfg.Sources[k] != v {
			t.Errorf("origem de %s = %s, esperado %s", k, cfg.Sources[k], v)
		}
	}
	if cfg.Timeout != config.DefaultTimeout {
		t.Errorf("timeout = %v", cfg.Timeout)
	}
}

func TestDefaultsAndMissingFileIsFine(t *testing.T) {
	clearEnv(t)
	home := t.TempDir()
	cfg, err := config.Load(nil, config.Options{HomeDir: func() (string, error) { return home, nil }, Getenv: func(string) string { return "" }})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DemoURL != config.DefaultDemoURL || cfg.File != "" || cfg.APIURL != "" {
		t.Fatalf("%+v", cfg)
	}
	if !errors.Is(cfg.RequireAPI(), config.ErrMissingAPIURL) {
		t.Fatalf("RequireAPI = %v", cfg.RequireAPI())
	}
	cfg.APIURL = "http://x"
	if !errors.Is(cfg.RequireAPI(), config.ErrMissingAPIKey) {
		t.Fatalf("RequireAPI = %v", cfg.RequireAPI())
	}
}

func TestExplicitMissingFileIsAnError(t *testing.T) {
	clearEnv(t)
	if _, err := config.Load(nil, config.Options{ConfigFile: filepath.Join(t.TempDir(), "nao-existe.yaml")}); err == nil {
		t.Fatal("--config apontando para arquivo inexistente deve falhar")
	}
}

func TestDefaultPathHonorsXDGAndHome(t *testing.T) {
	got, err := config.DefaultPath(config.Options{Getenv: func(k string) string {
		if k == "XDG_CONFIG_HOME" {
			return "/xdg"
		}
		return ""
	}})
	if err != nil || filepath.ToSlash(got) != "/xdg/selfheal/config.yaml" {
		t.Fatalf("%q %v", got, err)
	}
	got, err = config.DefaultPath(config.Options{Getenv: func(string) string { return "" }, HomeDir: func() (string, error) { return "/home/u", nil }})
	if err != nil || filepath.ToSlash(got) != "/home/u/.config/selfheal/config.yaml" {
		t.Fatalf("%q %v", got, err)
	}
}

func TestInvalidValues(t *testing.T) {
	tests := []struct {
		name string
		env  map[string]string
		want string
	}{
		{"url sem esquema", map[string]string{config.EnvAPIURL: "localhost:9"}, "URL inválida"},
		{"timeout inválido", map[string]string{config.EnvTimeout: "abc"}, "timeout"},
		{"timeout negativo", map[string]string{config.EnvTimeout: "-5s"}, "timeout"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			clearEnv(t)
			for k, v := range tt.env {
				t.Setenv(k, v)
			}
			_, err := config.Load(nil, config.Options{HomeDir: func() (string, error) { return t.TempDir(), nil }, Getenv: func(string) string { return "" }})
			if err == nil || !strings.Contains(err.Error(), tt.want) {
				t.Fatalf("erro = %v, esperado conter %q", err, tt.want)
			}
		})
	}
}

func TestTimeoutFromEnv(t *testing.T) {
	clearEnv(t)
	t.Setenv(config.EnvTimeout, "45s")
	cfg, err := config.Load(nil, config.Options{HomeDir: func() (string, error) { return t.TempDir(), nil }, Getenv: func(string) string { return "" }})
	if err != nil || cfg.Timeout != 45*time.Second {
		t.Fatalf("%v %v", cfg.Timeout, err)
	}
}

func TestMaskAndRedactNeverRevealTheKey(t *testing.T) {
	for key, want := range map[string]string{"": "(não definida)", "curta": "********", "chave-bem-longa-9999": "********99"} {
		if got := config.MaskKey(key); got != want {
			t.Errorf("MaskKey(%q) = %q, esperado %q", key, got, want)
		}
	}
	cfg := config.Config{APIKey: "chave-bem-longa-9999", APIURL: "http://x"}
	if strings.Contains(cfg.Redacted()["api_key"], "chave-bem") {
		t.Fatal("Redacted vazou a chave")
	}
	if got := config.Redact("falhou com chave-bem-longa-9999 no header", cfg.APIKey); strings.Contains(got, "chave-bem") {
		t.Fatalf("Redact vazou: %s", got)
	}
	if config.Redact("texto", "") != "texto" {
		t.Fatal("Redact com chave vazia não deve alterar o texto")
	}
}

func TestWarnsWhenFileWithKeyIsWorldReadable(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("permissões POSIX")
	}
	clearEnv(t)
	loose := writeCfg(t, "api_url: http://x:1\napi_key: key-from-file-0000\n", 0o644)
	cfg, err := config.Load(nil, config.Options{ConfigFile: loose})
	if err != nil || len(cfg.Warnings) != 1 || !strings.Contains(cfg.Warnings[0], "chmod 600") {
		t.Fatalf("warnings = %v err=%v", cfg.Warnings, err)
	}
	strict := writeCfg(t, "api_url: http://x:1\napi_key: key-from-file-0000\n", 0o600)
	cfg, _ = config.Load(nil, config.Options{ConfigFile: strict})
	if len(cfg.Warnings) != 0 {
		t.Fatalf("arquivo 600 não deveria gerar aviso: %v", cfg.Warnings)
	}
}
