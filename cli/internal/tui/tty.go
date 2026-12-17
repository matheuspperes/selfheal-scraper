package tui

import (
	"io"
	"os"
)

// IsTerminal reports whether w is an interactive terminal (no extra dependencies). In CI/pipes it returns false and the
// commands use the plain fallback.
func IsTerminal(w io.Writer) bool {
	f, ok := w.(*os.File)
	if !ok {
		return false
	}
	info, err := f.Stat()
	return err == nil && info.Mode()&os.ModeCharDevice != 0
}
