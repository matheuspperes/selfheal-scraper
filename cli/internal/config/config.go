// Package config resolves configuration with this precedence: flags > environment variables > YAML file.
//
// The API key is never printed: use Config.Redacted/MaskKey and Redact for any output.
package config

import (
	"errors"
	"fmt"
	"io/fs"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/spf13/pflag"
	"github.com/spf13/viper"
)

// Environment variable names.
const (
	EnvAPIURL  = "SELFHEAL_API_URL"
	EnvAPIKey  = "SELFHEAL_API_KEY" //nolint:gosec // environment variable name, not a credential
	EnvDemoURL = "SELFHEAL_DEMO_URL"
	EnvTimeout = "SELFHEAL_TIMEOUT"
)

// Default values.
const (
	DefaultDemoURL = "http://localhost:8080"
	DefaultTimeout = 15 * time.Second
)

// Domain errors (use errors.Is).
var (
	ErrMissingAPIURL = errors.New("API não configurada: informe --api-url, SELFHEAL_API_URL ou api_url no arquivo de configuração")
	ErrMissingAPIKey = errors.New("chave de API ausente: informe --api-key, SELFHEAL_API_KEY ou api_key no arquivo de configuração")
	ErrInvalidURL    = errors.New("URL inválida")
)

// Source says where each value came from.
type Source string

// Possible origins of a value.
const (
	SourceFlag    Source = "flag"
	SourceEnv     Source = "env"
	SourceFile    Source = "file"
	SourceDefault Source = "default"
	SourceUnset   Source = "unset"
)

// keys: key name (env/file) -> flag name.
var keys = []struct{ key, flag string }{
	{"api_url", "api-url"},
	{"api_key", "api-key"},
	{"demo_url", "demo-url"},
	{"timeout", "timeout"},
}

// Config is the resolved configuration.
type Config struct {
	APIURL   string
	APIKey   string
	DemoURL  string
	Timeout  time.Duration
	Sources  map[string]Source
	File     string   // file actually read ("" if it does not exist)
	Warnings []string // e.g.: file with a key readable by other users
}

// Options controls resolution (useful in tests).
type Options struct {
	ConfigFile string                      // --config; empty = <config dir>/selfheal/config.yaml
	Getenv     func(string) string         // defaults to os.Getenv
	HomeDir    func() (string, error)      // defaults to os.UserHomeDir
	LookupEnv  func(string) (string, bool) // defaults to os.LookupEnv
}

// DefaultPath returns ~/.config/selfheal/config.yaml (honoring XDG_CONFIG_HOME).
func DefaultPath(opts Options) (string, error) {
	getenv := opts.Getenv
	if getenv == nil {
		getenv = os.Getenv
	}
	if base := getenv("XDG_CONFIG_HOME"); base != "" {
		return filepath.Join(base, "selfheal", "config.yaml"), nil
	}
	home := opts.HomeDir
	if home == nil {
		home = os.UserHomeDir
	}
	dir, err := home()
	if err != nil {
		return "", fmt.Errorf("não foi possível localizar o diretório do usuário: %w", err)
	}
	return filepath.Join(dir, ".config", "selfheal", "config.yaml"), nil
}

