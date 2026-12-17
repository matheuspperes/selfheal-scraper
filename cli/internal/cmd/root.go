// Package cmd defines the selfheal Cobra command tree. All I/O goes through Deps, so the commands are
// testable with httptest.Server (or fakes) without touching the terminal, the real network, or user files.
package cmd

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"syscall"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/selfheal/cli/internal/api"
	"github.com/selfheal/cli/internal/config"
	"github.com/selfheal/cli/internal/demo"
	"github.com/selfheal/cli/internal/tui"
	"github.com/spf13/cobra"
)

// Exit codes.
const (
	ExitOK      = 0
	ExitError   = 1 // generic failure (network, API, etc.)
	ExitUsage   = 2 // invalid flags/arguments/configuration
	ExitJobFail = 3 // the job ended FAILED
	ExitTimeout = 4 // --wait timed out
)

// ExitCodeError carries the desired exit code.
type ExitCodeError struct {
	Code int
	Err  error
}

func (e *ExitCodeError) Error() string { return e.Err.Error() }
func (e *ExitCodeError) Unwrap() error { return e.Err }

func usageErr(err error) error { return &ExitCodeError{Code: ExitUsage, Err: err} }

// ErrWaitTimeout indicates the job did not reach a terminal state within --wait-timeout.
var ErrWaitTimeout = errors.New("tempo esgotado esperando o job terminar")

// LayoutSwitcher is what `demo switch-layout` needs from the demo-target.
type LayoutSwitcher interface {
	SwitchLayout(ctx context.Context, version string) (string, error)
}

// Deps groups the external dependencies of the commands.
type Deps struct {
	In     io.Reader
	Out    io.Writer
	Err    io.Writer
	Getenv func(string) string

	ConfigOptions config.Options
	NewAPI        func(cfg config.Config) (api.API, error)
	NewDemo       func(cfg config.Config) LayoutSwitcher
	IsTTY         func(io.Writer) bool
	RunTUI        func(model tea.Model, in io.Reader, out io.Writer) error
	Sleep         func(ctx context.Context, d time.Duration) error
	PollInterval  time.Duration // base interval for --wait/--follow (backoff up to 4×)

	secret string // resolved API key: used to redact error messages
}

// DefaultDeps wires everything to the real world.
func DefaultDeps(in io.Reader, out, errw io.Writer) *Deps {
	return &Deps{
		In: in, Out: out, Err: errw, Getenv: os.Getenv,
		NewAPI: func(cfg config.Config) (api.API, error) {
			return api.New(cfg.APIURL, cfg.APIKey, api.WithTimeout(cfg.Timeout), api.WithUserAgent("selfheal-cli"))
		},
		NewDemo: func(cfg config.Config) LayoutSwitcher { return demo.New(cfg.DemoURL, cfg.Timeout) },
		IsTTY:   tui.IsTerminal,
		RunTUI: func(model tea.Model, in io.Reader, out io.Writer) error {
			_, err := tea.NewProgram(model, tea.WithInput(in), tea.WithOutput(out)).Run()
			return err
		},
		Sleep:        sleepCtx,
		PollInterval: 500 * time.Millisecond,
	}
}

func sleepCtx(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

// Execute runs the CLI and returns the exit code (main calls os.Exit with it).
func Execute(args []string, in io.Reader, out, errw io.Writer) int {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	return ExecuteWith(ctx, DefaultDeps(in, out, errw), args)
}

// ExecuteWith is Execute with injected dependencies (tests).
func ExecuteWith(ctx context.Context, d *Deps, args []string) int {
	root := NewRoot(d)
	root.SetArgs(args)
	root.SetOut(d.Out)
	root.SetErr(d.Err)
	if err := root.ExecuteContext(ctx); err != nil {
		fmt.Fprintln(d.Err, "erro:", config.Redact(err.Error(), d.secret))
		var exit *ExitCodeError
		if errors.As(err, &exit) {
			return exit.Code
		}
		return ExitError
	}
	return ExitOK
}

// NewRoot builds the root command.
func NewRoot(d *Deps) *cobra.Command {
	root := &cobra.Command{
		Use:           "selfheal",
		Short:         "CLI do selfheal: scraping auto-reparável",
		Long:          "Cria e acompanha jobs de extração, mostra o healing de seletores ao vivo e as métricas do pipeline.",
		SilenceUsage:  true,
		SilenceErrors: true,
	}
	pf := root.PersistentFlags()
	pf.String("api-url", "", "URL da API ("+config.EnvAPIURL+")")
	pf.String("api-key", "", "chave da API ("+config.EnvAPIKey+"); prefira variável de ambiente ou arquivo")
	pf.String("demo-url", "", "URL do demo-target ("+config.EnvDemoURL+"; padrão "+config.DefaultDemoURL+")")
	pf.Duration("timeout", 0, "timeout por requisição HTTP ("+config.EnvTimeout+"; padrão "+config.DefaultTimeout.String()+")")
	pf.String("config", "", "arquivo de configuração (padrão ~/.config/selfheal/config.yaml)")
	root.SetFlagErrorFunc(func(_ *cobra.Command, err error) error { return usageErr(err) })

	root.AddCommand(
		newRunCmd(d), newStatusCmd(d), newLogsCmd(d), newMetricsCmd(d), newWatchCmd(d),
		newDemoCmd(d), newConfigCmd(d), newVersionCmd(d),
	)
	return root
}

// session gathers the resolved configuration and the API client for a command.
type session struct {
	cfg    config.Config
	client api.API
	theme  tui.Theme
	tty    bool
}

func (d *Deps) loadConfig(cmd *cobra.Command) (config.Config, error) {
	opts := d.ConfigOptions
	opts.ConfigFile, _ = cmd.Flags().GetString("config")
	cfg, err := config.Load(cmd.Root().PersistentFlags(), opts)
	if err != nil {
		return cfg, usageErr(err)
	}
	d.secret = cfg.APIKey
	for _, w := range cfg.Warnings {
		fmt.Fprintln(d.Err, "aviso:", w)
	}
	return cfg, nil
}

func (d *Deps) newSession(cmd *cobra.Command) (*session, error) {
	cfg, err := d.loadConfig(cmd)
	if err != nil {
		return nil, err
	}
	if err := cfg.RequireAPI(); err != nil {
		return nil, usageErr(err)
	}
	client, err := d.NewAPI(cfg)
	if err != nil {
		return nil, usageErr(err)
	}
	tty := d.IsTTY != nil && d.IsTTY(d.Out)
	theme := tui.ThemeFromEnv(d.Getenv)
	if !tty {
		theme = tui.NewTheme(true) // redirected output/CI: no ANSI
	}
	return &session{cfg: cfg, client: client, theme: theme, tty: tty}, nil
}

// nextInterval: 1.5× backoff capped at 4× the base interval.
func nextInterval(cur, base time.Duration) time.Duration {
	next := cur * 3 / 2
	if limit := base * 4; next > limit {
		return limit
	}
	return next
}
