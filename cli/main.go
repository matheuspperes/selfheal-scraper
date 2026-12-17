// Command selfheal is the CLI of the selfheal project (self-healing scraper).
package main

import (
	"os"

	"github.com/selfheal/cli/internal/cmd"
)

func main() {
	os.Exit(cmd.Execute(os.Args[1:], os.Stdin, os.Stdout, os.Stderr))
}
