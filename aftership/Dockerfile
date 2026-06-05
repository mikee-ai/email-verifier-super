FROM golang:1.22-alpine AS build
RUN apk add --no-cache git ca-certificates
WORKDIR /src
COPY go.mod ./
RUN go mod download && go mod tidy
COPY main.go .
RUN go mod tidy && CGO_ENABLED=0 go build -ldflags="-s -w" -o /out/aftership-verifier .

FROM alpine:3.20
RUN apk add --no-cache ca-certificates wget
COPY --from=build /out/aftership-verifier /aftership-verifier
EXPOSE 8080
ENTRYPOINT ["/aftership-verifier"]
