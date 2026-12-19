package main

import "testing"

func TestInjectedErrorsAreEvenAndReproducible(t *testing.T) {
	failures, longest, run := 0, 0, 0
	for n := int64(1); n <= 1000; n++ {
		if failNow(n, 0.3) {
			failures++
			run++
			longest = max(longest, run)
		} else {
			run = 0
		}
	}
	if failures != 300 || longest > 1 {
		t.Fatalf("30%% should fail exactly 300 of 1000 requests, never twice in a row: %d failures, run %d", failures, longest)
	}
	if failNow(5, 0) {
		t.Fatal("rate 0 must never fail")
	}
}
