// Package jobspec turns the `selfheal run` flags into a valid contracts.JobRequest (same rules as the contract).
package jobspec

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"strings"

	"github.com/selfheal/contracts"
)

// Domain errors (use errors.Is).
var (
	ErrInvalidField = errors.New("campo inválido")
	ErrInvalidURL   = errors.New("URL inválida")
	ErrInvalidSpec  = errors.New("especificação inválida")
)

var (
	slugRe = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)
	keyRe  = regexp.MustCompile(`^[A-Za-z0-9._:-]{16,128}$`)
)

// Input gathers the flags of the run command.
type Input struct {
	URL             string
	Domain          string // empty = URL host
	PageType        string
	RenderMode      string // http | browser
	Fields          []string
	ForceHeal       bool
	MaxHealAttempts int
	TimeoutS        int
	IdempotencyKey  string // empty = generated
}

// ParseField parses "name:type" (required) or "name:type:optional".
func ParseField(raw string) (contracts.FieldSpec, error) {
	parts := strings.Split(strings.TrimSpace(raw), ":")
	if len(parts) < 2 || len(parts) > 3 {
		return contracts.FieldSpec{}, fmt.Errorf("%w: %q (use nome:tipo[:optional])", ErrInvalidField, raw)
	}
	name, typ := parts[0], contracts.FieldType(parts[1])
	if !slugRe.MatchString(name) {
		return contracts.FieldSpec{}, fmt.Errorf("%w: nome %q deve casar %s", ErrInvalidField, name, slugRe)
	}
	switch typ {
	case contracts.FieldString, contracts.FieldInteger, contracts.FieldDecimal, contracts.FieldBoolean:
	default:
		return contracts.FieldSpec{}, fmt.Errorf("%w: tipo %q (use string|integer|decimal|boolean)", ErrInvalidField, parts[1])
	}
	required := true
	if len(parts) == 3 {
		if parts[2] != "optional" {
			return contracts.FieldSpec{}, fmt.Errorf("%w: modificador %q (só \"optional\")", ErrInvalidField, parts[2])
		}
		required = false
	}
	return contracts.FieldSpec{Name: name, Type: typ, Required: required}, nil
}

// Domain returns the URL host in lowercase and without the port (contract rule).
func Domain(rawURL string) (string, error) {
	u, err := url.Parse(rawURL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" {
		return "", fmt.Errorf("%w: %q (use http(s)://host/...)", ErrInvalidURL, rawURL)
	}
	return strings.ToLower(u.Hostname()), nil
}

// NewKey generates a random idempotency_key (cli-<24 hex>).
func NewKey() string {
	buf := make([]byte, 12)
	if _, err := rand.Read(buf); err != nil {
		panic(fmt.Sprintf("crypto/rand indisponível: %v", err)) // cannot continue without entropy
	}
	return "cli-" + hex.EncodeToString(buf)
}

// Build validates the flags and builds the JobRequest.
func Build(in Input) (contracts.JobRequest, error) {
	domain, err := Domain(in.URL)
	if err != nil {
		return contracts.JobRequest{}, err
	}
	if in.Domain != "" {
		if !strings.EqualFold(in.Domain, domain) {
			return contracts.JobRequest{}, fmt.Errorf("%w: --domain %q difere do host da URL (%q)", ErrInvalidSpec, in.Domain, domain)
		}
	}
	if !slugRe.MatchString(in.PageType) {
		return contracts.JobRequest{}, fmt.Errorf("%w: --page-type %q deve casar %s", ErrInvalidSpec, in.PageType, slugRe)
	}
	mode := contracts.RenderMode(in.RenderMode)
	if mode != contracts.RenderHTTP && mode != contracts.RenderBrowser {
		return contracts.JobRequest{}, fmt.Errorf("%w: --render-mode %q (use http|browser)", ErrInvalidSpec, in.RenderMode)
	}
	if len(in.Fields) == 0 {
		return contracts.JobRequest{}, fmt.Errorf("%w: informe ao menos um --field nome:tipo", ErrInvalidSpec)
	}
	seen := map[string]bool{}
	fields := make([]contracts.FieldSpec, 0, len(in.Fields))
	for _, raw := range in.Fields {
		f, err := ParseField(raw)
		if err != nil {
			return contracts.JobRequest{}, err
		}
		if seen[f.Name] {
			return contracts.JobRequest{}, fmt.Errorf("%w: campo %q repetido", ErrInvalidSpec, f.Name)
		}
		seen[f.Name] = true
		fields = append(fields, f)
	}
	if in.MaxHealAttempts < 0 || in.MaxHealAttempts > 5 {
		return contracts.JobRequest{}, fmt.Errorf("%w: --max-heal-attempts deve estar entre 0 e 5", ErrInvalidSpec)
	}
	if in.TimeoutS < 1 || in.TimeoutS > 120 {
		return contracts.JobRequest{}, fmt.Errorf("%w: --job-timeout deve estar entre 1 e 120 segundos", ErrInvalidSpec)
	}
	key := in.IdempotencyKey
	if key == "" {
		key = NewKey()
	} else if !keyRe.MatchString(key) {
		return contracts.JobRequest{}, fmt.Errorf("%w: --idempotency-key deve casar %s", ErrInvalidSpec, keyRe)
	}
	return contracts.JobRequest{
		SchemaVersion:  contracts.SchemaVersion,
		IdempotencyKey: key,
		Target:         contracts.Target{URL: in.URL, Domain: domain, PageType: in.PageType, RenderMode: mode},
		ExtractionSpec: contracts.ExtractionSpec{Fields: fields},
		Options:        contracts.JobOptions{MaxHealAttempts: in.MaxHealAttempts, TimeoutS: in.TimeoutS, ForceHeal: in.ForceHeal},
	}, nil
}
