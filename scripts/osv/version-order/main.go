// Rank concrete versions using the ecosystem comparators shipped with OSV-Scanner.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"slices"

	"deps.dev/util/semver"
)

var concrete = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.+!\-]*$`)
var npmRelease = regexp.MustCompile(`^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)([-+]|$)`)

func ranks(system semver.System, versions []string) map[string]int {
	parsed := make([]*semver.Version, 0, len(versions))
	for _, raw := range versions {
		if !concrete.MatchString(raw) || (system == semver.NPM && !npmRelease.MatchString(raw)) {
			continue
		}
		version, err := system.Parse(raw)
		if err == nil && !version.IsWildcard() {
			parsed = append(parsed, version)
		}
	}
	slices.SortFunc(parsed, (*semver.Version).Compare)
	result := make(map[string]int, len(parsed))
	rank := 0
	for i, version := range parsed {
		if i == 0 || parsed[i-1].Compare(version) != 0 {
			rank++
		}
		result[version.String()] = rank
	}
	return result
}

func main() {
	var input map[string][]string
	if err := json.NewDecoder(os.Stdin).Decode(&input); err != nil {
		fmt.Fprintln(os.Stderr, "Invalid version ordering input.")
		os.Exit(1)
	}
	systems := map[string]semver.System{"npm": semver.NPM, "PyPI": semver.PyPI, "Maven": semver.Maven}
	output := make(map[string]map[string]int, len(systems))
	for ecosystem, system := range systems {
		output[ecosystem] = ranks(system, input[ecosystem])
	}
	if err := json.NewEncoder(os.Stdout).Encode(output); err != nil {
		fmt.Fprintln(os.Stderr, "Could not write version ordering output.")
		os.Exit(1)
	}
}
