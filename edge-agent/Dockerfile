# Agente de borda do CentralOps (PoC). Contexto de build: edge-agent/
#   docker build -t centralops-agent edge-agent
FROM golang:1.27.2-bookworm AS build
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
RUN go install go.opentelemetry.io/collector/cmd/builder@v0.167.0
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN builder --config=builder-config.yaml
# O exemplo é o que o cliente copia: tem de ser aceito por este binário.
RUN mkdir -p /var/lib/centralops-agent && \
    CENTRALOPS_INGEST_URL=https://centralops.example.com/api/ingest/traffic \
    /tmp/centralops-agent/centralops-agent validate --config=config.example.yaml

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /tmp/centralops-agent/centralops-agent /centralops-agent
COPY --from=build --chown=nonroot:nonroot /var/lib/centralops-agent /var/lib/centralops-agent
COPY config.example.yaml /etc/centralops-agent/config.yaml
VOLUME /var/lib/centralops-agent
EXPOSE 514/udp 514/tcp
ENTRYPOINT ["/centralops-agent"]
CMD ["--config=/etc/centralops-agent/config.yaml"]
