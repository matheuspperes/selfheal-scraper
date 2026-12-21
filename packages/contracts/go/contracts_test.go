package contracts

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const (
	schemasDir = "../schemas"
	validDir   = "../examples/valid"
	invalidDir = "../examples/invalid"
)

func loadJSON(t *testing.T, path string) any {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("lendo %s: %v", path, err)
	}
	var out any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("parse %s: %v", path, err)
	}
	return out
}

func validatorFor(t *testing.T, name string) schemaValidator {
	t.Helper()
	root, ok := loadJSON(t, filepath.Join(schemasDir, name+".schema.json")).(map[string]any)
	if !ok {
		t.Fatalf("schema %s não é objeto", name)
	}
	return schemaValidator{root: root}
}

func newTarget(name string) any {
	switch name {
	case "job_request":
		return new(JobRequest)
	case "job_submission":
		return new(JobSubmission)
	case "job_message":
		return new(JobMessage)
	case "job_record":
		return new(JobRecord)
	case "job_event":
		return new(JobEvent)
	case "selector_record":
		return new(SelectorRecord)
	}
	return nil
}

func baseName(path string) string {
	return strings.SplitN(strings.TrimSuffix(filepath.Base(path), ".json"), ".", 2)[0]
}

// Valid examples: accepted by the schema, they deserialize into the structs and, when serialized
// back, remain valid (guarantees the json tags do not drift from the contract).
func TestValidExamplesRoundTripAgainstSchema(t *testing.T) {
	files, _ := filepath.Glob(filepath.Join(validDir, "*.json"))
	if len(files) != 6 {
		t.Fatalf("esperava 6 exemplos válidos, achei %d", len(files))
	}
	for _, file := range files {
		name := baseName(file)
		t.Run(name, func(t *testing.T) {
			v := validatorFor(t, name)
			schema := v.root
			if errs := v.validate(schema, loadJSON(t, file), "$"); len(errs) > 0 {
				t.Fatalf("exemplo rejeitado pelo schema: %v", errs)
			}
			raw, _ := os.ReadFile(file)
			target := newTarget(name)
			dec := json.NewDecoder(bytes.NewReader(raw))
			dec.DisallowUnknownFields()
			if err := dec.Decode(target); err != nil {
				t.Fatalf("decode no struct: %v", err)
			}
			out, err := json.Marshal(target)
			if err != nil {
				t.Fatal(err)
			}
			var back any
			_ = json.Unmarshal(out, &back)
			if errs := v.validate(schema, back, "$"); len(errs) > 0 {
				t.Fatalf("JSON gerado pelo struct viola o schema: %v\n%s", errs, out)
			}
		})
	}
}

func TestInvalidExamplesRejectedBySchema(t *testing.T) {
	files, _ := filepath.Glob(filepath.Join(invalidDir, "*.json"))
	if len(files) == 0 {
		t.Fatal("nenhum exemplo inválido encontrado")
	}
	for _, file := range files {
		t.Run(strings.TrimSuffix(filepath.Base(file), ".json"), func(t *testing.T) {
			v := validatorFor(t, baseName(file))
			if errs := v.validate(v.root, loadJSON(t, file), "$"); len(errs) == 0 {
				t.Fatal("exemplo inválido foi aceito pelo schema")
			}
		})
	}
}

