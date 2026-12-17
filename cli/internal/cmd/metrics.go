package cmd

import (
	"fmt"

	"github.com/selfheal/cli/internal/tui"
	"github.com/spf13/cobra"
)

func newMetricsCmd(d *Deps) *cobra.Command {
	var asJSON bool
	cmd := &cobra.Command{
		Use:   "metrics",
		Short: "Mostra as métricas do pipeline (GET /metrics/summary)",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			s, err := d.newSession(cmd)
			if err != nil {
				return err
			}
			m, err := s.client.Metrics(cmd.Context())
			if err != nil {
				return fmt.Errorf("consultando métricas: %w", err)
			}
			switch {
			case asJSON:
				return writeJSON(d.Out, m)
			case s.tty:
				fmt.Fprintln(d.Out, tui.RenderMetrics(m, s.theme, 0))
			default:
				fmt.Fprintln(d.Out, tui.RenderMetricsPlain(m))
			}
			return nil
		},
	}
	cmd.Flags().BoolVar(&asJSON, "json", false, "saída em JSON (a mesma da API)")
	return cmd
}
