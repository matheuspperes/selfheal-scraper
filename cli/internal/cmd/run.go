package cmd

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/selfheal/cli/internal/api"
	"github.com/selfheal/cli/internal/jobspec"
	"github.com/selfheal/contracts"
	"github.com/spf13/cobra"
)

func newRunCmd(d *Deps) *cobra.Command {
	var in jobspec.Input
	var wait, asJSON bool
	var waitTimeout time.Duration
	cmd := &cobra.Command{
		Use:   "run",
		Short: "Cria um job de extração (POST /jobs)",
		Example: `  selfheal run --url http://demo-target:8080/product/1 --page-type product_detail \
      --field title:string --field price:decimal --wait`,
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			req, err := jobspec.Build(in)
			if err != nil {
				return usageErr(err)
			}
			s, err := d.newSession(cmd)
			if err != nil {
				return err
			}
			job, replay, err := s.client.CreateJob(cmd.Context(), req)
			if err != nil {
				return fmt.Errorf("criando job: %w", err)
			}
			if replay {
				fmt.Fprintln(d.Err, "aviso: idempotency_key já conhecida; devolvendo o job existente")
			}
			if wait {
				ctx, cancel := context.WithTimeout(cmd.Context(), waitTimeout)
				defer cancel()
				final, err := d.waitTerminal(ctx, s.client, job.JobID)
				if err != nil {
					return err
				}
				job = final
			}
			if asJSON {
				if err := writeJSON(d.Out, job); err != nil {
					return err
				}
			} else if wait {
				renderJob(d.Out, job, s.theme)
			} else {
				fmt.Fprintf(d.Out, "job criado: %s (status %s)\nacompanhe: selfheal watch %s\n", job.JobID, job.Status, job.JobID)
			}
			if job.Status == contracts.StatusFailed {
				return &ExitCodeError{Code: ExitJobFail, Err: fmt.Errorf("o job %s terminou FAILED", job.JobID)}
			}
			return nil
		},
	}
	f := cmd.Flags()
	f.StringVar(&in.URL, "url", "", "URL da página alvo (obrigatória)")
	f.StringVar(&in.PageType, "page-type", "", "tipo de página, ex.: product_detail (obrigatório)")
	f.StringArrayVar(&in.Fields, "field", nil, "campo a extrair nome:tipo[:optional] (repetível; tipos string|integer|decimal|boolean)")
	f.StringVar(&in.Domain, "domain", "", "domínio (padrão: host da URL)")
	f.StringVar(&in.RenderMode, "render-mode", "http", "http|browser")
	f.BoolVar(&in.ForceHeal, "force-heal", false, "força uma nova proposta do LLM mesmo com seletor em cache")
	f.IntVar(&in.MaxHealAttempts, "max-heal-attempts", 2, "tentativas do agente por campo (0 desliga o healing)")
	f.IntVar(&in.TimeoutS, "job-timeout", 30, "timeout do job no worker, em segundos")
	f.StringVar(&in.IdempotencyKey, "idempotency-key", "", "chave de idempotência (padrão: aleatória)")
	f.BoolVar(&wait, "wait", false, "espera o job terminar e imprime o resultado")
	f.DurationVar(&waitTimeout, "wait-timeout", 2*time.Minute, "limite de espera do --wait")
	f.BoolVar(&asJSON, "json", false, "saída em JSON")
	_ = cmd.MarkFlagRequired("url")
	_ = cmd.MarkFlagRequired("page-type")
	return cmd
}

// waitTerminal polls GET /jobs/{id} with backoff until a terminal state.
func (d *Deps) waitTerminal(ctx context.Context, client api.API, id string) (*contracts.JobRecord, error) {
	interval := d.PollInterval
	for {
		job, err := client.GetJob(ctx, id)
		if err != nil {
			if ctx.Err() != nil {
				return nil, d.ctxErr(ctx, id)
			}
			return nil, fmt.Errorf("consultando job: %w", err)
		}
		if job.Status.IsTerminal() {
			return job, nil
		}
		if err := d.Sleep(ctx, interval); err != nil {
			return nil, d.ctxErr(ctx, id)
		}
		interval = nextInterval(interval, d.PollInterval)
	}
}

func (d *Deps) ctxErr(ctx context.Context, id string) error {
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		return &ExitCodeError{Code: ExitTimeout, Err: fmt.Errorf("%w (job %s continua em andamento; use: selfheal status %s)", ErrWaitTimeout, id, id)}
	}
	return ctx.Err()
}
