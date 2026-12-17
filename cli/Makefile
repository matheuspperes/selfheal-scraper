# selfheal CLI (Go). Usage: make -C cli <target>   (or the cli-* shortcuts in the root Makefile)
MODULE   := github.com/selfheal/cli
VERSION  ?= $(shell git describe --tags --always --dirty 2>/dev/null || echo dev)
COMMIT   ?= $(shell git rev-parse --short HEAD 2>/dev/null || echo none)
DATE     ?= $(shell date -u +%Y-%m-%dT%H:%M:%SZ)
LDFLAGS  := -s -w \
	-X $(MODULE)/internal/version.Version=$(VERSION) \
	-X $(MODULE)/internal/version.Commit=$(COMMIT) \
	-X $(MODULE)/internal/version.Date=$(DATE)
PLATFORMS := linux/amd64 linux/arm64 darwin/amd64 darwin/arm64 windows/amd64 windows/arm64
DIST     := dist

go.sum: go.mod
	go mod tidy

.PHONY: help tidy build build-all checksums test cover vet lint fmt clean

help: ## Lista os alvos
	@grep -hE '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*## "}{printf "  %-12s %s\n", $$1, $$2}'

tidy: ## Resolve dependências e gera/atualiza go.sum (rode uma vez e faça commit do go.sum)
	go mod tidy

build: go.sum ## Binário local em dist/selfheal
	@mkdir -p $(DIST)
	CGO_ENABLED=0 go build -trimpath -ldflags "$(LDFLAGS)" -o $(DIST)/selfheal .

build-all: go.sum ## Cross-compile: linux/darwin/windows × amd64/arm64 em dist/
	@mkdir -p $(DIST)
	@for p in $(PLATFORMS); do \
		os=$${p%/*}; arch=$${p#*/}; ext=""; [ "$$os" = windows ] && ext=".exe"; \
		out="$(DIST)/selfheal_$${os}_$${arch}$$ext"; \
		echo "-> $$out"; \
		CGO_ENABLED=0 GOOS=$$os GOARCH=$$arch go build -trimpath -ldflags "$(LDFLAGS)" -o "$$out" . || exit 1; \
	done

checksums: build-all ## SHA-256 dos binários
	cd $(DIST) && (sha256sum selfheal_* 2>/dev/null || shasum -a 256 selfheal_*) > SHA256SUMS

test: go.sum ## Testes com detector de corrida
	go test -race -count=1 ./...

cover: go.sum ## Cobertura
	go test -race -count=1 -coverprofile=coverage.out ./... && go tool cover -func=coverage.out | tail -1

vet: go.sum ## go vet
	go vet ./...

lint: go.sum ## golangci-lint
	golangci-lint run ./...

fmt: ## gofmt + goimports (via golangci-lint)
	golangci-lint fmt ./...

clean: ## Remove artefatos
	rm -rf $(DIST) coverage.out
