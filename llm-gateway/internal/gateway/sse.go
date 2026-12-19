package gateway

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
)

const maxEventBytes = 256 << 10

type streamEvent struct {
	frame []byte
	data  []byte
}

// Read complete LF or CRLF frames. A partial event must never reach the client.
func readEvent(reader *bufio.Reader) (streamEvent, error) {
	var event streamEvent
	lineStart := 0
	for {
		fragment, err := reader.ReadSlice('\n')
		if len(event.frame)+len(fragment) > maxEventBytes {
			return streamEvent{}, errors.New("upstream SSE event exceeds size limit")
		}
		event.frame = append(event.frame, fragment...)
		if err == bufio.ErrBufferFull {
			continue
		}
		if err != nil {
			if err == io.EOF && len(event.frame) != 0 {
				err = io.ErrUnexpectedEOF
			}
			return streamEvent{}, err
		}
		line := bytes.TrimSuffix(bytes.TrimSuffix(event.frame[lineStart:], []byte("\n")), []byte("\r"))
		lineStart = len(event.frame)
		if len(line) == 0 {
			event.data = bytes.TrimSuffix(event.data, []byte("\n"))
			return event, nil
		}
		field, value, _ := bytes.Cut(line, []byte(":"))
		if bytes.Equal(field, []byte("data")) {
			event.data = append(event.data, bytes.TrimPrefix(value, []byte(" "))...)
			event.data = append(event.data, '\n')
		}
	}
}

func (event streamEvent) done() bool {
	return bytes.Equal(event.data, []byte("[DONE]"))
}

func (event streamEvent) validData() bool {
	return event.done() || validCompletion(event.data)
}

func isJSONObject(data []byte) bool {
	data = bytes.TrimSpace(data)
	return len(data) > 0 && data[0] == '{' && json.Valid(data)
}

func validCompletion(data []byte) bool {
	data = bytes.TrimSpace(data)
	if len(data) == 0 || data[0] != '{' {
		return false
	}
	var envelope struct {
		Error json.RawMessage `json:"error"`
	}
	return json.Unmarshal(data, &envelope) == nil &&
		(len(envelope.Error) == 0 || bytes.Equal(envelope.Error, []byte("null")))
}
