// Package contracts mirrors the Pydantic models in packages/contracts/python (schema_version 1.0).
// The structural source of truth is the JSON Schemas in ../schemas; this package's test
// guarantees that the structs produce JSON accepted by them.
package contracts

import "time"

// SchemaVersion is the contract version implemented by this package.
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
	// RenderSnapshot: the client sends the page HTML itself (JobSubmission.Snapshot). The CLI does not use it.
	RenderSnapshot RenderMode = "snapshot"
)

type JobStatus string

const (
	StatusQueued    JobStatus = "QUEUED"
	StatusRunning   JobStatus = "RUNNING"
	StatusSucceeded JobStatus = "SUCCEEDED"
	StatusHealed    JobStatus = "HEALED"
	StatusFailed    JobStatus = "FAILED"
)

// IsTerminal reports whether the job will no longer change state.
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

// FieldExpectation is what a field value must look like; at least one member must be set.
type FieldExpectation struct {
	Pattern  *string `json:"pattern,omitempty"`
	NearText *string `json:"near_text,omitempty"`
}

type FieldSpec struct {
	Name     string    `json:"name"`
	Type     FieldType `json:"type"`
	Required bool      `json:"required"`
	// Description guides the LLM only (1..300 chars); Expect is enforced by code.
	Description *string           `json:"description,omitempty"`
	Expect      *FieldExpectation `json:"expect,omitempty"`
}

type ExtractionSpec struct {
	Fields []FieldSpec `json:"fields"`
}

type JobOptions struct {
	MaxHealAttempts int  `json:"max_heal_attempts"`
	TimeoutS        int  `json:"timeout_s"`
	ForceHeal       bool `json:"force_heal"`
}

// JobRequest is the body of POST /jobs.
type JobRequest struct {
	SchemaVersion  string         `json:"schema_version"`
	IdempotencyKey string         `json:"idempotency_key"`
	Target         Target         `json:"target"`
	ExtractionSpec ExtractionSpec `json:"extraction_spec"`
	Options        JobOptions     `json:"options"`
}

// JobSubmission is the body of POST /jobs in snapshot mode: a JobRequest plus the page HTML as
// base64(gzip(html)). Required when Target.RenderMode is "snapshot" and forbidden otherwise (a rule the
// server enforces; the JSON Schema only covers the structure).
type JobSubmission struct {
	JobRequest
	Snapshot *string `json:"snapshot,omitempty"`
}

// NewJobOptions returns the contract defaults.
func NewJobOptions() JobOptions {
	return JobOptions{MaxHealAttempts: 2, TimeoutS: 30}
}

// JobMessage is the SQS message body (it only references the job).
type JobMessage struct {
	SchemaVersion string    `json:"schema_version"`
	JobID         string    `json:"job_id"`
	TraceID       string    `json:"trace_id"`
	EnqueuedAt    time.Time `json:"enqueued_at"`
	AttemptHint   int       `json:"attempt_hint"`
}

// JobResult.Data holds a string, JSON number, bool or null.
type JobResult struct {
	Data          map[string]any    `json:"data"`
	SelectorsUsed map[string]string `json:"selectors_used"`
	HealedFields  []string          `json:"healed_fields"`
	LLMFields     []string          `json:"llm_fields"`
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
	// Worker control: attempts is the fencing token; lease_expires_at only exists in RUNNING.
	Attempts       int        `json:"attempts"`
	LeaseExpiresAt *time.Time `json:"lease_expires_at,omitempty"`
}

// JobEvent.Payload holds only JSON scalars (string, number, bool, null).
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
