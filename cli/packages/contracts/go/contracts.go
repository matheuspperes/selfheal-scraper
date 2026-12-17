// Package contracts espelha os modelos Pydantic de packages/contracts/python (schema_version 1.0).
// A fonte de verdade estrutural são os JSON Schemas em ../schemas; o teste deste pacote
// garante que os structs produzem JSON aceito por eles.
package contracts

import "time"

// SchemaVersion é a versão do contrato implementada por este pacote.
const SchemaVersion = "1.0"

type FieldType string

const (
	FieldString  FieldType = "string"
	FieldInteger FieldType = "integer"
	FieldDecimal FieldType = "decimal"
	FieldBoolean FieldType = "boolean"
)

type RenderMode string

const (
	RenderHTTP    RenderMode = "http"
	RenderBrowser RenderMode = "browser"
)

type JobStatus string

const (
	StatusQueued    JobStatus = "QUEUED"
	StatusRunning   JobStatus = "RUNNING"
	StatusSucceeded JobStatus = "SUCCEEDED"
	StatusHealed    JobStatus = "HEALED"
	StatusFailed    JobStatus = "FAILED"
)

// IsTerminal informa se o job não mudará mais de estado.
func (s JobStatus) IsTerminal() bool {
	return s == StatusSucceeded || s == StatusHealed || s == StatusFailed
}

type EventType string

const (
	EventJobEnqueued      EventType = "JOB_ENQUEUED"
	EventJobStarted       EventType = "JOB_STARTED"
	EventRetryScheduled   EventType = "RETRY_SCHEDULED"
	EventDuplicateIgnored EventType = "DUPLICATE_IGNORED"
	EventCacheHit         EventType = "CACHE_HIT"
	EventCacheMiss        EventType = "CACHE_MISS"
	EventSelectorBroken   EventType = "SELECTOR_BROKEN"
	EventDomPruned        EventType = "DOM_PRUNED"
	EventHealAttempt      EventType = "HEAL_ATTEMPT"
	EventHealValidated    EventType = "HEAL_VALIDATED"
	EventHealDeduped      EventType = "HEAL_DEDUPED"
	EventSelectorPromoted EventType = "SELECTOR_PROMOTED"
	EventJobSucceeded     EventType = "JOB_SUCCEEDED"
	EventJobFailed        EventType = "JOB_FAILED"
)

type SelectorStrategy string

const (
	StrategyCSS   SelectorStrategy = "css"
	StrategyXPath SelectorStrategy = "xpath"
)

type SelectorStatus string

const (
	SelectorActive  SelectorStatus = "ACTIVE"
	SelectorSuspect SelectorStatus = "SUSPECT"
	SelectorBroken  SelectorStatus = "BROKEN"
	SelectorRetired SelectorStatus = "RETIRED"
)

type SelectorSource string

const (
	SourceSeed SelectorSource = "seed"
	SourceLLM  SelectorSource = "llm"
)

type Target struct {
	URL        string     `json:"url"`
	Domain     string     `json:"domain"`
	PageType   string     `json:"page_type"`
	RenderMode RenderMode `json:"render_mode"`
}

type FieldSpec struct {
	Name     string    `json:"name"`
	Type     FieldType `json:"type"`
	Required bool      `json:"required"`
}

type ExtractionSpec struct {
	Fields []FieldSpec `json:"fields"`
}

type JobOptions struct {
	MaxHealAttempts int  `json:"max_heal_attempts"`
	TimeoutS        int  `json:"timeout_s"`
	ForceHeal       bool `json:"force_heal"`
}

// JobRequest é o corpo de POST /jobs.
type JobRequest struct {
	SchemaVersion  string         `json:"schema_version"`
	IdempotencyKey string         `json:"idempotency_key"`
	Target         Target         `json:"target"`
	ExtractionSpec ExtractionSpec `json:"extraction_spec"`
	Options        JobOptions     `json:"options"`
}

// NewJobOptions devolve os defaults do contrato.
func NewJobOptions() JobOptions {
	return JobOptions{MaxHealAttempts: 2, TimeoutS: 30}
}

// JobMessage é o corpo da mensagem SQS (só referencia o job).
type JobMessage struct {
	SchemaVersion string    `json:"schema_version"`
	JobID         string    `json:"job_id"`
	TraceID       string    `json:"trace_id"`
	EnqueuedAt    time.Time `json:"enqueued_at"`
	AttemptHint   int       `json:"attempt_hint"`
}

// JobResult.Data guarda string, número JSON, bool ou null.
type JobResult struct {
	Data          map[string]any    `json:"data"`
	SelectorsUsed map[string]string `json:"selectors_used"`
	HealedFields  []string          `json:"healed_fields"`
}

type JobError struct {
	Code      string `json:"code"`
	Message   string `json:"message"`
	Retryable bool   `json:"retryable"`
}

type JobRecord struct {
	SchemaVersion string     `json:"schema_version"`
	JobID         string     `json:"job_id"`
	TraceID       string     `json:"trace_id"`
	Status        JobStatus  `json:"status"`
	Request       JobRequest `json:"request"`
	Result        *JobResult `json:"result,omitempty"`
	Error         *JobError  `json:"error,omitempty"`
	CreatedAt     time.Time  `json:"created_at"`
	UpdatedAt     time.Time  `json:"updated_at"`
	Version       int        `json:"version"`
	// Controle do worker: attempts é o token de fencing; lease_expires_at só existe em RUNNING.
	Attempts       int        `json:"attempts"`
	LeaseExpiresAt *time.Time `json:"lease_expires_at,omitempty"`
}

// JobEvent.Payload guarda apenas escalares JSON (string, número, bool, null).
type JobEvent struct {
	SchemaVersion string         `json:"schema_version"`
	JobID         string         `json:"job_id"`
	TraceID       string         `json:"trace_id"`
	Seq           int            `json:"seq"`
	Type          EventType      `json:"type"`
	TS            time.Time      `json:"ts"`
	Payload       map[string]any `json:"payload"`
}

type SelectorRecord struct {
	SchemaVersion  string           `json:"schema_version"`
	Domain         string           `json:"domain"`
	PageType       string           `json:"page_type"`
	Field          string           `json:"field"`
	Version        int              `json:"version"`
	Strategy       SelectorStrategy `json:"strategy"`
	Selector       string           `json:"selector"`
	Status         SelectorStatus   `json:"status"`
	DomFingerprint *string          `json:"dom_fingerprint,omitempty"`
	Source         SelectorSource   `json:"source"`
	Confidence     float64          `json:"confidence"`
	SuccessCount   int              `json:"success_count"`
	FailureCount   int              `json:"failure_count"`
	CreatedAt      time.Time        `json:"created_at"`
	LastSuccessAt  *time.Time       `json:"last_success_at,omitempty"`
}
