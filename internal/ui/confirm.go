package ui

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"strings"
)

// stdinReader is shared by every prompt. A new bufio.Reader per prompt would
// buffer (and then drop) answers meant for later prompts when stdin is a pipe.
var stdinReader = bufio.NewReader(os.Stdin)

// Confirm shows a yes/no prompt and returns true if the user confirms.
func Confirm(message string) bool {
	fmt.Printf("\n? %s [y/N] ", message)
	input, err := stdinReader.ReadString('\n')
	if err != nil && input == "" {
		return false
	}
	input = strings.TrimSpace(strings.ToLower(input))
	return input == "y" || input == "yes"
}

// SetInput replaces the reader prompts read from (used by tests).
func SetInput(r io.Reader) {
	stdinReader = bufio.NewReader(r)
}
