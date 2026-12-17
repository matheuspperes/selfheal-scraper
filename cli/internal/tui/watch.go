package tui

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"
	"github.com/selfheal/cli/internal/api"
	"github.com/selfheal/contracts"
)

// WatchOptions controls polling with backoff.
type WatchOptions struct {
	Interval    time.Duration // base interval (reset on each new event)
	MaxInterval time.Duration // cap when nothing changes
	MaxErrors   int           // consecutive failures tolerated before giving up
	PageSize    int
}

// DefaultWatchOptions returns the default polling: 500ms → up to 5s with no news; 5 consecutive failures stop it.
func DefaultWatchOptions() WatchOptions {
	return WatchOptions{Interval: 500 * time.Millisecond, MaxInterval: 5 * time.Second, MaxErrors: 5, PageSize: 100}
}

type pollMsg struct {
	job    *contracts.JobRecord
	events []contracts.JobEvent
	next   string
	err    error
}

type tickMsg struct{}

// WatchModel is the Bubbletea model of a job's live timeline.
type WatchModel struct {
	client api.API
	id     string
	theme  Theme
	opts   WatchOptions

	job      *contracts.JobRecord
	events   []contracts.JobEvent
	after    string
	interval time.Duration
	errs     int
	err      error
	fatal    error
	done     bool
	width    int
	height   int
}

// NewWatch creates the model.
func NewWatch(client api.API, jobID string, th Theme, opts WatchOptions) *WatchModel {
	if opts.Interval <= 0 {
		opts = DefaultWatchOptions()
	}
	return &WatchModel{client: client, id: jobID, theme: th, opts: opts, interval: opts.Interval, width: 100, height: 30}
}

// Job returns the last job state seen (nil if there has been no response yet).
func (m *WatchModel) Job() *contracts.JobRecord { return m.job }

// Err returns the fatal error that ended the watch (nil if it finished normally or was interrupted).
func (m *WatchModel) Err() error { return m.fatal }

// Events returns the events received.
func (m *WatchModel) Events() []contracts.JobEvent { return m.events }

// Interval exposes the current polling interval (for backoff tests).
func (m *WatchModel) Interval() time.Duration { return m.interval }

// Init fires the first query immediately.
func (m *WatchModel) Init() tea.Cmd { return m.poll() }

func (m *WatchModel) poll() tea.Cmd {
	client, id, after, size := m.client, m.id, m.after, m.opts.PageSize
	return func() tea.Msg {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		job, err := client.GetJob(ctx, id)
		if err != nil {
			return pollMsg{err: err}
		}
		var all []contracts.JobEvent
		cursor := after
		for page := 0; page < 20; page++ {
			res, err := client.ListEvents(ctx, id, cursor, size)
			if err != nil {
				return pollMsg{err: err}
			}
			all = append(all, res.Events...)
			if res.NextAfter != "" {
				cursor = res.NextAfter
			}
			if len(res.Events) < size {
				break
			}
		}
		return pollMsg{job: job, events: all, next: cursor}
	}
}

// Update handles keys, resizing, ticks, and polling responses.
func (m *WatchModel) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.KeyMsg:
		switch msg.String() {
		case "q", "esc", "ctrl+c":
			return m, tea.Quit
		}
	case tea.WindowSizeMsg:
		m.width, m.height = msg.Width, msg.Height
	case tickMsg:
		cmd := m.poll()
		return m, cmd
	case pollMsg:
		cmd := m.onPoll(msg)
		return m, cmd
	}
	return m, nil
}

func (m *WatchModel) onPoll(msg pollMsg) tea.Cmd {
	if msg.err != nil {
		if errors.Is(msg.err, api.ErrNotFound) || errors.Is(msg.err, api.ErrUnauthorized) {
			m.fatal, m.done = msg.err, true
			return tea.Quit
		}
		m.errs++
		m.err = msg.err
		if m.errs >= m.opts.MaxErrors {
			m.fatal, m.done = fmt.Errorf("%d falhas seguidas: %w", m.errs, msg.err), true
			return tea.Quit
		}
		m.interval = minDuration(m.opts.Interval<<m.errs, 3*m.opts.MaxInterval)
		return m.tick()
	}
	m.errs, m.err = 0, nil
	m.job = msg.job
	m.events = append(m.events, msg.events...)
	m.after = msg.next
	if msg.job.Status.IsTerminal() && len(msg.events) == 0 {
		m.done = true // terminal and nothing new to drain
		return tea.Quit
	}
	if len(msg.events) > 0 {
		m.interval = m.opts.Interval
	} else {
		m.interval = minDuration(m.interval*3/2, m.opts.MaxInterval)
	}
	return m.tick()
}

func (m *WatchModel) tick() tea.Cmd {
	return tea.Tick(m.interval, func(time.Time) tea.Msg { return tickMsg{} })
}

func minDuration(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}

