package main

import (
	"errors"
	"strings"
	"testing"
)

func TestPushRefs(t *testing.T) {
	tip, base, zero := strings.Repeat("a", 40), strings.Repeat("b", 40), strings.Repeat("0", 40)
	raw := "x " + tip + " y " + base + "\nx " + tip + " y " + zero + "\nx " + zero + " y " + base
	got, err := outgoing(raw)
	if err != nil || len(got) != 2 || got[0] != base+".."+tip || got[1] != tip+" --not --remotes=origin" {
		t.Fatal(got, err)
	}
	if execute("pre-push", "bad", nil) == nil {
		t.Fatal("accepted malformed input")
	}
}

func TestChecks(t *testing.T) {
	t.Setenv("RCKT_REQUIRE_SONAR", "0")
	for _, failure := range []string{"", "git", "sonar", "gitleaks", "auth", "offline", "patch"} {
		calls := 0
		run := func(input []byte, name string, args ...string) ([]byte, error) {
			err := errors.New("fixture")
			if args[0] == "auth" {
				if failure == "offline" {
					return []byte("No saved connection"), err
				}
				if failure == "auth" {
					return nil, err
				}
				return nil, nil
			}
			if name == "git" && strings.Contains(strings.Join(args, " "), " -p ") {
				if failure == "patch" {
					return nil, err
				}
				return []byte("-removed\n+added\n"), nil
			}
			if name == "sonar" {
				calls++
				if string(input) != "added\n" {
					t.Fatal("wrong lines")
				}
			}
			if failure == name {
				return nil, err
			}
			return nil, nil
		}
		err := execute("check", "", run)
		if (err == nil) != (failure == "" || failure == "offline") {
			t.Fatal(failure, err)
		}
		if failure == "" && calls != 2 || failure == "offline" && calls != 0 {
			t.Fatal(calls)
		}
	}
}

func TestSetup(t *testing.T) {
	for _, fail := range []string{"", "mise", "sonar", "install"} {
		installs := 0
		run := func(_ []byte, name string, args ...string) ([]byte, error) {
			if name == "mise" {
				installs++
			}
			if args[0] == "version" || name == fail || args[0] == fail {
				return nil, errors.New("fixture")
			}
			return nil, nil
		}
		err := execute("install", "", run)
		if (err == nil) != (fail == "") || fail == "" && installs != 2 {
			t.Fatal(fail, err)
		}
	}
	if execute("wrong", "", nil) == nil {
		t.Fatal("invalid action accepted")
	}
	if _, err := command(nil, "git", "--version"); err != nil {
		t.Fatal(err)
	}
}
