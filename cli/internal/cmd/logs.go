package cmd

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/selfheal/cli/internal/api"
	"github.com/selfheal/cli/internal/tui"
	"github.com/selfheal/contracts"
	"github.com/spf13/cobra"
)

func newLogsCmd(d *Deps) *cobra.Command {
	var follow, asJSON bool
	cmd := &cobra.Command{
		Use:   "logs <job_id>",
		Short: "Lista os eventos de um job (--follow acompanha até o fim)",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			s, err := d.newSession(cmd)
			if err != nil {
				return err
			}
			return d.streamEvents(cmd.Context(), s, args[0], follow, asJSON)
		},
	}
	cmd.Flags().BoolVarP(&follow, "follow", "f", false, "acompanha novos eventos até o job terminar")
	cmd.Flags().BoolVar(&asJSON, "json", false, "um evento JSON por linha (NDJSON)")
	return cmd
}

// streamEvents prints the events; with follow, it repeats with backoff until the job is terminal and no events remain.
func (d *Deps) streamEvents(ctx context.Context, s *session, id string, follow, asJSON bool) error {
	enc := json.NewEncoder(d.Out)
	after, interval := "", d.PollInterval
	for {
		n, next, err := d.drain(ctx, s, id, after, func(e contracts.JobEvent) error {
			if asJSON {
				return enc.Encode(e)
			}
			_, err := fmt.Fprintln(d.Out, tui.FormatEvent(e, s.theme))
			return err
		})
		if err != nil {
			return err
		}
		after = next
		if !follow {
			return nil
		}
		job, err := s.client.GetJob(ctx, id)
		if err != nil {
			return fmt.Errorf("consultando job: %w", err)
		}
		if job.Status.IsTerminal() && n == 0 {
			if job.Status == contracts.StatusFailed {
				return &ExitCodeError{Code: ExitJobFail, Err: fmt.Errorf("o job %s terminou FAILED", id)}
			}
			return nil
		}
		if n > 0 {
			interval = d.PollInterval
		} else {
			interval = nextInterval(interval, d.PollInterval)
		}
		if err := d.Sleep(ctx, interval); err != nil {
			return err
		}
	}
}

// drain reads all pages starting at `after`, emits each event, and returns how many arrived and the new cursor.
func (d *Deps) drain(ctx context.Context, s *session, id, after string, emit func(contracts.JobEvent) error) (count int, cursor string, err error) {
	const page = 100
	cursor = after
	for {
		res, listErr := s.client.ListEvents(ctx, id, cursor, page)
		if listErr != nil {
			if errNotFound(listErr) {
				return count, cursor, fmt.Errorf("job %s não encontrado", id)
			}
			return count, cursor, listErr
		}
		for _, e := range res.Events {
			if emitErr := emit(e); emitErr != nil {
				return count, cursor, emitErr
			}
		}
		count += len(res.Events)
		if res.NextAfter != "" {
			cursor = res.NextAfter
		}
		if len(res.Events) < page {
			return count, cursor, nil
		}
	}
}

func errNotFound(err error) bool { return errors.Is(err, api.ErrNotFound) }