func TestStructsBuiltInCodeProduceValidJSON(t *testing.T) {
	now := time.Date(2026, 11, 30, 17, 59, 0, 0, time.UTC)
	req := JobRequest{
		SchemaVersion:  SchemaVersion,
		IdempotencyKey: "0123456789abcdef0123",
		Target:         Target{URL: "http://demo-target:8080/product/1", Domain: "demo-target", PageType: "product_detail", RenderMode: RenderHTTP},
		ExtractionSpec: ExtractionSpec{Fields: []FieldSpec{{Name: "title", Type: FieldString, Required: true}}},
		Options:        NewJobOptions(),
	}
	cases := map[string]any{
		"job_request": req,
		"job_message": JobMessage{SchemaVersion: SchemaVersion, JobID: "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", TraceID: strings.Repeat("a", 32), EnqueuedAt: now},
		"job_record": JobRecord{
			SchemaVersion: SchemaVersion, JobID: "01JD8Z3Q5R7T9V1W2X3Y4Z5A6B", TraceID: strings.Repeat("a", 32),
			Status: StatusFailed, Request: req, Error: &JobError{Code: "HEAL_EXHAUSTED", Message: "x"},
			CreatedAt: now, UpdatedAt: now, Version: 2,
		},
	}
	for name, value := range cases {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		var generic any
		_ = json.Unmarshal(raw, &generic)
		v := validatorFor(t, name)
		if errs := v.validate(v.root, generic, "$"); len(errs) > 0 {
			t.Errorf("%s: %v\n%s", name, errs, raw)
		}
	}
}

func TestJobStatusIsTerminal(t *testing.T) {
	for status, want := range map[JobStatus]bool{
		StatusQueued: false, StatusRunning: false, StatusSucceeded: true, StatusHealed: true, StatusFailed: true,
	} {
		if got := status.IsTerminal(); got != want {
			t.Errorf("%s: IsTerminal=%v, quer %v", status, got, want)
		}
	}
}

// Unset description/expect are omitted from the JSON (clients that do not use them send the same body as before);
// when set they conform to the schema.
func TestFieldSpecOptionalMembers(t *testing.T) {
	plain, err := json.Marshal(FieldSpec{Name: "title", Type: FieldString, Required: true})
	if err != nil {
		t.Fatal(err)
	}
	if string(plain) != `{"name":"title","type":"string","required":true}` {
		t.Fatalf("unset optional members must be omitted, got %s", plain)
	}

	description, pattern, label := "Current balance", `R\$\s*\d`, "Saldo"
	req := JobRequest{
		SchemaVersion:  SchemaVersion,
		IdempotencyKey: "0123456789abcdef0123",
		Target:         Target{URL: "http://demo-target:8080/p", Domain: "demo-target", PageType: "account", RenderMode: RenderHTTP},
		ExtractionSpec: ExtractionSpec{Fields: []FieldSpec{{
			Name: "saldo", Type: FieldDecimal, Required: true, Description: &description,
			Expect: &FieldExpectation{Pattern: &pattern, NearText: &label},
		}}},
		Options: NewJobOptions(),
	}
	raw, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	var generic any
	_ = json.Unmarshal(raw, &generic)
	v := validatorFor(t, "job_request")
	if errs := v.validate(v.root, generic, "$"); len(errs) > 0 {
		t.Fatalf("%v\n%s", errs, raw)
	}
}

// A snapshot submission is a JobRequest plus the HTML; without it the body is identical to a plain request.
func TestJobSubmissionSnapshot(t *testing.T) {
	snapshot := "H4sIAAAAAAAC/wMAAAAAAAAAAAA="
	sub := JobSubmission{
		JobRequest: JobRequest{
			SchemaVersion:  SchemaVersion,
			IdempotencyKey: "0123456789abcdef0123",
			Target:         Target{URL: "https://bank.example.com/a", Domain: "bank.example.com", PageType: "account", RenderMode: RenderSnapshot},
			ExtractionSpec: ExtractionSpec{Fields: []FieldSpec{{Name: "balance", Type: FieldDecimal, Required: true}}},
			Options:        NewJobOptions(),
		},
		Snapshot: &snapshot,
	}
	raw, err := json.Marshal(sub)
	if err != nil {
		t.Fatal(err)
	}
	var generic any
	_ = json.Unmarshal(raw, &generic)
	v := validatorFor(t, "job_submission")
	if errs := v.validate(v.root, generic, "$"); len(errs) > 0 {
		t.Fatalf("%v\n%s", errs, raw)
	}
	sub.Snapshot = nil
	plain, _ := json.Marshal(sub)
	want, _ := json.Marshal(sub.JobRequest)
	if string(plain) != string(want) {
		t.Fatalf("without snapshot the body must equal a plain request:\n%s\n%s", plain, want)
	}
}
