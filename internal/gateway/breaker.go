package gateway

import (
	"sync"
	"time"
)

type circuitState int

const (
	circuitClosed circuitState = iota
	circuitOpen
	circuitHalfOpen
)

func (s circuitState) String() string {
	return [...]string{"closed", "open", "half_open"}[s]
}

// breaker opens after a run of consecutive provider failures, skips the
// provider while open and lets exactly one probe through when the open period
// ends. A successful probe closes it; a failed probe reopens it.
type breaker struct {
	mu        sync.Mutex
	state     circuitState
	failures  int
	threshold int
	openFor   time.Duration
	openedAt  time.Time
	probing   bool
	now       func() time.Time
	onChange  func(circuitState)
}

func newBreaker(threshold int, openFor time.Duration, onChange func(circuitState)) *breaker {
	return &breaker{threshold: threshold, openFor: openFor, now: time.Now, onChange: onChange}
}

// allow reports whether a request may use the provider. A true result in the
// half-open state reserves the single probe; the caller must then report it.
func (b *breaker) allow() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	switch b.state {
	case circuitClosed:
		return true
	case circuitOpen:
		if b.now().Sub(b.openedAt) < b.openFor {
			return false
		}
		b.setState(circuitHalfOpen)
		fallthrough
	default:
		if b.probing {
			return false
		}
		b.probing = true
		return true
	}
}

func (b *breaker) success() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.failures = 0
	b.probing = false
	if b.state != circuitClosed {
		b.setState(circuitClosed)
	}
}

func (b *breaker) failure() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.probing = false
	b.failures++
	if b.state == circuitHalfOpen || (b.state == circuitClosed && b.failures >= b.threshold) {
		b.openedAt = b.now()
		b.setState(circuitOpen)
	}
}

// release returns an unused probe, for example when the client cancelled.
func (b *breaker) release() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.probing = false
}

func (b *breaker) current() circuitState {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.state
}

func (b *breaker) setState(state circuitState) {
	b.state = state
	if b.onChange != nil {
		b.onChange(state)
	}
}
