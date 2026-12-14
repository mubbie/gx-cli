package ui

import (
	"fmt"
	"strings"
)

// ReadLine reads a single line from stdin with a "> " prompt.
func ReadLine() string {
	fmt.Print("> ")
	line, _ := stdinReader.ReadString('\n')
	return strings.TrimSpace(line)
}
