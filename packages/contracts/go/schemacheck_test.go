package contracts

// Minimal JSON Schema draft 2020-12 validator, with no external dependencies, covering the
// keywords the generated schemas use: $ref/$defs, type, properties, required,
// additionalProperties:false, enum, const, pattern, min/maxLength, minimum/maximum,
// min/maxItems, items, anyOf. "format" is annotation only (as in the spec default).
// For production use, prefer github.com/santhosh-tekuri/jsonschema/v6.

import (
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"strings"
	"unicode/utf8"
)

type schemaValidator struct{ root map[string]any }

func (v schemaValidator) validate(schema map[string]any, inst any, path string) []string {
	var errs []string
	if ref, ok := schema["$ref"].(string); ok {
		target, err := v.resolve(ref)
		if err != nil {
			return []string{path + ": " + err.Error()}
		}
		errs = append(errs, v.validate(target, inst, path)...)
	}
	if alts, ok := schema["anyOf"].([]any); ok {
		matched := false
		for _, a := range alts {
			if len(v.validate(a.(map[string]any), inst, path)) == 0 {
				matched = true
				break
			}
		}
		if !matched {
			errs = append(errs, path+": nenhum anyOf casou")
		}
	}
	if c, ok := schema["const"]; ok && !jsonEqual(c, inst) {
		errs = append(errs, fmt.Sprintf("%s: esperado const %v", path, c))
	}
	if enum, ok := schema["enum"].([]any); ok {
		found := false
		for _, e := range enum {
			found = found || jsonEqual(e, inst)
		}
		if !found {
			errs = append(errs, fmt.Sprintf("%s: valor %v fora do enum", path, inst))
		}
	}
	if t, ok := schema["type"].(string); ok && !typeMatches(t, inst) {
		return append(errs, fmt.Sprintf("%s: esperado %s, veio %T", path, t, inst))
	}
	switch val := inst.(type) {
	case string:
		errs = append(errs, v.checkString(schema, val, path)...)
	case float64:
		if m, ok := schema["minimum"].(float64); ok && val < m {
			errs = append(errs, fmt.Sprintf("%s: %v < minimum %v", path, val, m))
		}
		if m, ok := schema["maximum"].(float64); ok && val > m {
			errs = append(errs, fmt.Sprintf("%s: %v > maximum %v", path, val, m))
		}
	case []any:
		if m, ok := schema["minItems"].(float64); ok && float64(len(val)) < m {
			errs = append(errs, fmt.Sprintf("%s: menos de %v itens", path, m))
		}
		if m, ok := schema["maxItems"].(float64); ok && float64(len(val)) > m {
			errs = append(errs, fmt.Sprintf("%s: mais de %v itens", path, m))
		}
		if items, ok := schema["items"].(map[string]any); ok {
			for i, it := range val {
				errs = append(errs, v.validate(items, it, fmt.Sprintf("%s[%d]", path, i))...)
			}
		}
	case map[string]any:
		errs = append(errs, v.checkObject(schema, val, path)...)
	}
	return errs
}

func (v schemaValidator) checkString(schema map[string]any, s, path string) []string {
	var errs []string
	n := float64(utf8.RuneCountInString(s))
	if m, ok := schema["minLength"].(float64); ok && n < m {
		errs = append(errs, path+": menor que minLength")
	}
	if m, ok := schema["maxLength"].(float64); ok && n > m {
		errs = append(errs, path+": maior que maxLength")
	}
	if p, ok := schema["pattern"].(string); ok && !regexp.MustCompile(p).MatchString(s) {
		errs = append(errs, fmt.Sprintf("%s: %q não casa com %s", path, s, p))
	}
	return errs
}

func (v schemaValidator) checkObject(schema, obj map[string]any, path string) []string {
	var errs []string
	props, _ := schema["properties"].(map[string]any)
	if req, ok := schema["required"].([]any); ok {
		for _, r := range req {
			if _, present := obj[r.(string)]; !present {
				errs = append(errs, fmt.Sprintf("%s: falta campo obrigatório %q", path, r))
			}
		}
	}
	for k, val := range obj {
		sub, known := props[k].(map[string]any)
		switch {
		case known:
			errs = append(errs, v.validate(sub, val, path+"."+k)...)
		case schema["additionalProperties"] == false:
			errs = append(errs, fmt.Sprintf("%s: campo extra %q", path, k))
		}
	}
	return errs
}

func (v schemaValidator) resolve(ref string) (map[string]any, error) {
	if !strings.HasPrefix(ref, "#/") {
		return nil, fmt.Errorf("$ref não suportado: %s", ref)
	}
	var cur any = v.root
	for _, part := range strings.Split(ref[2:], "/") {
		m, ok := cur.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("$ref inválido: %s", ref)
		}
		cur = m[part]
	}
	out, ok := cur.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("$ref não resolvido: %s", ref)
	}
	return out, nil
}

func typeMatches(t string, inst any) bool {
	switch t {
	case "string":
		_, ok := inst.(string)
		return ok
	case "boolean":
		_, ok := inst.(bool)
		return ok
	case "number":
		_, ok := inst.(float64)
		return ok
	case "integer":
		f, ok := inst.(float64)
		return ok && f == math.Trunc(f)
	case "object":
		_, ok := inst.(map[string]any)
		return ok
	case "array":
		_, ok := inst.([]any)
		return ok
	case "null":
		return inst == nil
	}
	return false
}

func jsonEqual(a, b any) bool {
	x, _ := json.Marshal(a)
	y, _ := json.Marshal(b)
	return string(x) == string(y)
}
