package cmd

import (
	"encoding/json"
	"fmt"
	"io"
	"sort"
	"strings"

	"github.com/selfheal/cli/internal/tui"
	"github.com/selfheal/contracts"
)

func writeJSON(w io.Writer, v any) error {
	enc := json.NewEncoder(w)
	enc.SetIndent("", "  ")
	return enc.Encode(v)
}

// renderJob prints a human-readable summary of a job.
func renderJob(w io.Writer, job *contracts.JobRecord, th tui.Theme) {
	status := string(job.Status)
	switch job.Status {
	case contracts.StatusFailed:
		status = th.Red().Render(status)
	case contracts.StatusSucceeded, contracts.StatusHealed:
		status = th.Green().Render(status)
	}
	fmt.Fprintf(w, "job:      %s\n", job.JobID)
	fmt.Fprintf(w, "status:   %s\n", status)
	fmt.Fprintf(w, "alvo:     %s (%s)\n", job.Request.Target.URL, job.Request.Target.PageType)
	if job.Result != nil {
		if len(job.Result.Data) > 0 {
			fmt.Fprintln(w, "dados:")
			keys := make([]string, 0, len(job.Result.Data))
			for k := range job.Result.Data {
				keys = append(keys, k)
			}
			sort.Strings(keys)
			for _, k := range keys {
				fmt.Fprintf(w, "  %s = %v\n", k, job.Result.Data[k])
			}
		}
		if len(job.Result.HealedFields) > 0 {
			fmt.Fprintf(w, "curados:  %s\n", strings.Join(job.Result.HealedFields, ", "))
		}
	}
	if job.Error != nil {
		fmt.Fprintf(w, "erro:     %s: %s\n", th.Red().Render(job.Error.Code), job.Error.Message)
	}
}