// Load resolves the configuration. `flags` may be nil (no flags registered).
func Load(flags *pflag.FlagSet, opts Options) (Config, error) {
	lookup := opts.LookupEnv
	if lookup == nil {
		lookup = os.LookupEnv
	}
	v := viper.New()
	v.SetDefault("demo_url", DefaultDemoURL)
	v.SetDefault("timeout", DefaultTimeout)
	v.SetEnvPrefix("SELFHEAL")
	v.AutomaticEnv()
	if flags != nil {
		for _, k := range keys {
			if f := flags.Lookup(k.flag); f != nil {
				if err := v.BindPFlag(k.key, f); err != nil {
					return Config{}, fmt.Errorf("flag %s: %w", k.flag, err)
				}
			}
		}
	}

	path := opts.ConfigFile
	explicit := path != ""
	if !explicit {
		p, err := DefaultPath(opts)
		if err != nil {
			return Config{}, err
		}
		path = p
	}
	cfg := Config{Sources: map[string]Source{}}
	v.SetConfigFile(path)
	if err := v.ReadInConfig(); err != nil {
		if !errors.Is(err, fs.ErrNotExist) || explicit {
			return Config{}, fmt.Errorf("lendo %s: %w", path, err)
		}
	} else {
		cfg.File = path
		if w := permissionWarning(path, v.InConfig("api_key")); w != "" {
			cfg.Warnings = append(cfg.Warnings, w)
		}
	}

	for _, k := range keys {
		cfg.Sources[k.key] = sourceOf(k.key, k.flag, flags, lookup, v)
	}
	cfg.APIURL = strings.TrimRight(strings.TrimSpace(v.GetString("api_url")), "/")
	cfg.APIKey = strings.TrimSpace(v.GetString("api_key"))
	cfg.DemoURL = strings.TrimRight(strings.TrimSpace(v.GetString("demo_url")), "/")
	timeout, err := parseTimeout(v)
	if err != nil {
		return Config{}, err
	}
	cfg.Timeout = timeout
	for name, raw := range map[string]string{"api_url": cfg.APIURL, "demo_url": cfg.DemoURL} {
		if raw == "" {
			continue
		}
		if err := validateURL(raw); err != nil {
			return Config{}, fmt.Errorf("%s: %w", name, err)
		}
	}
	return cfg, nil
}

func parseTimeout(v *viper.Viper) (time.Duration, error) {
	raw := v.Get("timeout")
	switch t := raw.(type) {
	case time.Duration:
		return positive(t)
	case string:
		d, err := time.ParseDuration(t)
		if err != nil {
			return 0, fmt.Errorf("timeout inválido %q (use, por exemplo, 15s): %w", t, err)
		}
		return positive(d)
	case int, int64, float64: // seconds, as written in a simple YAML
		return positive(time.Duration(v.GetFloat64("timeout") * float64(time.Second)))
	default:
		return DefaultTimeout, nil
	}
}

func positive(d time.Duration) (time.Duration, error) {
	if d <= 0 {
		return 0, errors.New("timeout deve ser positivo")
	}
	return d, nil
}

func validateURL(raw string) error {
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return fmt.Errorf("%w: %q (esperado http(s)://host[:porta])", ErrInvalidURL, raw)
	}
	return nil
}

func sourceOf(key, flag string, flags *pflag.FlagSet, lookup func(string) (string, bool), v *viper.Viper) Source {
	if flags != nil {
		if f := flags.Lookup(flag); f != nil && f.Changed {
			return SourceFlag
		}
	}
	if val, ok := lookup("SELFHEAL_" + strings.ToUpper(key)); ok && val != "" {
		return SourceEnv
	}
	if v.InConfig(key) {
		return SourceFile
	}
	if key == "demo_url" || key == "timeout" {
		return SourceDefault
	}
	return SourceUnset
}

func permissionWarning(path string, hasKey bool) string {
	if !hasKey || runtime.GOOS == "windows" {
		return ""
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm()&0o077 == 0 {
		return ""
	}
	return fmt.Sprintf("%s contém a chave de API e é legível por outros usuários; rode: chmod 600 %s", path, path)
}

// RequireAPI validates what the commands that talk to the API need.
func (c Config) RequireAPI() error {
	if c.APIURL == "" {
		return ErrMissingAPIURL
	}
	if c.APIKey == "" {
		return ErrMissingAPIKey
	}
	return nil
}

// MaskKey never reveals the key: at most the last 2 characters of long keys.
func MaskKey(key string) string {
	switch {
	case key == "":
		return "(não definida)"
	case len(key) < 12:
		return "********"
	default:
		return "********" + key[len(key)-2:]
	}
}

// Redacted returns the configuration ready to print (key masked).
func (c Config) Redacted() map[string]string {
	return map[string]string{
		"api_url":  orUnset(c.APIURL),
		"api_key":  MaskKey(c.APIKey),
		"demo_url": orUnset(c.DemoURL),
		"timeout":  c.Timeout.String(),
	}
}

func orUnset(s string) string {
	if s == "" {
		return "(não definida)"
	}
	return s
}

// Redact removes the key from any text (error messages, logs).
func Redact(text, key string) string {
	if key == "" {
		return text
	}
	return strings.ReplaceAll(text, key, "********")
}
