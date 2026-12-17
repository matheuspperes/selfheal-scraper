package demo_test

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/selfheal/cli/internal/demo"
)

func TestSwitchLayout(t *testing.T) {
	tests := []struct {
		name    string
		version string
		status  int
		body    string
		want    string
		wantErr string
	}{
		{"v2 ok", "v2", 200, `{"version":"v2"}`, "v2", ""},
		{"v1 ok", "v1", 200, `{"version":"v1"}`, "v1", ""},
		{"servidor 500", "v1", 500, `boom`, "", "respondeu 500"},
		{"resposta sem version", "v1", 200, `{}`, "", "inesperada"},
		{"422 do FastAPI", "v1", 422, `{"detail":"x"}`, "", "422"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/admin/layout" {
					t.Errorf("requisição inesperada: %s %s", r.Method, r.URL.Path)
				}
				w.WriteHeader(tt.status)
				_, _ = w.Write([]byte(tt.body))
			}))
			defer srv.Close()
			got, err := demo.New(srv.URL+"/", time.Second).SwitchLayout(context.Background(), tt.version)
			if tt.wantErr != "" {
				if err == nil || !strings.Contains(err.Error(), tt.wantErr) {
					t.Fatalf("erro = %v, esperado conter %q", err, tt.wantErr)
				}
				return
			}
			if err != nil || got != tt.want {
				t.Fatalf("got %q, %v", got, err)
			}
		})
	}
}

func TestSwitchLayoutRejectsInvalidVersionWithoutNetwork(t *testing.T) {
	_, err := demo.New("http://127.0.0.1:1", time.Second).SwitchLayout(context.Background(), "v3")
	if !errors.Is(err, demo.ErrInvalidLayout) {
		t.Fatalf("esperava ErrInvalidLayout, veio %v", err)
	}
}

func TestSwitchLayoutUnreachable(t *testing.T) {
	_, err := demo.New("http://127.0.0.1:1", 200*time.Millisecond).SwitchLayout(context.Background(), "v1")
	if err == nil || !strings.Contains(err.Error(), "inacessível") {
		t.Fatalf("erro = %v", err)
	}
}
