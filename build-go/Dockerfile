FROM golang:1.25.7-alpine

RUN apk add --no-cache git

WORKDIR /build

RUN git clone https://github.com/hiddify/ray2sing.git ray2sing \
    && cd ray2sing/cmd \
    && go build -o /out/ray2sing .

RUN go install github.com/moqsien/vpnparser@latest \
    && cp /root/go/bin/vpnparser /out/vpnparser

CMD ["/bin/sh"]