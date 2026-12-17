package cmd

import (
	"fmt"
	"sort"

	"github.com/selfheal/cli/internal/config"
	"github.com/selfheal/cli/internal/version"
	"github.com/spf13/cobra"
)

func newDemoCmd(d *Deps) *cobra.Command {
	demo := &cobra.Command{Use: "demo", Short: "Controla o demo-target (alvo de laboratório)"}
	demo.AddCommand(&cobra.Command{
		Use:       "switch-layout v1|v2",
		Short:     "Troca o layout do demo-target (POST /admin/layout) para provocar a quebra dos seletores",
		Args:      cobra.ExactArgs(1),
		ValidArgs: []string{"v1", "v2"},
		RunE: func(cmd *cobra.Command, args []string) error {
			cfg, err := d.loadConfig(cmd) // does not require the API: only the demo-target
			if err != nil {
				return err
			}
			active, err := d.NewDemo(cfg).SwitchLayout(cmd.Context(), args[0])
			if err != nil {
				return err
			}
			fmt.Fprintf(d.Out, "layout ativo no demo-target: %s\n", active)
			return nil
		},
	})
	return demo
}

func newConfigCmd(d *Deps) *cobra.Command {
	return &cobra.Command{
		Use:   "config",
		Short: "Mostra a configuração resolvida e de onde veio cada valor (a chave é mascarada)",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			cfg, err := d.loadConfig(cmd)
			if err != nil {
				return err
			}
			red := cfg.Redacted()
			keys := make([]string, 0, len(red))
			for k := range red {
				keys = append(keys, k)
			}
			sort.Strings(keys)
			for _, k := range keys {
				fmt.Fprintf(d.Out, "%-9s = %-32s (%s)\n", k, red[k], cfg.Sources[k])
			}
			file := cfg.File
			if file == "" {
				file = "(nenhum arquivo encontrado)"
			}
			fmt.Fprintf(d.Out, "arquivo   = %s\n", file)
			fmt.Fprintln(d.Out, "precedência: flags > env ("+config.EnvAPIURL+", "+config.EnvAPIKey+") > arquivo")
			return nil
		},
	}
}

func newVersionCmd(d *Deps) *cobra.Command {
	var short bool
	cmd := &cobra.Command{
		Use:   "version",
		Short: "Mostra a versão",
		Args:  cobra.NoArgs,
		Run: func(*cobra.Command, []string) {
			if short {
				fmt.Fprintln(d.Out, version.Version)
				return
			}
			fmt.Fprintln(d.Out, version.String())
		},
	}
	cmd.Flags().BoolVar(&short, "short", false, "só o número da versão")
	return cmd
}
