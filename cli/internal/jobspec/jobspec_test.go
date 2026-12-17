package jobspec_test

import (
	"errors"
	"strings"
	"testing"

	"github.com/selfheal/cli/internal/jobspec"
	"github.com/selfheal/contracts"
)

func TestParseField(t *testing.T) {
	tests := []struct {
		raw      string
		want     contracts.FieldSpec
		wantFail bool
	}{
		{"title:string", contracts.FieldSpec{Name: "title", Type: contracts.FieldString, Required: true}, false},
		{"price:decimal", contracts.FieldSpec{Name: "price", Type: contracts.FieldDecimal, Required: true}, false},
		{"in_stock:boolean:optional", contracts.FieldSpec{Name: "in_stock", Type: contracts.FieldBoolean}, false},
		{"title", contracts.FieldSpec{}, true},
		{"Title:string", contracts.FieldSpec{}, true},
		{"price:money", contracts.FieldSpec{}, true},
		{"price:decimal:required", contracts.FieldSpec{}, true},
		{"a:string:optional:x", contracts.FieldSpec{}, true},
	}
	for _, tt := range tests {
		t.Run(tt.raw, func(t *testing.T) {
			got, err := jobspec.ParseField(tt.raw)
			if tt.wantFail {
				if !errors.Is(err, jobspec.ErrInvalidField) {
					t.Fatalf("esperava ErrInvalidField, veio %v", err)
				}
				return
			}
			if err != nil || got != tt.want {
				t.Fatalf("got %+v, %v; want %+v", got, err, tt.want)
			}
		})
	}
}

func valid() jobspec.Input {
	return jobspec.Input{
		URL: "http://Demo-Target:8080/product/1", PageType: "product_detail", RenderMode: "http",
		Fields: []string{"title:string", "price:decimal"}, MaxHealAttempts: 2, TimeoutS: 30,
	}
}

func TestBuildDerivesDomainAndDefaults(t *testing.T) {
	req, err := jobspec.Build(valid())
	if err != nil {
		t.Fatal(err)
	}
	if req.Target.Domain != "demo-target" || req.SchemaVersion != "1.0" || len(req.ExtractionSpec.Fields) != 2 {
		t.Fatalf("request inesperado: %+v", req)
	}
	if !strings.HasPrefix(req.IdempotencyKey, "cli-") || len(req.IdempotencyKey) != 28 {
		t.Fatalf("idempotency_key inesperada: %q", req.IdempotencyKey)
	}
	other, _ := jobspec.Build(valid())
	if other.IdempotencyKey == req.IdempotencyKey {
		t.Fatal("chaves geradas devem ser únicas")
	}
}

func TestBuildErrors(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*jobspec.Input)
		target error
	}{
		{"url sem esquema", func(i *jobspec.Input) { i.URL = "demo-target/product/1" }, jobspec.ErrInvalidURL},
		{"url ftp", func(i *jobspec.Input) { i.URL = "ftp://x/y" }, jobspec.ErrInvalidURL},
		{"domain diferente", func(i *jobspec.Input) { i.Domain = "outro.com" }, jobspec.ErrInvalidSpec},
		{"page-type inválido", func(i *jobspec.Input) { i.PageType = "Product Detail" }, jobspec.ErrInvalidSpec},
		{"render-mode inválido", func(i *jobspec.Input) { i.RenderMode = "pdf" }, jobspec.ErrInvalidSpec},
		{"sem campos", func(i *jobspec.Input) { i.Fields = nil }, jobspec.ErrInvalidSpec},
		{"campo repetido", func(i *jobspec.Input) { i.Fields = []string{"a:string", "a:integer"} }, jobspec.ErrInvalidSpec},
		{"campo malformado", func(i *jobspec.Input) { i.Fields = []string{"abc"} }, jobspec.ErrInvalidField},
		{"heal attempts alto", func(i *jobspec.Input) { i.MaxHealAttempts = 6 }, jobspec.ErrInvalidSpec},
		{"timeout zero", func(i *jobspec.Input) { i.TimeoutS = 0 }, jobspec.ErrInvalidSpec},
		{"chave curta", func(i *jobspec.Input) { i.IdempotencyKey = "curta" }, jobspec.ErrInvalidSpec},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			in := valid()
			tt.mutate(&in)
			if _, err := jobspec.Build(in); !errors.Is(err, tt.target) {
				t.Fatalf("esperava %v, veio %v", tt.target, err)
			}
		})
	}
}

func TestBuildHonorsExplicitKeyForceHealAndMatchingDomain(t *testing.T) {
	in := valid()
	in.IdempotencyKey, in.ForceHeal, in.Domain = "minha-chave-0123456789", true, "DEMO-target"
	req, err := jobspec.Build(in)
	if err != nil || req.IdempotencyKey != "minha-chave-0123456789" || !req.Options.ForceHeal {
		t.Fatalf("got %+v, %v", req, err)
	}
}
