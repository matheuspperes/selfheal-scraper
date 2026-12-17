package api

import (
	"errors"
	"fmt"
	"net/http"
	"time"
)

// Sentinel errors: use errors.Is(err, api.ErrNotFound) etc.
var (
	ErrUnauthorized    = errors.New("não autorizado")
	ErrNotFound        = errors.New("não encontrado")
	ErrRateLimited     = errors.New("limite de requisições excedido")
	ErrServer          = errors.New("erro no servidor")
	ErrBadRequest      = errors.New("requisição inválida")
	ErrConflict        = errors.New("conflito de idempotência")
	ErrInvalidResponse = errors.New("resposta inválida da API")
)

// Detail is a validation error item (details[] of the API).
type Detail struct {
	Loc     any    `json:"loc,omitempty"`
	Msg     string `json:"msg,omitempty"`
	Message string `json:"message,omitempty"`
}

// Error is the error returned by the API (status != 2xx). Use errors.As to extract it.
type Error struct {
	Status     int
	Code       string
	Message    string
	TraceID    string
	Details    []Detail
	RetryAfter time.Duration
}

func (e *Error) Error() string {
	text := fmt.Sprintf("API %d", e.Status)
	if e.Code != "" {
		text += " " + e.Code
	}
	if e.Message != "" {
		text += ": " + e.Message
	}
	if e.TraceID != "" {
		text += " (trace_id=" + e.TraceID + ")"
	}
	return text
}

// Is maps the error to the sentinels by HTTP status.
func (e *Error) Is(target error) bool {
	switch target {
	case ErrUnauthorized:
		return e.Status == http.StatusUnauthorized || e.Status == http.StatusForbidden
	case ErrNotFound:
		return e.Status == http.StatusNotFound
	case ErrRateLimited:
		return e.Status == http.StatusTooManyRequests
	case ErrConflict:
		return e.Status == http.StatusConflict
	case ErrBadRequest:
		return e.Status == http.StatusBadRequest || e.Status == http.StatusUnprocessableEntity || e.Status == http.StatusRequestEntityTooLarge
	case ErrServer:
		return e.Status >= 500
	}
	return false
}

// Retryable reports whether retrying is worthwhile (429 and 5xx, except 501).
func (e *Error) Retryable() bool {
	return e.Status == http.StatusTooManyRequests || (e.Status >= 500 && e.Status != http.StatusNotImplemented)
}
