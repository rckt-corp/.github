// Command quality runs the local gates for Go-only repositories.
package main

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"regexp"
	"strings"
)

const (
	preCommit = "pre-commit"
	prePush   = "pre-push"
)

type runner func(input []byte, name string, args ...string) ([]byte, error)

func command(input []byte, name string, args ...string) ([]byte, error) {
	c := exec.Command(name, args...)
	c.Stdin = bytes.NewReader(input)
	return c.CombinedOutput()
}

func setup(run runner) error {
	for _, spec := range []string{"lefthook@2.1.17", "gitleaks@8.30.1"} {
		name, _, _ := strings.Cut(spec, "@")
		if _, err := run(nil, name, "version"); err != nil {
			if _, err = run(nil, "mise", "use", "--global", spec); err != nil {
				return fmt.Errorf("install %s using mise: %w", name, err)
			}
		}
	}
	if _, err := run(nil, "sonar", "--version"); err != nil {
		return errors.New("install SonarQube CLI and add sonar to PATH")
	}
	if _, err := run(nil, "lefthook", "install", preCommit, prePush); err != nil {
		return fmt.Errorf("install hooks: %w", err)
	}
	return nil
}

var oid = regexp.MustCompile("^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

func outgoing(text string) ([]string, error) {
	if strings.TrimSpace(text) == "" {
		return []string{"HEAD --not --remotes"}, nil
	}
	var result []string
	for _, line := range strings.Split(strings.TrimSpace(text), "\n") {
		fields := strings.Fields(line)
		if len(fields) != 4 || !oid.MatchString(fields[1]) || !oid.MatchString(fields[3]) {
			return nil, errors.New("invalid pre-push refs")
		}
		tip, base := fields[1], fields[3]
		if strings.Trim(tip, "0") == "" {
			continue
		}
		if strings.Trim(base, "0") == "" {
			result = append(result, tip+" --not --remotes=origin")
		} else {
			result = append(result, base+".."+tip)
		}
	}
	return result, nil
}

func inspect(refs string, signedIn bool, run runner) error {
	git := []string{"diff", "--cached"}
	options := "--staged"
	if refs != "" {
		git = append([]string{"log", "--format=", "--diff-merges=first-parent"}, strings.Fields(refs)...)
		options = "--log-opts=--diff-merges=first-parent " + refs
	}
	git = append(git, "--no-ext-diff", "--no-textconv")
	if _, err := run(nil, "git", append(git, "--check", "--")...); err != nil {
		return fmt.Errorf("git whitespace or conflict check: %w", err)
	}
	if _, err := run(nil, "gitleaks", "git", "--redact", "--no-banner", options); err != nil {
		return fmt.Errorf("gitleaks rejected changes or failed to run: %w", err)
	}
	if !signedIn {
		return nil
	}
	patch, err := run(nil, "git", append(git, "-p", "-U0", "--")...)
	if err != nil {
		return err
	}
	var additions bytes.Buffer
	for _, line := range bytes.Split(patch, []byte("\n")) {
		if len(line) > 0 && line[0] == '+' {
			additions.Write(line[1:])
			additions.WriteByte('\n')
		}
	}
	if additions.Len() > 0 {
		if _, err = run(additions.Bytes(), "sonar", "analyze", "secrets", "--stdin"); err != nil {
			return fmt.Errorf("sonar rejected changes or failed to run: %w", err)
		}
	}
	return nil
}

func selected(action, stdin string) ([]string, error) {
	var sets []string
	if action == preCommit || action == "check" {
		sets = append(sets, "")
	}
	if action == prePush || action == "check" {
		ranges, err := outgoing(stdin)
		if err != nil {
			return nil, err
		}
		sets = append(sets, ranges...)
	} else if action != preCommit {
		return nil, errors.New("expected install, check, pre-commit or pre-push")
	}
	return sets, nil
}

func execute(action, stdin string, run runner) error {
	if action == "install" {
		return setup(run)
	}
	sets, problem := selected(action, stdin)
	if problem != nil {
		return problem
	}
	status, err := run(nil, "sonar", "auth", "status")
	if err != nil {
		if !bytes.Contains(status, []byte("No saved connection")) || os.Getenv("RCKT_REQUIRE_SONAR") == "1" {
			return errors.New("check sonar auth status")
		}
		fmt.Fprintln(os.Stderr, "No Sonar login. Running mandatory offline checks only.")
	}
	for _, refs := range sets {
		if problem := inspect(refs, err == nil, run); problem != nil {
			return problem
		}
	}
	return nil
}

func main() {
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "expected one hook or check command")
		os.Exit(2)
	}
	var input []byte
	if os.Args[1] == prePush {
		var err error
		input, err = io.ReadAll(os.Stdin)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}
	if err := execute(os.Args[1], string(input), command); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