// ProgressBar draws [████░░░░] 50%.
func ProgressBar(frac float64, width int) string {
	if frac < 0 {
		frac = 0
	}
	if frac > 1 {
		frac = 1
	}
	filled := int(frac*float64(width) + 0.5)
	return "[" + strings.Repeat("█", filled) + strings.Repeat("░", width-filled) + fmt.Sprintf("] %3d%%", int(frac*100+0.5))
}

// View renders the header, progress bar, timeline, and side panel.
func (m *WatchModel) View() string {
	th := m.theme
	status := "aguardando…"
	if m.job != nil {
		status = string(m.job.Status)
	}
	head := th.Bold().Render("selfheal watch") + " " + th.Dim().Render(m.id) + "  " + m.statusStyle(status).Render(status)
	bar := ProgressBar(Progress(m.events, m.job), 30)

	side := m.sidePanel()
	const sideWidth = 44
	sideOK := m.width >= 100
	timelineWidth := m.width - 4
	if sideOK {
		timelineWidth = m.width - sideWidth - 6
	}
	timeline := m.timeline(timelineWidth)
	var body string
	if sideOK {
		body = lipgloss.JoinHorizontal(lipgloss.Top, th.Box(timelineWidth).Render(timeline), " ", th.Box(sideWidth).Render(side))
	} else {
		body = th.Box(timelineWidth).Render(timeline) + "\n" + th.Box(timelineWidth).Render(side)
	}
	foot := th.Dim().Render("q para sair · polling " + m.interval.String())
	if m.err != nil {
		foot = th.Yellow().Render(fmt.Sprintf("falha ao consultar a API (tentativa %d/%d): %v", m.errs, m.opts.MaxErrors, m.err))
	}
	if m.fatal != nil {
		foot = th.Red().Render("erro: " + m.fatal.Error())
	} else if m.done {
		foot = th.Dim().Render("job finalizado")
	}
	return strings.Join([]string{head, bar, body, foot}, "\n") + "\n"
}

func (m *WatchModel) statusStyle(s string) lipgloss.Style {
	switch contracts.JobStatus(s) {
	case contracts.StatusFailed:
		return m.theme.Red()
	case contracts.StatusSucceeded, contracts.StatusHealed:
		return m.theme.Green()
	case contracts.StatusRunning:
		return m.theme.Yellow()
	default:
		return m.theme.Dim()
	}
}

func (m *WatchModel) timeline(width int) string {
	if len(m.events) == 0 {
		return m.theme.Dim().Render("sem eventos ainda…")
	}
	visible := m.height - 10
	if visible < 5 {
		visible = 5
	}
	start := 0
	if len(m.events) > visible {
		start = len(m.events) - visible
	}
	lines := make([]string, 0, visible)
	for _, e := range m.events[start:] {
		lines = append(lines, truncate(FormatEvent(e, m.theme), width))
	}
	return strings.Join(lines, "\n")
}

// truncate cuts by visible width (lipgloss.Width ignores ANSI sequences).
func truncate(s string, width int) string {
	if width <= 0 || lipgloss.Width(s) <= width {
		return s
	}
	runes := []rune(s)
	for len(runes) > 0 && lipgloss.Width(string(runes)) > width-1 {
		runes = runes[:len(runes)-1]
	}
	return string(runes) + "…"
}

func (m *WatchModel) sidePanel() string {
	th, in := m.theme, Derive(m.events)
	var b strings.Builder
	b.WriteString(th.Bold().Render("Seletor: antigo → novo") + "\n")
	if len(in.Swaps) == 0 {
		b.WriteString(th.Dim().Render("nenhuma quebra neste job") + "\n")
	}
	for _, s := range in.Swaps {
		switch {
		case s.Reused && s.New == "":
			fmt.Fprintf(&b, "%s  v%d reutilizado (sem IA)\n", th.Blue().Render(s.Field), s.Version)
		case s.New == "":
			fmt.Fprintf(&b, "%s  %s\n  %s\n", th.Red().Render(s.Field), s.Old, th.Dim().Render("curando…"))
		default:
			fmt.Fprintf(&b, "%s  v%d\n  %s\n  → %s\n", th.Green().Render(s.Field), s.Version, th.Red().Render(s.Old), th.Green().Render(s.New))
		}
	}
	b.WriteString("\n" + th.Bold().Render("Tokens") + "\n")
	if in.DomRaw > 0 {
		fmt.Fprintf(&b, "DOM %d → %d\neconomizados: %s (−%.1f%%)\n", in.DomRaw, in.DomPruned,
			th.Green().Render(strconv.Itoa(in.DomSaved)), in.DomSavedPct)
	} else {
		b.WriteString(th.Dim().Render("sem poda neste job") + "\n")
	}
	fmt.Fprintf(&b, "LLM: %d in / %d out (%d tentativas)", in.LLMIn, in.LLMOut, in.Attempts)
	if in.AIAvoided > 0 {
		fmt.Fprintf(&b, "\nIA evitada em %d campo(s)", in.AIAvoided)
	}
	return b.String()
}
