package cmd

import (
	"errors"
	"fmt"

	"github.com/selfheal/cli/internal/api"
	"github.com/spf13/cobra"
)

func newStatusCmd(d *Deps) *cobra.Command {
	var asJSON bool
	cmd := &cobra.Command{
		Use:   "status <job_id>",
		Short: "Mostra o estado de um job (GET /jobs/{id})",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			s, err := d.newSession(cmd)
			if err != nil {
				return err
			}
			job, err := s.client.GetJob(cmd.Context(), args[0])
			if err != nil {
				if errors.Is(err, api.ErrNotFound) {
					return fmt.Errorf("job %s não encontrado", args[0])
				}
				return err
			}
			if asJSON {
				return writeJSON(d.Out, job)
			}
			renderJob(d.Out, job, s.theme)
			return nil
		},
	}
	cmd.Flags().BoolVar(&asJSON, "json", false, "saída em JSON")
	return cmd
}
