// Package version exposes the binary version, injected via -ldflags at build time.
package version

import "fmt"

// Filled in by: -ldflags "-X github.com/selfheal/cli/internal/version.Version=..." (see the Makefile).
var (
	Version = "dev"
	Commit  = "none"
	Date    = "unknown"
)

// String returns the version on one line.
func String() string {
	return fmt.Sprintf("selfheal %s (commit %s, build %s)", Version, Commit, Date)
}
