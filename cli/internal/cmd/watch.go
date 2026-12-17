package cmd

import (
	"fmt"

	"github.com/selfheal/cli/internal/tui"
	"github.com/selfheal/contracts"
	"github.com/spf13/cobra"
)

func newWatchCmd(d *Deps) *cobra.Command {
	return &cobra.Command{
		Use:   "watch [job_id]",
		Short: "Acompanha ao vivo: timeline do job (com job_id) ou painel de métricas (sem)",
		Long: `Com job_id: timeline de eventos ao vivo, barra de progresso e painel "seletor antigo → novo / tokens economizados".
Sem job_id: painel de métricas atualizado por polling.
Sem TTY (CI, pipe): cai para saída plana (equivale a "logs --follow" / "metrics").`,
		Args: cobra.MaximumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			s, err := d.newSession(cmd)
			if err != nil {
				return err
			}
			if len(args) == 0 {
				return d.watchMetrics(cmd, s)
			}
			if !s.tty {
				return d.streamEvents(cmd.Context(), s, args[0], true, false)
			}
			model := tui.NewWatch(s.client, args[0], s.theme, tui.DefaultWatchOptions())
			if err := d.RunTUI(model, d.In, d.Out); err != nil {
				return fmt.Errorf("interface interativa: %w", err)
			}
			if err := model.Err(); err != nil {
				return err
			}
			if job := model.Job(); job != nil && job.Status == contracts.StatusFailed {
				return &ExitCodeError{Code: ExitJobFail, Err: fmt.Errorf("o job %s terminou FAILED", job.JobID)}
			}
			return nil
		},
	}
}

func (d *Deps) watchMetrics(cmd *cobra.Command, s *session) error {
	if !s.tty {
		m, err := s.client.Metrics(cmd.Context())
		if err != nil {
			return fmt.Errorf("consultando métricas: %w", err)
		}
		fmt.Fprintln(d.Out, tui.RenderMetricsPlain(m))
		return nil
	}
	if err := d.RunTUI(tui.NewDashboard(s.client, s.theme, 0), d.In, d.Out); err != nil {
		return fmt.Errorf("interface interativa: %w", err)
	}
	return nil
}
