package tui

import (
	"context"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/selfheal/cli/internal/api"
)

type metricsMsg struct {
	m   *api.MetricsSummary
	err error
}

// DashboardModel is `watch` without a job_id: metric cards refreshed by polling.
type DashboardModel struct {
	client   api.API
	theme    Theme
	interval time.Duration
	m        *api.MetricsSummary
	err      error
	width    int
}

// NewDashboard creates the panel (interval<=0 uses 3s).
func NewDashboard(client api.API, th Theme, interval time.Duration) *DashboardModel {
	if interval <= 0 {
		interval = 3 * time.Second
	}
	return &DashboardModel{client: client, theme: th, interval: interval, width: 100}
}

// Init queries immediately.
func (d *DashboardModel) Init() tea.Cmd { return d.fetch() }

func (d *DashboardModel) fetch() tea.Cmd {
	client := d.client
	return func() tea.Msg {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		m, err := client.Metrics(ctx)
		return metricsMsg{m, err}
	}
}

// Update handles keys, resize, ticks, and responses.
func (d *DashboardModel) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.KeyMsg:
		if s := msg.String(); s == "q" || s == "esc" || s == "ctrl+c" {
			return d, tea.Quit
		}
	case tea.WindowSizeMsg:
		d.width = msg.Width
	case tickMsg:
		cmd := d.fetch()
		return d, cmd
	case metricsMsg:
		d.err = msg.err
		if msg.err == nil {
			d.m = msg.m // on failure keeps the last good data and only warns
		}
		return d, tea.Tick(d.interval, func(time.Time) tea.Msg { return tickMsg{} })
	}
	return d, nil
}

// View renders the cards (or the error/waiting state).
func (d *DashboardModel) View() string {
	title := d.theme.Bold().Render("selfheal watch") + " " + d.theme.Dim().Render("métricas ao vivo")
	switch {
	case d.m == nil && d.err == nil:
		return title + "\n" + d.theme.Dim().Render("carregando…") + "\n"
	case d.err != nil && d.m == nil:
		return title + "\n" + d.theme.Red().Render("erro: "+d.err.Error()) + "\n"
	}
	foot := d.theme.Dim().Render("q para sair · atualiza a cada " + d.interval.String())
	if d.err != nil {
		foot = d.theme.Yellow().Render("última atualização falhou: " + d.err.Error())
	}
	return title + "\n" + RenderMetrics(d.m, d.theme, d.width) + "\n" + foot + "\n"
}
