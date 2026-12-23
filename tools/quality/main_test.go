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

type fixture struct {
	failure string
	inputs  []string
}

func (f *fixture) run(input []byte, name string, args ...string) ([]byte, error) {
	op := name
	if args[0] == "auth" {
		op = "auth"
	}
	if name == "git" && strings.Contains(strings.Join(args, " "), " -p ") {
		op = "patch"
	}
	if op == f.failure {
		return nil, errors.New("fixture")
	}
	switch op {
	case "auth":
		if f.failure == "offline" {
			return []byte("No saved connection"), errors.New("offline")
		}
	case "patch":
		return []byte("-removed\n+added\n"), nil
	case "sonar":
		f.inputs = append(f.inputs, string(input))
	}
	return nil, nil
}

func TestChecks(t *testing.T) {
	t.Setenv("RCKT_REQUIRE_SONAR", "0")
	for _, failure := range []string{"git", "sonar", "gitleaks", "auth", "patch"} {
		f := fixture{failure: failure}
		if execute("check", "", f.run) == nil {
			t.Fatalf("accepted failed %s", failure)
		}
	}
}

func TestScanModes(t *testing.T) {
	t.Setenv("RCKT_REQUIRE_SONAR", "0")
	f := fixture{}
	if err := execute("check", "", f.run); err != nil {
		t.Fatal(err)
	}
	if strings.Join(f.inputs, "") != "added\nadded\n" {
		t.Fatal(f.inputs)
	}
	f = fixture{failure: "offline"}
	if err := execute("check", "", f.run); err != nil {
		t.Fatal(err)
	}
	if len(f.inputs) != 0 {
		t.Fatal("signed-out scan sent input")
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
